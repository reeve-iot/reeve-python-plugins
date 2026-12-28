"""The way to the cloud of Roborock: through the proxy of Reeve, and to servers of Roborock only.

The proxy knows which servers the manifest names, and Reeve shows the connections to them. The address of it can change,
so it is asked for before each connection. There is no way around it: without a proxy there is no connection.
"""

import asyncio
import logging
import re
import socket
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any, NamedTuple, override

import aiohttp
import aiomqtt
import socks
from aiohttp_socks import ProxyConnectionError, ProxyConnector, ProxyError, ProxyTimeoutError
from reeve import Host, HostError, PluginError
from roborock.mqtt.roborock_session import CLIENT_KEEPALIVE, RoborockMqttSession
from roborock.mqtt.session import MqttParams
from yarl import URL

_NAME = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.roborock\.com"
_WEB_SERVER = re.compile(rf"https://{_NAME}(?::[0-9]+)?/?", re.ASCII | re.IGNORECASE)
_BROKER = re.compile(rf"ssl://{_NAME}:[0-9]+", re.ASCII | re.IGNORECASE)
KNOCK_SECONDS = 5
"""How long the proxy has to open a connection before the cloud is asked something."""
BROKER_PAUSES = {False: timedelta(minutes=1), True: timedelta(minutes=10)}
"""How long the broker is left alone at most after a trouble on the way, the second when the proxy itself works. No
sign-in reached Roborock then, for which the library makes far longer pauses."""
SILENT = "The proxy of Reeve, through which the plugin reaches the cloud, does not answer."
UNREACHABLE = "The cloud of Roborock cannot be reached through the proxy of Reeve."
_NOT_ALLOWED = 2
"""The answer of a SOCKS5 proxy for a server that the plugin was not given."""

_log = logging.getLogger(__name__)
_mqtt_log = logging.getLogger(f"{__name__}.mqtt")
_mqtt_log.setLevel(logging.WARNING)
logging.getLogger("python_socks").setLevel(logging.INFO)
logging.getLogger("socks").setLevel(logging.INFO)


class Trouble(NamedTuple):
    """Why a question would not leave Reeve."""

    text: str
    has_left: bool
    """Whether a connection to a server was made or tried all the same, of which there should not be many."""


class NoWay(aiohttp.ClientError):
    """Reeve does not let the plugin out. The text is for people."""


def _without_a_way(error: HostError) -> str:
    return f"Reeve gives the plugin no way to the cloud of Roborock: {error.message}"


def _refusal(code: int | None) -> str:
    """What the answer of the proxy means, which has no code when it did not even take the login."""
    if code is None:
        return "The proxy of Reeve refused the connection to the cloud of Roborock."
    if code == _NOT_ALLOWED:
        return "Reeve does not let the plugin reach this server of Roborock."
    return UNREACHABLE


def check_web_server(url: str | None) -> None:
    _check(_WEB_SERVER, url)


def check_broker(url: str | None) -> None:
    _check(_BROKER, url)


def _check(pattern: re.Pattern[str], url: str | None) -> None:
    if url is None or not pattern.fullmatch(url):
        raise PluginError("The sign-in names a server that is not one of Roborock, so nothing is sent to it.")


