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
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Self, TypedDict, override

import aiohttp
from reeve import Host, HostError, PluginError
from roborock.data import HomeData, HomeDataRoom, UserData
from roborock.devices.cache import Cache, CacheData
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
from roborock.web_api import IotLoginInfo, RoborockApiClient, UserWebApiClient

from egress import NoWay, Trouble, check_broker, check_web_server, cloud_session, knock
from household import Appliance, Household

REQUEST_SECONDS = 10
"""How long the cloud has for all requests of one step. Reeve gives a start 30 seconds, and the devices take 15."""
HOME_INTERVAL_SECONDS = 40 * 60
"""The least time between two requests for the list of devices, over restarts too. Roborock blocks an address that asks
too often, and the library allows itself 5 requests in an hour and 40 in a day."""

UNANSWERED_REQUESTS = 2
"""How many of these may stay without an answer in that time, because the start was given up or the process ended. Two
such times can lie within an hour."""
RETRY_SECONDS = 60
"""How long the plugin waits before it looks again whether Reeve leads to the cloud."""
LONGEST_RETRY_SECONDS = 10 * 60
"""How long that gets while a look makes or tries a connection to a server of Roborock."""
DAY_SECONDS = 24 * 60 * 60
DAILY_REQUESTS = 40
"""How many requests there may be in a day, those for the names of rooms included."""

SERVERS = {
    "us": "https://usiot.roborock.com",
    "eu": "https://euiot.roborock.com",
    "cn": "https://cniot.roborock.com",
    "ru": "https://ruiot.roborock.com",
}
"""The server of each region."""

NO_ACCOUNT = "Roborock knows no account with this e-mail address there. Check the address and the region."
TOO_OFTEN = "Roborock was asked too often. Wait an hour before you try again."
ASKED_ALL_DAY = (
    f"The cloud of Roborock was asked {DAILY_REQUESTS} times in a day, and it blocks an address that asks too often. "
    "The plugin asks again as soon as a day has passed since the first of them."
)
GOES_ON = "New devices and names of rooms can be missing until then."
LACKS = "New devices and names of rooms can be missing until the cloud is reached."
NOT_STORED = (
    "Reeve cannot store when Roborock was asked, so the plugin does not ask for the devices: "
    "Roborock blocks an address that asks too often."
)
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

HOME = "home"
"""The place of the rooms that are not of a shared device."""

_KEY = "devices"
_OLD_KEY = "account"
"""Where an earlier version kept the keys of the devices."""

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

    def __post_init__(self) -> None:
        """Nothing secret goes anywhere before this was checked."""
        check_web_server(self.server)
        check_web_server(self.data.rriot.r.a)
        check_broker(self.data.rriot.r.m)

    @classmethod
    def of(cls, configuration: Mapping[str, Any]) -> Self:
        try:
            data = UserData.from_dict({} | json.loads(configuration["userData"]))
            return cls(configuration["username"], configuration["baseUrl"], data)
        except AttributeError, TypeError, ValueError:
            raise PluginError("The saved sign-in cannot be read. Edit the configuration and sign in again.") from None

    @property
    def servers(self) -> tuple[str, str]:
        """The one that has the account and the one that has its devices, in the order in which they are asked."""
        assert self.data.rriot.r.a is not None
        return self.server, self.data.rriot.r.a

    @property
    def configuration(self) -> dict[str, str]:
        return {"username": self.username, "baseUrl": self.server, "userData": json.dumps(self.data.as_dict())}


class Client(RoborockApiClient):
    def __init__(self, username: str, server: str | None, session: aiohttp.ClientSession) -> None:
        """Has the same id for an account each time, because the code is asked for and sent back by two clients."""
        if server is not None:
            check_web_server(server)
        super().__init__(username, base_url=server, session=session)
        self._device_identifier = hashlib.sha256(f"reeve {username}".encode()).hexdigest()[:22]

    @override
    async def _get_iot_login_info(self) -> IotLoginInfo:
        info = await super()._get_iot_login_info()
        check_web_server(info.base_url)
        return info


