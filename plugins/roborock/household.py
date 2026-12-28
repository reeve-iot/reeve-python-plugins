"""The devices of an account and their connections, put together from the parts of the device library.

`create_device_manager` of the library does the same and keeps the parts to itself. The plugin needs them:

- A connection that is given up while the device still answers its first questions stays open, so `close` has to know
  all of them.
- A refused sign-in to the broker is tried again whenever a device is asked. `Broker` makes a pause instead.
- An answer that the library cannot read ends the connecting of all devices. `Appliance` tries that device again later.
"""

import asyncio
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast, override
from weakref import WeakSet

from reeve import Host
from roborock.data import HomeData, HomeDataDevice, HomeDataProduct, RoborockCategory, UserData
from roborock.devices.cache import Cache, DeviceCache
from roborock.devices.device import RoborockDevice
from roborock.devices.device_manager import DeviceManager, UnsupportedDeviceError
from roborock.devices.rpc.b01_q7_channel import DecodedB01Response, Q7RpcChannel, create_b01_q7_channel
from roborock.devices.rpc.b01_q10_channel import create_b01_q10_channel
from roborock.devices.rpc.v1_channel import V1Channel
from roborock.devices.traits import Trait, a01, b01, v1
from roborock.devices.transport.channel import Channel
from roborock.devices.transport.local_channel import LocalChannel, LocalSession
from roborock.devices.transport.mqtt_channel import MqttChannel, create_mqtt_channel
from roborock.diagnostics import Diagnostics
from roborock.exceptions import RoborockException, RoborockUnsupportedFeature
from roborock.mqtt.health_manager import HealthManager
from roborock.mqtt.session import MqttParams, MqttQos, MqttSession, MqttSessionException, MqttSessionUnauthorized
from roborock.protocol import create_mqtt_params
from roborock.protocols.b01_q7_protocol import CommandType
from roborock.protocols.v1_protocol import create_security_data
from roborock.web_api import UserWebApiClient

from egress import ReeveMqttSession

REFUSAL_PAUSE_SECONDS = 6 * 60 * 60
"""How long the broker is left alone after it refused the sign-in. The library waits as long when that happens later."""
FAILURES = {"fail", "failed", "error"}
"""Results that are no success, although the answer has no error. Some devices give them in a list."""


class Refused(RoborockException):
    """The device answered and said that it does not do this."""


class Unconfirmed(RoborockException):
    """The answer to a command says neither that it was done nor that it was not."""


def confirm(result: object) -> None:
    """Fails for an answer of a vacuum in the home network that does not say that the command was done.

    The library gives an empty record for the bare word "ok". An empty list and numbers from 0 up count as done too.
    """
    check(result)
    if result == ["unknown_method"]:
        raise RoborockUnsupportedFeature("The device does not know the command")
    parts = cast("list[object]", result) if isinstance(result, list) else [result]
    if result != {} and not all(map(_is_success, parts)):
        raise Unconfirmed("The device answered something else")


def _is_success(part: object) -> bool:
    return part == "ok" or (isinstance(part, int) and part is not False and part >= 0)


def check(result: object) -> None:
    """Fails for an answer to a command that says it was not done."""
    for word in cast("list[object]", result) if isinstance(result, list) else [result]:
        if isinstance(word, str) and word.lower() in FAILURES:
            raise RoborockException("The device says that it failed")


class Broker(MqttSession):
    """The connection to the MQTT broker of the cloud, which is made when a device first needs it."""

    def __init__(self, host: Host, params: MqttParams, on_refused: Callable[[], None]) -> None:
        def refused() -> None:
            self._was_refused = True
            on_refused()

        self._session = ReeveMqttSession(host, replace(params, unauthorized_hook=refused))
        self._starting = asyncio.Lock()
        self._is_started = False
        self._is_closed = False
        self._was_refused = False
        self._resumes_at = 0.0

    @property
    @override
    def connected(self) -> bool:
        return self._session.connected

    @property
    @override
    def health_manager(self) -> HealthManager:
        return self._session.health_manager

    @property
    def trouble(self) -> str:
        return self._session.trouble

    def is_accepted_again(self) -> bool:
        """Whether the broker took the sign-in after it had refused it. Says so once."""
        is_so = self._was_refused and self.connected
        if is_so:
            self._was_refused = False
        return is_so

    async def _start(self) -> None:
        async with self._starting:
            if self._is_closed:
                raise MqttSessionException("The connection to the broker is closed")
            if self._is_started:
                return
            if time.monotonic() < self._resumes_at:
                raise MqttSessionException("The broker refused the sign-in and is left alone for a while")
            try:
                await self._session.start()
            except MqttSessionUnauthorized:
                self._resumes_at = time.monotonic() + REFUSAL_PAUSE_SECONDS
                raise
            self._is_started = True

    @override
    async def subscribe(self, device_id: str, callback: Callable[[bytes], None]) -> Callable[[], None]:
        await self._start()
        return await self._session.subscribe(device_id, callback)

    @override
    async def publish(self, topic: str, message: bytes, qos: MqttQos = MqttQos.AT_MOST_ONCE) -> None:
        await self._start()
        await self._session.publish(topic, message, qos=qos)

    @override
    async def restart(self) -> None:
        await self._session.restart()

    @override
    async def close(self) -> None:
        self._is_closed = True
        await self._session.close()