class ReeveConnector(ProxyConnector):
    """Makes the HTTPS connections. The proxy resolves the names, as it allows them by name."""

    def __init__(self, host: Host) -> None:
        super().__init__("", 0, rdns=True)
        self._reeve = host

    @override
    async def _connect_via_proxy(self, *args: Any, **kwargs: Any) -> Any:
        try:
            proxy = await self._reeve.egress_proxy()
            self._proxy_host, self._proxy_port = proxy["host"], proxy["port"]
            self._proxy_username, self._proxy_password = proxy["username"], proxy["password"]
            return await super()._connect_via_proxy(*args, **kwargs)
        except HostError as error:
            raise NoWay(_without_a_way(error)) from None

    @override
    async def _wrap_create_connection(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return await super()._wrap_create_connection(*args, **kwargs)
        except ProxyError as error:
            raise NoWay(_refusal(error.error_code)) from None
        except ProxyConnectionError:
            raise NoWay(SILENT) from None
        except ProxyTimeoutError:
            raise NoWay(UNREACHABLE) from None

    async def knock(self, host: str, port: int) -> str | None:
        """Why the proxy leads to no connection to a server, if so. The server is told nothing."""
        try:
            async with asyncio.timeout(KNOCK_SECONDS):
                address: Any = (socket.AF_INET, socket.SOCK_STREAM, 0, "", (host, port))
                transport, _ = await self._wrap_create_connection(
                    addr_infos=[address], req=None, timeout=aiohttp.ClientTimeout()
                )
        except NoWay as error:
            return str(error)
        except TimeoutError:
            return UNREACHABLE
        except OSError:
            return _refusal(None)
        transport.abort()
        return None


async def knock(session: aiohttp.ClientSession, *servers: str) -> Trouble | None:
    """Looks before a question whether it would leave Reeve, as Roborock blocks an address that asks too often.

    Some questions go to two servers one after the other.
    """
    connector = session.connector
    assert isinstance(connector, ReeveConnector)
    for number, url in enumerate(map(URL, servers)):
        assert url.host is not None and url.port is not None
        if text := await connector.knock(url.host, url.port):
            return Trouble(text, has_left=number > 0 or text == UNREACHABLE)
    return None


class ReeveMqttSession(RoborockMqttSession):
    """The session of the library with its broker behind the proxy.

    The library has no setting for a proxy. `_mqtt_client` is its method with one, and the build fails when the library
    changes the file, see `repeated` in `pyproject.toml`.
    """

    def __init__(self, host: Host, params: MqttParams) -> None:
        super().__init__(params)
        self._reeve = host
        self.trouble = ""
        """Why Reeve leads to no connection to the broker."""

    @override
    @asynccontextmanager
    async def _mqtt_client(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, params: MqttParams
    ) -> AsyncGenerator[aiomqtt.Client]:
        try:
            proxy = await self._reeve.egress_proxy()
        except HostError as error:
            self._tell(_without_a_way(error))
            raise aiomqtt.MqttError("There is no proxy") from None
        verify = ssl.CERT_REQUIRED if params.verify_tls else ssl.CERT_NONE
        try:
            async with aiomqtt.Client(
                hostname=params.host,
                port=params.port,
                username=params.username,
                password=params.password,
                keepalive=int(CLIENT_KEEPALIVE.total_seconds()),
                protocol=aiomqtt.ProtocolVersion.V5,
                tls_params=aiomqtt.TLSParameters(cert_reqs=verify) if params.tls else None,
                proxy=aiomqtt.ProxySettings(
                    proxy_type=socks.SOCKS5,
                    proxy_addr=proxy["host"],
                    proxy_port=proxy["port"],
                    proxy_rdns=True,
                    proxy_username=proxy["username"],
                    proxy_password=proxy["password"],
                ),
                timeout=params.timeout,
                logger=_mqtt_log,
            ) as client:
                self._tell("")
                async with self._client_lock:
                    self._client = client
                    for topic in self._client_subscribed_topics:
                        self._diagnostics.increment("resubscribe")
                        await client.subscribe(topic)
                yield client
        except aiomqtt.MqttError as error:
            cause = error.__context__
            self._tell(_reason(cause) if isinstance(cause, socks.ProxyError) else "")
            raise
        finally:
            async with self._client_lock:
                self._client = None

    def _tell(self, trouble: str) -> None:
        if trouble and trouble != self.trouble:
            _log.warning("%s", trouble)
        self.trouble = trouble
        if trouble:
            self._backoff = min(self._backoff, BROKER_PAUSES[trouble == UNREACHABLE])


def _reason(error: socks.ProxyError) -> str:
    """The library wraps its own errors, and has the code of an answer only at the beginning of a text."""
    while isinstance(error.socket_err, socks.ProxyError):
        error = error.socket_err
    if isinstance(error.socket_err, TimeoutError):
        return UNREACHABLE
    if isinstance(error, socks.ProxyConnectionError):
        return SILENT
    code = re.match("0x([0-9a-f]{2}):", str(error.msg)) if isinstance(error, socks.SOCKS5Error) else None
    return _refusal(None if code is None else int(code[1], 16))


def cloud_session(host: Host, seconds: float) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(connector=ReeveConnector(host), timeout=aiohttp.ClientTimeout(total=seconds))