async def ask_for_code(host: Host, username: str, server: str | None) -> str:
    """Has Roborock send a code by e-mail and gives the server that has the account."""
    async with cloud_session(host, REQUEST_SECONDS) as session:
        client = Client(username, server, session)
        with _explaining():
            async with asyncio.timeout(2 * REQUEST_SECONDS):
                await client.request_code_v4()
                return await client.base_url


async def sign_in(host: Host, username: str, server: str, code: str) -> SignIn:
    async with cloud_session(host, REQUEST_SECONDS) as session:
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
        if isinstance(error.__cause__, NoWay):
            raise PluginError(str(error.__cause__)) from None
        if isinstance(error.__cause__, aiohttp.ClientError | TimeoutError | OSError):
            raise PluginError("The cloud of Roborock does not answer.") from None
        raise PluginError(REASONS.get(type(error), "The cloud of Roborock refused the request.")) from None
    except aiohttp.ClientError, TimeoutError:
        raise PluginError("The cloud of Roborock does not answer.") from None
    except AttributeError, LookupError, TypeError, ValueError:
        raise PluginError("The cloud of Roborock gave an answer that the plugin does not understand.") from None


class Asked(TypedDict):
    """When the cloud was asked for something. `unanswered` counts since the last answer."""

    answeredAt: float
    triedAt: float
    unanswered: int


def _never() -> Asked:
    return Asked(answeredAt=0, triedAt=0, unanswered=0)


type Knock = Callable[[], Awaitable[Trouble | None]]
"""Says why a question would not leave Reeve, if so."""


