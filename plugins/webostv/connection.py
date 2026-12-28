"""How a webOS TV is reached and paired, with failures that people understand.

The library logs each message of a TV at the level Debug, and the address of the connection for the buttons of the
remote control with them, so its log starts at Info here. Its texts can hold a message of the TV as well and are in no
message of a pairing.
"""

import asyncio
import hashlib
import logging
import re
from contextlib import suppress
from typing import Self, cast, override

import aiohttp
from aiohttp import ClientHandlerType, ClientRequest, ClientResponse, ClientWebSocketResponse, Fingerprint
from aiowebostv import WebOsClient, WebOsTvConnectionError, WebOsTvPairError
from aiowebostv.webos_client import MAIN_WS_MAX_MSG_SIZE, WS_PORT, WSS_PORT
from reeve import PluginError

PAIRING_SECONDS = 170
"""The library waits 130 seconds for the answer to the question on the screen, after which the TV took it back."""
UNCOLLECTED_SECONDS = 60
"""How long the result of a pairing is kept for a flow that does not ask for it any more."""
REDIRECTS = range(300, 400)

logging.getLogger("aiowebostv").setLevel(logging.INFO)


class Unencrypted(WebOsTvPairError):
    """The TV has no encryption, and nobody allowed to go without."""


class CertificateChanged(PluginError):
    """The device has another certificate than the TV."""


class _Pin(Fingerprint):
    """Keeps the error of another certificate.

    When a name has several addresses, the error of the last one is all that is told, which can be that it is silent.
    """

    mismatch: aiohttp.ServerFingerprintMismatch | None = None

    @override
    def check(self, transport: asyncio.Transport) -> None:
        try:
            super().check(transport)
        except aiohttp.ServerFingerprintMismatch as error:
            self.mismatch = error
            raise


class NoButtons:
    """Stands for a connection on which nothing is said until it is closed."""

    def __init__(self) -> None:
        self._end = asyncio.Event()

    @property
    def closed(self) -> bool:
        return self._end.is_set()

    async def close(self) -> None:
        self._end.set()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> None:
        await self._end.wait()
        raise StopAsyncIteration


class Client(WebOsClient):
    """The library accepts any certificate, and goes on without encryption when a TV has none.

    Here a TV whose certificate is known has to have that one, which is checked before anything is sent.
    """

    def __init__(
        self, host: str, key: str | None = None, *, certificate: str | None = None, needs_encryption: bool = True
    ) -> None:
        super().__init__(host, key)
        self.certificate = certificate
        """The SHA-256 fingerprint in hexadecimal digits, `None` for a TV that never had one."""
        self.needs_encryption = needs_encryption
        self.seen: str | None = None
        """The certificate of the last connection."""

    @override
    def _ensure_client_session(self) -> None:
        if not self.created_client_session:
            self.client_session = aiohttp.ClientSession(middlewares=[_stay])
            self.created_client_session = True

    @override
    async def _create_main_ws(self) -> ClientWebSocketResponse:
        self.seen = None
        if self.certificate or self.needs_encryption:
            socket = await self._encrypted()
        else:
            self._prefer_wss = True
            socket = await super()._create_main_ws()
        tls = socket.get_extra_info("ssl_object")
        self.seen = None if tls is None else hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()
        return socket

    @override
    async def _create_input_ws(self) -> ClientWebSocketResponse:
        """The library wants a second connection for the buttons of the remote control, of which the plugin has none."""
        return cast("ClientWebSocketResponse", NoButtons())

    async def _encrypted(self) -> ClientWebSocketResponse:
        try:
            return await self._ws_connect(f"wss://{self.host}:{WSS_PORT}", MAIN_WS_MAX_MSG_SIZE)
        except WebOsTvConnectionError:
            if self.certificate:
                raise
            with suppress(WebOsTvConnectionError):
                other = await super()._ws_connect(f"ws://{self.host}:{WS_PORT}", MAIN_WS_MAX_MSG_SIZE)
                await other.close()
                raise Unencrypted(f"{self.host} answers without encryption only") from None
            raise

    @override
    async def _ws_connect(self, uri: str, max_msg_size: int) -> ClientWebSocketResponse:
        if not self.certificate or not uri.startswith("wss:"):
            return await super()._ws_connect(uri, max_msg_size)
        assert self.client_session is not None
        expected = _Pin(bytes.fromhex(self.certificate))
        try:
            async with asyncio.timeout(self.timeout_connect):
                return await self.client_session.ws_connect(
                    uri, heartbeat=self.heartbeat, ssl=expected, max_msg_size=max_msg_size
                )
        except (TimeoutError, aiohttp.ClientError) as error:
            raise WebOsTvConnectionError(f"Failed to connect to {uri}") from expected.mismatch or error


