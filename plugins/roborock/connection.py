"""The Roborock account: the sign-in, the list of its devices and the connection to them.

What a sign-in gives and the keys of the devices are secrets. The library writes whole answers of the cloud into its
log, at the level Info when their type is wrong, and as an error when it cannot read a record in them. Those lines are
left out. The texts of its errors can hold an address with the e-mail address of the account and are in no message.
"""

import asyncio
import base64
import gzip
import hashlib
import json
import logging
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, Self, override

import aiohttp
from reeve import Host, PluginError
from roborock.data import HomeData, UserData
from roborock.devices.cache import Cache, CacheData
from roborock.devices.device import RoborockDevice
from roborock.devices.device_manager import DeviceManager, UserParams, create_device_manager
from roborock.exceptions import (
    RoborockAccountDoesNotExist,
    RoborockException,
    RoborockInvalidCode,
    RoborockInvalidCredentials,
    RoborockInvalidEmail,
    RoborockInvalidUserAgreement,
    RoborockNoResponseFromBaseURL,
    RoborockNoUserAgreement,
    RoborockRateLimit,
    RoborockTooFrequentCodeRequests,
)
from roborock.web_api import RoborockApiClient

REQUEST_SECONDS = 10
"""How long the cloud has for all requests of one step. Reeve gives a start 30 seconds, and the devices take 15."""
HOME_INTERVAL_SECONDS = 40 * 60
"""The least time between two requests for the list of devices, over restarts too. Roborock blocks an address that asks
too often, and the library allows itself 5 requests in an hour and 40 in a day."""

SERVERS = {
    "us": "https://usiot.roborock.com",
    "eu": "https://euiot.roborock.com",
    "cn": "https://cniot.roborock.com",
    "ru": "https://ruiot.roborock.com",
}
"""The server of each region."""

NO_ACCOUNT = "Roborock knows no account with this e-mail address there. Check the address and the region."
TOO_OFTEN = "Roborock was asked too often. Wait an hour before you try again."
AGREEMENT = (
    "Open the Roborock app and accept the user agreement first. An account of the Mi Home app does not work here."
)
REASONS: dict[type[RoborockException], str] = {
    RoborockAccountDoesNotExist: NO_ACCOUNT,
    RoborockNoResponseFromBaseURL: NO_ACCOUNT,
    RoborockInvalidEmail: "Roborock does not take this for an e-mail address.",
    RoborockInvalidCode: "The code is wrong or no longer valid.",
    RoborockInvalidUserAgreement: AGREEMENT,
    RoborockNoUserAgreement: AGREEMENT,
    RoborockRateLimit: TOO_OFTEN,
    RoborockTooFrequentCodeRequests: TOO_OFTEN,
}

_KEY = "account"

_log = logging.getLogger(__name__)
logging.getLogger("roborock").setLevel(logging.WARNING)
logging.getLogger("roborock.data.containers").setLevel(logging.CRITICAL)


class SignInRefused(PluginError):
    """Roborock does not accept the sign-in any more."""


@dataclass(frozen=True)
class SignIn:
    """An account and what Roborock gave for the code. Its text is in the field `userData` of the configuration."""

    username: str
    server: str
    data: UserData = field(repr=False)

    @classmethod
    def of(cls, configuration: Mapping[str, Any]) -> Self:
        try:
            data = UserData.from_dict({} | json.loads(configuration["userData"]))
            return cls(configuration["username"], configuration["baseUrl"], data)
        except TypeError, ValueError:
            raise PluginError("The saved sign-in cannot be read. Edit the configuration and sign in again.") from None

    @property
    def configuration(self) -> dict[str, str]:
        return {"username": self.username, "baseUrl": self.server, "userData": json.dumps(self.data.as_dict())}


class Client(RoborockApiClient):
    def __init__(self, username: str, server: str | None, session: aiohttp.ClientSession) -> None:
        """Has the same id for an account each time, because the code is asked for and sent back by two clients."""
        super().__init__(username, base_url=server, session=session)
        self._device_identifier = hashlib.sha256(f"reeve {username}".encode()).hexdigest()[:22]


def cloud_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_SECONDS))


async def ask_for_code(username: str, server: str | None) -> str:
    """Has Roborock send a code by e-mail and gives the server that has the account."""
    async with cloud_session() as session:
        client = Client(username, server, session)
        with _explaining():
            async with asyncio.timeout(2 * REQUEST_SECONDS):
                await client.request_code_v4()
                return await client.base_url


async def sign_in(username: str, server: str, code: str) -> SignIn:
    async with cloud_session() as session:
        with _explaining():
            async with asyncio.timeout(2 * REQUEST_SECONDS):
                data = await Client(username, server, session).code_login_v4(code)
    return SignIn(username, server, data)