class HomeChannel(V1Channel):
    """The way to a vacuum in the home network, or through the cloud when there is none."""

    def release(self) -> None:
        """Closes what a connecting that was given up left open."""
        self._teardown()


class Appliance(RoborockDevice):
    """A device whose connecting never fails for good, and which lets go of everything."""

    @override
    async def connect(self) -> None:
        try:
            await super().connect()
        except RoborockException:
            raise
        except Exception as error:
            raise RoborockException(f"The device gave an odd answer: {type(error).__name__}") from error

    def release(self) -> None:
        if isinstance(self._channel, HomeChannel):
            self._channel.release()


class Q7Channel(Q7RpcChannel):
    """The questions and orders to a Q7. Every failure is an exception of the library here."""

    def __init__(self, channel: Q7RpcChannel) -> None:
        self._channel = channel

    @override
    async def send_command(self, command: CommandType, params: Any = None) -> DecodedB01Response:
        try:
            answer = await self._channel.send_command(command, params)
        except RoborockException as error:
            if str(error).startswith("B01 command failed with code"):
                raise Refused("The device refused it") from None
            raise
        except Exception as error:
            raise RoborockException(f"A message could not be read: {type(error).__name__}") from error
        result = answer.get("result") if isinstance(answer, dict) else answer
        check(result)
        return answer


class Household(DeviceManager):
    """Makes the devices of the account. `on_ready` gets each once it can be used."""

    def __init__(
        self,
        host: Host,
        data: UserData,
        web_api: UserWebApiClient,
        cache: Cache,
        on_ready: Callable[[Appliance], None],
        on_refused: Callable[[], None],
    ) -> None:
        self._data = data
        self._params = create_mqtt_params(data.rriot)
        self.broker = Broker(host, self._params, on_refused)
        super().__init__(web_api, self._create, self.broker, cache, Diagnostics())
        self._on_ready = on_ready
        self._local: WeakSet[LocalChannel] = WeakSet()
        self.appliances: list[Appliance] = []
        self.unsupported: list[tuple[str, str]] = []
        """The name and the model of each device that the library has no support for."""

    @override
    async def close(self) -> None:
        await asyncio.gather(*(device.close() for device in self.appliances), return_exceptions=True)
        for device in self.appliances:
            device.release()
        for channel in self._local:
            if channel.is_connected:
                channel.close()
        await self.broker.close()

    def _create(self, home: HomeData, info: HomeDataDevice, product: HomeDataProduct) -> Appliance:
        mqtt = create_mqtt_channel(self._data, self._params, self.broker, info)
        channel, trait = self._parts(home, info, product, mqtt)
        device = Appliance(info, product, channel, trait)
        device.add_ready_callback(lambda _: self._on_ready(device))
        self.appliances.append(device)
        return device

    def _parts(
        self, home: HomeData, info: HomeDataDevice, product: HomeDataProduct, mqtt: MqttChannel
    ) -> tuple[Channel, Trait]:
        model = product.model.split(".")[-1]
        match info.pv, product.category:
            case "1.0", RoborockCategory.VACUUM:
                return self._vacuum(home, info, product, mqtt)
            case "A01", RoborockCategory.WET_DRY_VAC | RoborockCategory.WASHING_MACHINE:
                return mqtt, a01.create(product, mqtt, device_status=info.device_status)
            case "B01", _ if "ss" in model:
                channel = create_b01_q10_channel(mqtt)
                return channel, b01.q10.create(channel)
            case "B01", _ if "sc" in model:
                return self._q7(info, product, mqtt)
            case _:
                if (info.name, product.model) not in self.unsupported:
                    self.unsupported.append((info.name, product.model))
                raise UnsupportedDeviceError(product.model)

    def _vacuum(
        self, home: HomeData, info: HomeDataDevice, product: HomeDataProduct, mqtt: MqttChannel
    ) -> tuple[Channel, Trait]:
        cache = DeviceCache(info.duid, self._cache)
        channel = HomeChannel(
            info.duid, create_security_data(self._data.rriot), mqtt, self._local_session(info), device_cache=cache
        )
        trait = v1.create(
            info.duid,
            product,
            home,
            channel.rpc_channel,
            channel.mqtt_rpc_channel,
            channel.map_rpc_channel,
            channel.blob_rpc_channel,
            channel.add_dps_listener,
            self._web_api,
            device_cache=cache,
            region=self._data.region,
        )
        return channel, trait

    def _q7(self, info: HomeDataDevice, product: HomeDataProduct, mqtt: MqttChannel) -> tuple[Channel, Trait]:
        """The library needs a serial number, but only for the map. The id takes the place of one that is missing."""
        info = replace(info, sn=info.sn or info.duid)
        channel = create_b01_q7_channel(info, product, mqtt)
        return channel, b01.q7.create(product, info, rpc_channel=Q7Channel(channel), map_rpc_channel=channel)

    def _local_session(self, info: HomeDataDevice) -> LocalSession:
        def channel(host: str) -> LocalChannel:
            made = LocalChannel(host, info.local_key, info.duid)
            self._local.add(made)
            return made

        return channel