class Store(Cache):
    """Keeps what the library learned about the devices, encrypted in the storage of Reeve.

    It also knows when the cloud was last asked, so that no number of restarts asks too often. A question is stored
    before it is asked, so one that cannot be stored is not asked either.
    """

    def __init__(self, host: Host, account: str | None) -> None:
        self._host = host
        self._account = account
        self._data = CacheData()
        self._home = _never()
        self._rooms: dict[str, Asked] = {}
        self._names: dict[str, list[dict[str, Any]]] = {}
        self._requests: list[float] = []
        self._saved = ""
        self._saving = asyncio.Lock()
        self._asking = asyncio.Lock()
        self._is_away = False
        self.failure = ""
        """What went wrong when the list of devices was last asked for."""
        self.trouble = ""
        """Why Reeve did not lead to the cloud when something was to be asked last."""
        self._knocked_at = 0.0
        self._pause = RETRY_SECONDS
        self._has_left = False
        self.is_list_old = False
        """Whether the list of devices was not asked for because of that or of the limit of a day."""
        self.unnamed: set[str] = set()
        """The places whose names of rooms are not known for such a reason."""

    @override
    async def get(self) -> CacheData:
        return self._data

    @override
    async def set(self, value: CacheData) -> None:
        self._data = value

    async def load(self) -> None:
        with suppress(HostError):
            await self._host.storage_delete({"key": _OLD_KEY})
        stored = await self._host.storage_read_open({"key": _KEY})
        if not stored["found"]:
            return
        record = json.loads(gzip.decompress(base64.b64decode(stored["data"])))
        if record["account"] == self._account:
            self._home = record["home"]
            self.failure = record["failure"]
            self._rooms = record["rooms"]
            self._names = record["names"]
            self._requests = record.get("requests", [])
            self._data = CacheData.from_dict(record["devices"])

    async def save(self) -> bool:
        """Writes what changed since the last time, and says whether that worked."""
        async with self._saving:
            record = {
                "account": self._account,
                "home": self._home,
                "failure": self.failure,
                "rooms": self._rooms,
                "names": self._names,
                "requests": self._requests,
                "devices": self._data.as_dict(),
            }
            text = json.dumps(record)
            if text == self._saved:
                return True
            data = base64.b64encode(gzip.compress(text.encode())).decode()
            try:
                await self._host.storage_put({"key": _KEY, "data": data, "sensitive": True})
            except HostError as error:
                if not self._is_away:
                    _log.warning("What is known about the devices could not be stored: %s", error.message)
                self._is_away = True
                return False
            self._is_away = False
            self._saved = text
            return True

    @property
    def may_ask(self) -> bool:
        return self.is_due and self.is_open

    @property
    def is_open(self) -> bool:
        """Whether anything may be asked now."""
        return self.has_requests_left and not self.is_paused

    @property
    def is_paused(self) -> bool:
        return bool(self.trouble) and abs(time.time() - self._knocked_at) < self._pause

    async def look(self, knock: Knock) -> None:
        """Finds out whether a question would leave Reeve. One that would not is not asked and does not count."""
        if self.is_open:
            trouble, had_left = await knock(), self._has_left
            self.trouble = "" if trouble is None else trouble.text
            self._has_left = trouble is not None and trouble.has_left
            is_again = had_left and self._has_left
            self._pause = min(2 * self._pause, LONGEST_RETRY_SECONDS) if is_again else RETRY_SECONDS
            self._knocked_at = time.time()

    @property
    def reason(self) -> str:
        """Why something was not asked for, and what follows from it."""
        return f"{self.trouble} {LACKS}" if self.has_requests_left else f"{ASKED_ALL_DAY} {GOES_ON}"

    @property
    def retry(self) -> str:
        minutes = self._pause // 60
        return f"The plugin tries again in {'a minute' if minutes == 1 else f'{minutes} minutes'}."

    @property
    def is_due(self) -> bool:
        return _may_ask(self._home)

    @property
    def is_behind(self) -> bool:
        return self.is_list_old or bool(self.unnamed)

    @property
    def has_requests_left(self) -> bool:
        return len(self._requests_of_today()) < DAILY_REQUESTS

    def _requests_of_today(self) -> list[float]:
        now = time.time()
        return [moment for moment in self._requests if abs(now - moment) < DAY_SECONDS]

    async def ask_home(self) -> bool:
        """Notes that the list of devices is asked for now. It must not be when this says no."""
        return await self._note(self._home)

    async def note_home(self, home: HomeData | None, failure: str = "") -> None:
        """Keeps the answer to that at once."""
        self._home = _answered()
        self.failure = failure
        if home is not None:
            self._data.home_data = home
        await self.save()

    def allow_asking(self) -> None:
        self._home = _never()
        self.trouble = ""

    async def rooms(
        self, place: str, ask: Callable[[], Awaitable[list[HomeDataRoom]]], knock: Knock
    ) -> list[HomeDataRoom]:
        """The names of the rooms of the home or of a shared device, asked for as rarely as the devices."""
        async with self._asking:
            asked = self._rooms.setdefault(place, _never())
            if _may_ask(asked):
                await self.look(knock)
            if _may_ask(asked) and not self.is_open and place not in self._names:
                self.unnamed.add(place)
            if _may_ask(asked) and self.is_open and await self._note(asked):
                try:
                    self._names[place] = [room.as_dict() for room in await ask()]
                except Exception:
                    self._rooms[place] = _answered()
                    raise
                self._rooms[place] = _answered()
                await self.save()
        return [HomeDataRoom.from_dict(room) for room in self._names.get(place, [])]

    async def _note(self, asked: Asked) -> bool:
        before, requests = asked.copy(), self._requests
        if not _is_recent(asked["triedAt"]):
            asked["unanswered"] = 0
        asked["triedAt"] = time.time()
        asked["unanswered"] += 1
        self._requests = [*self._requests_of_today(), asked["triedAt"]]
        is_stored = await self.save()
        if not is_stored:
            asked.update(before)
            self._requests = requests
        return is_stored


def _answered() -> Asked:
    now = time.time()
    return Asked(answeredAt=now, triedAt=now, unanswered=0)


def _may_ask(asked: Asked) -> bool:
    is_ignored = asked["unanswered"] >= UNANSWERED_REQUESTS and _is_recent(asked["triedAt"])
    return not is_ignored and not _is_recent(asked["answeredAt"])


def _is_recent(moment: float) -> bool:
    """A clock that was set back makes a moment lie in the future, which is no reason to ask again."""
    return abs(time.time() - moment) < HOME_INTERVAL_SECONDS


