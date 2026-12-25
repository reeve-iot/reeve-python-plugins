"""How a Hue Bridge is reached and paired, with failures that people understand.

The library accepts any certificate. Here the bridge has to have the one it was paired with, in every request.
"""

import asyncio
import hashlib
import ssl
from collections.abc import AsyncGenerator, Awaitable, Mapping
from contextlib import asynccontextmanager
from typing import Any, NamedTuple

import aiohttp
from aiohttp import ClientTimeout, Fingerprint
from aiohue.discovery import discover_bridge
from aiohue.errors import AiohueException, BridgeBusy, LinkButtonNotPressed, Unauthorized, raise_from_error
from aiohue.v2 import IDLE_CONNECTION_TIMEOUT, HueBridgeV2
from aiohue.v2.controllers.events import EventType
from reeve import PluginError
from yarl import URL

REQUEST_SECONDS = 10
OPEN_SECONDS = 30
COMMAND_SECONDS = 25
COMMAND_GAP_SECONDS = 0.1
"""The bridge takes about ten commands per second."""

PRESS_THE_BUTTON = "Press the round button on the Hue Bridge. The pairing goes on by itself after that."


class PairingLost(PluginError):
    """The bridge has to be paired again."""


class Access(NamedTuple):
    host: str
    key: str
    certificate: str
    """The SHA-256 fingerprint of the certificate, in hexadecimal digits."""

    @classmethod
    def of(cls, configuration: Mapping[str, Any]) -> Access:
        return cls(configuration["host"], configuration["applicationKey"], configuration["certificate"])


class HueBridge(HueBridgeV2):
    """One connection to a bridge. When it is lost, another one takes its place and reads the whole state again.

    The library would go on by itself, but then misses what changed or was deleted while the bridge was away.
    """

    def __init__(self, access: Access, session: aiohttp.ClientSession) -> None:
        super().__init__(access.host, access.key)
        self.access = access
        self.session = session
        self.certificate = Fingerprint(bytes.fromhex(access.certificate))
        self.is_open = False
        self._answered = asyncio.Event()
        self._turn = asyncio.Lock()
        self._free_at = 0.0

    async def open(self) -> None:
        """Opens the event stream, reads the state, and then applies what changed while it was read."""
        meanwhile: list[tuple[EventType, dict[str, Any]]] = []

        def keep(event: EventType, item: dict[str, Any] | None) -> None:
            if item is not None:
                meanwhile.append((event, item))

        self.events.subscribe(self._stream_opened, EventType.CONNECTED)
        self.events.subscribe(self._stream_ended, EventType.DISCONNECTED)
        keep_no_more = self.events.subscribe(keep)
        try:
            async with asking(self.host, OPEN_SECONDS):
                await self.events.initialize()
                await self._answered.wait()
                await self.fetch_full_state()
            if not self.is_open:
                raise PluginError(f"The Hue Bridge at {self.host} does not report its changes.")
        except BaseException:
            await self.close()
            raise
        keep_no_more()
        for event, item in meanwhile:
            self.events.emit(event, item)

    async def command(self, work: Awaitable[None]) -> None:
        """Waits for a command. The bridge also warns, for example when it dims a light that is off, which is fine."""
        async with asking(self.host, COMMAND_SECONDS):
            try:
                await work
            except AiohueException as error:
                if "may not have effect" not in str(error):
                    raise

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        if method == "put":
            await self._wait_for_turn()
        try:
            return await super().request(method, path, **kwargs)
        except Unauthorized:
            self.is_open = False
            raise

    @asynccontextmanager
    async def create_request(self, method: str, path: str, **kwargs: Any) -> AsyncGenerator[aiohttp.ClientResponse]:
        headers = kwargs.pop("headers", {}) | {"hue-application-key": self.access.key}
        url = f"https://{self.host}/{path}"
        async with self.session.request(method, url, ssl=self.certificate, headers=headers, **kwargs) as response:
            yield response

    async def _wait_for_turn(self) -> None:
        clock = asyncio.get_running_loop()
        async with self._turn:
            await asyncio.sleep(self._free_at - clock.time())
            self._free_at = clock.time() + COMMAND_GAP_SECONDS

    def _stream_opened(self, event: EventType, item: object) -> None:
        self.is_open = True
        self._answered.set()

    def _stream_ended(self, event: EventType, item: object) -> None:
        self.is_open = False
        self._answered.set()