@contextmanager
def _explaining() -> Generator[None]:
    try:
        yield
    except RoborockInvalidCredentials:
        raise SignInRefused("Roborock does not accept the sign-in any more. Sign in again.") from None
    except RoborockException as error:
        if isinstance(error.__cause__, aiohttp.ClientError | TimeoutError | OSError):
            raise PluginError("The cloud of Roborock does not answer.") from None
        raise PluginError(REASONS.get(type(error), "The cloud of Roborock refused the request.")) from None
    except aiohttp.ClientError, TimeoutError:
        raise PluginError("The cloud of Roborock does not answer.") from None
    except AttributeError, LookupError, TypeError, ValueError:
        raise PluginError("The cloud of Roborock gave an answer that the plugin does not understand.") from None


class Store(Cache):
    """Keeps what the library learned about the devices, encrypted in the storage of Reeve.

    It also knows when the list of devices was last asked for, so that no number of restarts asks too often.
    """

    def __init__(self, host: Host, account: str | None) -> None:
        self._host = host
        self._account = account
        self._data = CacheData()
        self._asked_at = 0.0
        self._saved = ""

    @override
    async def get(self) -> CacheData:
        return self._data

    @override
    async def set(self, value: CacheData) -> None:
        self._data = value

    async def load(self) -> None:
        stored = await self._host.storage_read_open({"key": _KEY})
        if not stored["found"]:
            return
        record = json.loads(gzip.decompress(base64.b64decode(stored["data"])))
        if record["account"] == self._account:
            self._asked_at = record["askedAt"]
            self._data = CacheData.from_dict(record["devices"])

    async def save(self) -> None:
        """Writes what changed since the last time."""
        record = {"account": self._account, "askedAt": self._asked_at, "devices": self._data.as_dict()}
        text = json.dumps(record)
        if text != self._saved:
            data = base64.b64encode(gzip.compress(text.encode())).decode()
            await self._host.storage_put({"key": _KEY, "data": data, "sensitive": True})
            self._saved = text

    @property
    def may_ask(self) -> bool:
        return not 0 <= time.time() - self._asked_at < HOME_INTERVAL_SECONDS

    async def asks(self) -> None:
        """Notes a request before it is made, so that one that ends the plugin counts too."""
        self._asked_at = time.time()
        await self.save()

    def allow_asking(self) -> None:
        self._asked_at = 0.0


class Account:
    """The devices of one account.

    `on_ready` gets each device once it can be used, which can be long after `join`, and `on_refused` is called when
    Roborock does not accept the sign-in.
    """

    def __init__(
        self,
        signed_in: SignIn,
        store: Store,
        on_ready: Callable[[RoborockDevice], None],
        on_refused: Callable[[], None],
    ) -> None:
        self._signed_in = signed_in
        self._store = store
        self._on_ready = on_ready
        self._on_refused = on_refused
        self._joining: asyncio.Task[DeviceManager] | None = None
        self.devices: list[RoborockDevice] | None = None
        """All supported devices, also those that did not answer yet. `None` before the list is known."""
        self.unsupported: list[tuple[str, str]] = []
        """The name and the model of each device that the library leaves out."""

    async def join(self, session: aiohttp.ClientSession) -> None:
        """Gets the list of devices and connects to each. One that does not answer is tried again in the background.

        The library refuses the whole account when a Q7 has no serial number. It needs the number only for the map, so
        the id of the device takes its place.
        """
        home = await self._update_home(session)
        listed = home.device_products
        for device, _ in listed.values():
            device.sn = device.sn or device.duid
        params = UserParams(self._signed_in.username, self._signed_in.data, self._signed_in.server)
        self._joining = asyncio.create_task(
            create_device_manager(
                params,
                cache=self._store,
                session=session,
                ready_callback=self._on_ready,
                mqtt_session_unauthorized_hook=self._on_refused,
            )
        )
        manager = await asyncio.shield(self._joining)
        self.devices = await manager.get_devices()
        connected = {device.duid for device in self.devices}
        self.unsupported = [
            (device.name, product.model) for duid, (device, product) in listed.items() if duid not in connected
        ]

    async def close(self) -> None:
        """Waits for a `join` that was given up, whose connections nothing else would close."""
        if self._joining is not None:
            with suppress(RoborockException):
                await (await self._joining).close()

    async def _update_home(self, session: aiohttp.ClientSession) -> HomeData:
        known = await self._store.get()
        if not self._store.may_ask:
            if known.home_data is None:
                raise PluginError("The devices of the account are not known yet. The plugin asks for them again later.")
            return known.home_data
        await self._store.asks()
        try:
            known.home_data = await self._ask_for_home(session)
        except PluginError as error:
            if isinstance(error, SignInRefused):
                self._on_refused()
            if known.home_data is None:
                raise
            _log.warning("%s The plugin goes on with the devices it knows.", error.message)
        return known.home_data

    async def _ask_for_home(self, session: aiohttp.ClientSession) -> HomeData:
        client = Client(self._signed_in.username, self._signed_in.server, session)
        with _explaining():
            async with asyncio.timeout(REQUEST_SECONDS):
                return await client.get_home_data_v3(self._signed_in.data)