class RoomNames(UserWebApiClient):
    """The questions for the names of rooms that the list of devices lacks. The library asks them at each start."""

    def __init__(
        self, client: RoborockApiClient, signed_in: SignIn, store: Store, session: aiohttp.ClientSession
    ) -> None:
        super().__init__(client, signed_in.data)
        self._store = store
        self._knock_at_home = partial(knock, session, *signed_in.servers)
        self._knock_at_shared = partial(knock, session, signed_in.servers[1])

    @override
    async def get_rooms(self) -> list[HomeDataRoom]:
        return await self._store.rooms(HOME, super().get_rooms, self._knock_at_home)

    @override
    async def get_shared_device_rooms(self, device_id: str) -> list[HomeDataRoom]:
        ask = partial(super().get_shared_device_rooms, device_id)
        return await self._store.rooms(device_id, ask, self._knock_at_shared)


class Account:
    """The devices of one account.

    `on_ready` gets each device once it can be used, which can be long after `join`, and `on_refused` is called when
    Roborock does not accept the sign-in.
    """

    def __init__(
        self,
        host: Host,
        signed_in: SignIn,
        store: Store,
        on_ready: Callable[[Appliance], None],
        on_refused: Callable[[], None],
    ) -> None:
        self._host = host
        self._signed_in = signed_in
        self._store = store
        self._on_ready = on_ready
        self._on_refused = on_refused
        self._household: Household | None = None
        self.devices: list[Appliance] | None = None
        """All supported devices, also those that did not answer yet. `None` before the list is known."""

    @property
    def unsupported(self) -> list[tuple[str, str]]:
        return [] if self._household is None else self._household.unsupported

    @property
    def trouble(self) -> str:
        """Why Reeve does not lead to the messages of the devices."""
        return "" if self._household is None else self._household.broker.trouble

    def is_accepted_again(self) -> bool:
        return self._household is not None and self._household.broker.is_accepted_again()

    async def join(self, session: aiohttp.ClientSession) -> None:
        """Gets the list of devices and connects to each. One that does not answer is tried again in the background."""
        await self.close()
        self._store.unnamed.clear()
        client = Client(self._signed_in.username, self._signed_in.server, session)
        await self._update_home(client, session)
        names = RoomNames(client, self._signed_in, self._store, session)
        with _explaining():
            self._household = Household(
                self._host, self._signed_in.data, names, self._store, self._on_ready, self._on_refused
            )
        await self._household.discover_devices()
        self.devices = self._household.appliances

    async def catch_up(self, session: aiohttp.ClientSession) -> None:
        """Asks for the list of devices that had to wait and connects to the new ones. The others are left alone."""
        if self._household is not None and self._store.is_list_old:
            await self._update_home(Client(self._signed_in.username, self._signed_in.server, session), session)
            await self._household.discover_devices()

    async def close(self) -> None:
        if self._household is not None:
            await self._household.close()

    async def _update_home(self, client: Client, session: aiohttp.ClientSession) -> None:
        known = await self._store.get()
        if self._store.is_due:
            await self._store.look(partial(knock, session, *self._signed_in.servers))
        self._store.is_list_old = self._store.is_due and not self._store.is_open
        if not self._store.may_ask:
            if known.home_data is None:
                if self._store.is_paused:
                    raise PluginError(f"{self._store.trouble} {self._store.retry}")
                if not self._store.has_requests_left:
                    raise PluginError(ASKED_ALL_DAY)
                minutes = HOME_INTERVAL_SECONDS // 60
                failure = self._store.failure or "The cloud of Roborock was asked for the devices and did not answer."
                raise PluginError(f"{failure} The plugin asks again {minutes} minutes after its last try.")
            return
        if not await self._store.ask_home():
            if known.home_data is None:
                raise PluginError(NOT_STORED)
            return
        try:
            home = await self._ask_for_home(client)
        except PluginError as error:
            if isinstance(error, SignInRefused):
                self._on_refused()
            await self._store.note_home(None, error.message)
            if known.home_data is None:
                raise
            _log.warning("%s The plugin goes on with the devices it knows.", error.message)
        else:
            await self._store.note_home(home)

    async def _ask_for_home(self, client: Client) -> HomeData:
        with _explaining():
            async with asyncio.timeout(REQUEST_SECONDS):
                return await client.get_home_data_v3(self._signed_in.data)