def new_session() -> aiohttp.ClientSession:
    """A session for one bridge, which refuses more than three connections at a time."""
    connector = aiohttp.TCPConnector(limit_per_host=3, keepalive_timeout=IDLE_CONNECTION_TIMEOUT)
    return aiohttp.ClientSession(connector=connector, timeout=ClientTimeout(total=REQUEST_SECONDS))


@asynccontextmanager
async def asking(host: str, seconds: float = REQUEST_SECONDS) -> AsyncGenerator[None]:
    """Puts a time limit on what is asked and makes a `PluginError` of what says nothing to people."""
    try:
        async with asyncio.timeout(seconds):
            yield
    except Unauthorized:
        raise PairingLost(f"The Hue Bridge at {host} does not accept the key of Reeve any more.") from None
    except aiohttp.ServerFingerprintMismatch:
        raise PairingLost(
            f"The device at {host} has another certificate than the Hue Bridge that was paired, so it gets no key."
        ) from None
    except BridgeBusy:
        raise PluginError(f"The Hue Bridge at {host} is busy.") from None
    except aiohttp.ClientResponseError as error:
        raise PluginError(f"The device at {host} does not answer like a Hue Bridge: {error.status}.") from None
    except (aiohttp.ClientError, OSError) as error:
        raise PluginError(f"The Hue Bridge at {host} does not answer.") from error


async def find(host: str) -> str:
    """The id of the bridge at the address. Fails when there is none, or one without API v2."""
    try:
        async with new_session() as session, asyncio.timeout(REQUEST_SECONDS):
            bridge = await discover_bridge(host, session)
    except (aiohttp.ClientError, OSError, ValueError) as error:
        raise PluginError(f"No Hue Bridge answers at {host}.") from error
    if not bridge.supports_v2:
        raise PluginError(
            f"The Hue Bridge at {host} has no API v2. The old round bridge never gets it and does not work with this "
            "plugin. Update a square one in the Hue app and try again."
        )
    return bridge.id


async def certificate_of(host: str) -> str:
    """The fingerprint of the certificate that the device at the address has now, whoever signed it."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    url = URL(f"https://{host}")
    async with asking(host):
        _, writer = await asyncio.open_connection(url.host, url.port, ssl=context)
        certificate = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        writer.close()
        return hashlib.sha256(certificate).hexdigest()


async def pair(host: str, user: str, known_id: str | None = None) -> dict[str, str]:
    """The configuration for a bridge, which gives a key for a short time after its button was pressed.

    With `known_id` no other bridge than that one is paired.
    """
    bridge_id = await find(host)
    if known_id not in (None, bridge_id):
        raise PluginError(
            f"Another Hue Bridge answers at {host}. Correct the address in the configuration, or add the other bridge "
            "as a new one."
        )
    certificate = await certificate_of(host)
    async with new_session() as session, asking(host):
        bridge = HueBridge(Access(host, "", certificate), session)
        async with bridge.create_request("post", "api", json={"devicetype": f"reeve#{user}"}) as response:
            [answer] = await response.json()
        try:
            if "error" in answer:
                raise_from_error(answer["error"])
        except LinkButtonNotPressed:
            raise PluginError(PRESS_THE_BUTTON) from None
    return {
        "host": host,
        "applicationKey": answer["success"]["username"],
        "certificate": certificate,
        "bridgeId": bridge_id,
    }