async def _stay(request: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
    """Follows no redirect, which could lead to a connection without encryption."""
    response = await handler(request)
    if response.status in REDIRECTS:
        response.close()
        raise aiohttp.ClientError("The device redirects to another address.")
    return response


def is_fingerprint(text: str) -> bool:
    return re.fullmatch("[0-9a-f]{64}", text) is not None


def is_stranger(error: WebOsTvConnectionError) -> bool:
    """Whether the device has another certificate than the TV."""
    return isinstance(error.__cause__, aiohttp.ServerFingerprintMismatch)


def exposure(host: str) -> str:
    """What to do about a TV without encryption."""
    return (
        f"The TV at {host} offers no encryption, so others in the network could read the key that controls it. Update "
        "the TV. Edit the configuration to allow it when the TV has an old version of webOS, which has no encryption."
    )


def absence(host: str, error: WebOsTvConnectionError) -> str:
    """Why there is no connection to a TV."""
    if isinstance(error.__cause__, aiohttp.ClientConnectionError | TimeoutError):
        return f"The TV at {host} does not answer."
    return f"The device at {host} does not answer like an LG webOS TV that is ready."


async def pair(host: str, needs_encryption: bool, certificate: str | None = None) -> dict[str, str]:
    """Lets the TV ask on its screen, and gives the configuration that belongs to the TV once somebody has accepted.

    With a certificate it has to be the TV that has it.
    """
    client = Client(host, certificate=certificate, needs_encryption=needs_encryption)
    try:
        async with asyncio.timeout(PAIRING_SECONDS):
            await client.connect()
        return {
            "clientKey": client.client_key or "",
            "deviceId": client.tv_info.hello["deviceUUID"],
            "name": " ".join(["LG webOS TV", client.tv_info.system.get("modelName", "")]).strip(),
            "mac": ",".join(client.mac_addresses.values()),
            "certificate": client.seen or "",
        }
    except Unencrypted:
        raise PluginError(exposure(host)) from None
    except WebOsTvPairError:
        raise PluginError(f"The TV at {host} was not told to accept Reeve. Try again and accept it.") from None
    except WebOsTvConnectionError as error:
        if is_stranger(error):
            raise CertificateChanged(f"The device at {host} has another certificate than the TV had.") from None
        raise PluginError(f"{absence(host, error)} It has to be on.") from None
    except TimeoutError:
        raise PluginError(f"The TV at {host} did not finish the pairing.") from None
    finally:
        await client.disconnect()


class Pairings:
    """The pairings that go on between the steps of a flow, by the id of the flow.

    A step has to answer at once, and somebody needs up to two minutes to accept on the TV.
    """

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[dict[str, str]]] = {}

    def result(
        self, flow: str, host: str, *, needs_encryption: bool, certificate: str | None = None
    ) -> dict[str, str] | None:
        """What `pair` gave or raised, and `None` while the TV still asks. The first call for a flow starts it."""
        task = self._tasks.get(flow)
        if task is None:
            task = self._tasks[flow] = asyncio.create_task(pair(host, needs_encryption, certificate))
            task.add_done_callback(lambda done: self._keep_for_a_while(flow, done))
        if not task.done():
            return None
        del self._tasks[flow]
        return task.result()

    async def stop(self, flow: str) -> None:
        """Closes the connection, so that the TV takes its question back."""
        task = self._tasks.pop(flow, None)
        if task is not None:
            task.cancel()
            await asyncio.wait([task])

    def _keep_for_a_while(self, flow: str, task: asyncio.Task[dict[str, str]]) -> None:
        if not task.cancelled():
            task.exception()
            task.get_loop().call_later(UNCOLLECTED_SECONDS, self._forget, flow, task)

    def _forget(self, flow: str, task: asyncio.Task[dict[str, str]]) -> None:
        if self._tasks.get(flow) is task:
            del self._tasks[flow]
