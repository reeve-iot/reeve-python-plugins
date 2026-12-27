"""The way to the cloud of Roborock: through the proxy of Reeve, and to servers of Roborock only.

The proxy knows which servers the manifest names, and Reeve shows the connections to them. The address of it can change,
so it is asked for before each connection. There is no way around it: without a proxy there is no connection.
"""

import logging
import re
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, override

import aiohttp
import aiomqtt
import socks
from aiohttp_socks import ProxyConnectionError, ProxyConnector, ProxyError, ProxyTimeoutError
from reeve import Host, HostError, PluginError
from roborock.mqtt.roborock_session import CLIENT_KEEPALIVE, RoborockMqttSession
from roborock.mqtt.session import MqttParams

_NAME = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.roborock\.com"
_WEB_SERVER = re.compile(rf"https://{_NAME}(?::[0-9]+)?/?", re.ASCII | re.IGNORECASE)
_BROKER = re.compile(rf"ssl://{_NAME}:[0-9]+", re.ASCII | re.IGNORECASE)
_NOT_ALLOWED = 2
"""The answer of a SOCKS5 proxy for a server that the plugin was not given."""

_log = logging.getLogger(__name__)
_mqtt_log = logging.getLogger(f"{__name__}.mqtt")
_mqtt_log.setLevel(logging.WARNING)
logging.getLogger("python_socks").setLevel(logging.INFO)


class NoWay(aiohttp.ClientError):
    """Reeve does not let the plugin out. The text is for people."""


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
            raise NoWay(f"Reeve gives the plugin no way to the cloud of Roborock: {error.message}") from None

    @override
    async def _wrap_create_connection(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return await super()._wrap_create_connection(*args, **kwargs)
        except ProxyError as error:
            if error.error_code == _NOT_ALLOWED:
                raise NoWay("Reeve does not let the plugin reach this server of Roborock.") from None
            raise aiohttp.ClientConnectionError("The proxy of Reeve could not reach the server") from None
        except ProxyConnectionError, ProxyTimeoutError:
            raise NoWay("The proxy of Reeve, through which the plugin reaches the cloud, does not answer.") from None


class ReeveMqttSession(RoborockMqttSession):
    """The session of the library with its broker behind the proxy.

    The library has no setting for a proxy. `_mqtt_client` is its method with one, and the build fails when the library
    changes the file, see `repeated` in `pyproject.toml`.
    """

    def __init__(self, host: Host, params: MqttParams) -> None:
        super().__init__(params)
        self._reeve = host

    @override
    @asynccontextmanager
    async def _mqtt_client(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, params: MqttParams
    ) -> AsyncGenerator[aiomqtt.Client]:
        try:
            proxy = await self._reeve.egress_proxy()
        except HostError as error:
            _log.warning("Reeve gives the plugin no way to the cloud of Roborock: %s", error.message)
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
                async with self._client_lock:
                    self._client = client
                    for topic in self._client_subscribed_topics:
                        self._diagnostics.increment("resubscribe")
                        await client.subscribe(topic)
                yield client
        finally:
            async with self._client_lock:
                self._client = None


def cloud_session(host: Host, seconds: float) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(connector=ReeveConnector(host), timeout=aiohttp.ClientTimeout(total=seconds))
