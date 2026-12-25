from collections.abc import Awaitable, Callable, Iterator, Mapping
from typing import Any, cast

import reeve
import reeve.devices
from aioshelly.exceptions import DeviceConnectionError, InvalidAuthError, RpcCallError
from aioshelly.rpc_device import RpcDevice
from reeve.devices import Value, channel_of, enum, number, toggle
from reeve.records import (
    CoverDevice,
    DiscoveredCoverDevice,
    DiscoveredLightDevice,
    DiscoveredOutletDevice,
    DiscoveredSceneControllerDevice,
    DiscoveredSensorDevice,
    DiscoveredSmokeCoDetectorDevice,
    DiscoveredSwitchDevice,
    LightDevice,
    OutletDevice,
    PowerSpec,
    SceneControllerDevice,
    SensorDevice,
    SmokeCoDetectorDevice,
    SwitchDevice,
)

LIGHTS = ("light", "cct", "rgb", "rgbw", "rgbcct")
WITH_COLOR = ("rgb", "rgbw", "rgbcct")
WITH_TEMPERATURE = ("cct", "rgbcct")
METERS = ("em", "em1", "pm1")

NAMES = {
    "switch": "Output",
    "cover": "Cover",
    "light": "Light",
    "cct": "CCT light",
    "rgb": "RGB light",
    "rgbw": "RGBW light",
    "rgbcct": "RGBCCT light",
    "em": "Energy Meter",
    "em1": "Energy Meter",
    "pm1": "Energy Meter",
}

SENSORS = {
    "temperature": ("tC", "temperature", "Temperature"),
    "humidity": ("rh", "humidity", "Humidity"),
    "illuminance": ("lux", "illuminance", "Illuminance"),
    "voltmeter": ("voltage", "voltage", "Voltage"),
    "devicepower": ("battery", "batteryLevel", "Battery level"),
    "flood": ("alarm", "leakDetected", "Leak"),
    "motion": ("motion", "motionDetected", "Motion"),
    "occupancy": ("value", "occupancyDetected", "Occupancy"),
    "presence": ("num_objects", "presenceDetected", "Presence"),
    "presencezone": ("value", "presenceDetected", "Presence"),
}
"""For each component of a device the name of its value, and the member of a sensor that this is in Reeve."""

IS_DETECTED = {"flood", "motion", "occupancy", "presence", "presencezone"}
NO_DRIVER = "Sensor driver missing from firmware"

MEASUREMENTS = {
    "power": ("powerWatts", "Power"),
    "energy": ("energyKWh", "Energy"),
    "voltage": ("voltageVolts", "Voltage"),
    "current": ("currentAmperes", "Current"),
}
"""For each measurement of a meter its member in the description of an outlet, and its label."""

LABELS = {
    **{member: label for _, member, label in SENSORS.values()},
    **{member: label for member, (_, label) in MEASUREMENTS.items()},
}

WARMEST_KELVIN, COLDEST_KELVIN = 2700, 6500
SHORTEST_TRANSITION_SECONDS, LONGEST_TRANSITION_SECONDS = 0.5, 10800

COVER_STATES = {"open": "open", "opening": "opening", "closed": "close", "closing": "closing"}
MOVING = ("opening", "closing")

HOLD, RELEASE = "button.hold", "button.release"
PRESSES = {
    "single_push": "button.singleClick",
    "double_push": "button.doubleClick",
    "triple_push": "button.tripleClick",
    "long_push": HOLD,
}
GESTURES = [*PRESSES.values(), RELEASE]

type Readings = Mapping[str, float | None]


class Shelly:
    """What a Shelly device consists of. It calls each part a component, with a key such as `switch:0`."""

    def __init__(self, device: RpcDevice) -> None:
        self.device = device
        self.status: dict[str, Any] = device.status
        self.config: dict[str, Any] = device.config
        self.mac: str = device.shelly["mac"]
        self.name = device.name

    def keys(self, *kinds: str) -> list[str]:
        """The components of these kinds that the device has with its current profile."""
        return [key for key in self.status if key.partition(":")[0] in kinds and self.status[key] is not None]

    def custom_name(self, key: str) -> str | None:
        return _part(self.config, key).get("name")

    def channel_name(self, key: str, *kinds: str) -> str:
        """The name of the device, or of the channel when the device has several of these kinds."""
        if len(self.keys(*kinds)) < 2:
            return self.name
        kind, _, number_ = key.partition(":")
        return self.custom_name(key) or f"{self.name} {NAMES[kind]} {number_}"

    async def call(self, name: str, work: Callable[[], Awaitable[None]]) -> None:
        """Runs a command of the library. `name` is the one of the Reeve device that it is for.

        A refused password closes the connection, and what opens it again reports the refusal.
        """
        if not self.device.connected:
            raise reeve.PluginError(f"{name} cannot be reached.")
        try:
            await work()
        except DeviceConnectionError:
            raise reeve.PluginError(f"{name} does not answer.") from None
        except InvalidAuthError:
            await self.device.shutdown()
            raise reeve.PluginError(f"{name} does not accept the password.") from None
        except RpcCallError as error:
            raise reeve.PluginError(f"{name} did not take the command: {error.message}") from None


def of(device: RpcDevice) -> list[reeve.devices.Device]:
    """The Reeve devices of one Shelly device. One that is alone has the name of the Shelly device."""
    shelly = Shelly(device)
    found = [*_controls(shelly), *_meters(shelly), *_sensors(shelly)]
    if buttons := [key for key in shelly.keys("input") if shelly.config[key]["type"] == "button"]:
        found.append(Buttons(shelly, buttons))
    if len(found) == 1:
        found[0].name = shelly.name
    return found


def _controls(shelly: Shelly) -> Iterator[reeve.devices.Device]:
    is_thermostat = shelly.status["sys"].get("relay_in_thermostat", False)
    for key in [] if is_thermostat else shelly.keys("switch"):
        name = shelly.channel_name(key, "switch")
        if _is_for_light(shelly, key):
            yield Light(shelly, key, name)
        elif "apower" in shelly.status[key]:
            yield Outlet(shelly, key, name)
        else:
            yield Switch(shelly, key, name)
    for key in shelly.keys(*LIGHTS):
        yield Light(shelly, key, shelly.channel_name(key, *LIGHTS))
    for key in shelly.keys("cover"):
        yield Cover(shelly, key, shelly.channel_name(key, "cover"))


def _is_for_light(shelly: Shelly, key: str) -> bool:
    """Whether the owner chose in the Shelly app that a relay switches a lamp."""
    uses: list[str | None] = _part(shelly.config["sys"], "ui_data").get("consumption_types") or []
    channel = int(key.partition(":")[2])
    return channel < len(uses) and (uses[channel] or "").lower().startswith("light")


def _meters(shelly: Shelly) -> Iterator[reeve.devices.Device]:
    for key in shelly.keys("switch", "cover", *LIGHTS, *METERS):
        kind, _, channel = key.partition(":")
        status = shelly.status[key]
        if kind not in METERS and "apower" not in status:
            continue
        siblings = LIGHTS if kind in LIGHTS else (kind,)
        name = shelly.channel_name(key, *siblings)
        readings, exported = _measured(shelly, key)
        if kind in METERS:
            yield Sensor(f"{shelly.mac}-{key}", name, readings)
        elif kind != "switch" or _is_for_light(shelly, key):
            yield Sensor(f"{shelly.mac}-{key}-power", f"{name} power", readings)
        if exported:
            power = readings.get("power")
            export = {"power": None if power is None else max(0, -power), "energy": exported}
            yield Sensor(f"{shelly.mac}-{key}-export", f"{name} export", export)
        if kind == "em":
            for phase in "abc":
                energy = _kwh(_part(shelly.status, f"emdata:{channel}").get(f"{phase}_total_act_energy"))
                members = {
                    "power": status.get(f"{phase}_act_power"),
                    "energy": energy,
                    "voltage": status.get(f"{phase}_voltage"),
                    "current": status.get(f"{phase}_current"),
                }
                yield Sensor(f"{shelly.mac}-{key}-{phase}", f"{name} Phase {phase.upper()}", members)


def _measured(shelly: Shelly, key: str) -> tuple[Readings, float | None]:
    """The measurements of a component, and the energy that went back to the grid."""
    kind, _, channel = key.partition(":")
    status = shelly.status[key]
    if kind == "em":
        data = _part(shelly.status, f"emdata:{channel}")
        readings = {"power": status.get("total_act_power"), "energy": _kwh(data.get("total_act"))}
        return readings | {"current": status.get("total_current")}, _kwh(data.get("total_act_ret"))
    voltage_and_current = {member: status[member] for member in ("voltage", "current") if member in status}
    if kind == "em1":
        data = _part(shelly.status, f"em1data:{channel}")
        readings = {"power": status.get("act_power"), "energy": _kwh(data.get("total_act_energy"))}
        return readings | voltage_and_current, _kwh(data.get("total_act_ret_energy"))
    total = _part(status, "aenergy").get("total")
    returned = _part(status, "ret_aenergy").get("total")
    consumed = total if total is None or returned is None else total - returned
    return {"power": status["apower"], "energy": _kwh(consumed)} | voltage_and_current, _kwh(returned)


def _part(record: Mapping[str, Any], key: str) -> dict[str, Any]:
    """A record in a record. A device leaves out what it does not have, or says that it is nothing."""
    return record.get(key) or {}


def _kwh(watt_hours: float | None) -> float | None:
    return None if watt_hours is None else round(watt_hours / 1000, 6)


def _sensors(shelly: Shelly) -> Iterator[reeve.devices.Device]:
    """A sensor for each number that components have in common, such as the temperature and the humidity of a probe."""
    sensors: dict[str, Sensor] = {}
    for key in shelly.keys(*SENSORS):
        kind, _, channel = key.partition(":")
        status = shelly.status[key]
        value_key, member, _ = SENSORS[kind]
        if value_key not in status or NO_DRIVER in (status.get("errors") or []):
            continue
        value = status[value_key]
        if kind == "devicepower":
            if value is None:
                continue
            value = value["percent"]
        elif kind in IS_DETECTED:
            value = None if value is None else bool(value)
        channel = channel or "0"
        if channel not in sensors:
            suffix = shelly.custom_name(key) or ("sensor" if channel == "0" else f"sensor {channel}")
            sensors[channel] = Sensor(f"{shelly.mac}-sensor:{channel}", f"{shelly.name} {suffix}", {})
        sensors[channel].readings |= {member: value}
    yield from sensors.values()
    for key in shelly.keys("smoke"):
        yield SmokeDetector(shelly, key)


class Component(reeve.devices.Device):
    """A channel of a Shelly device that can be controlled."""

    def __init__(self, shelly: Shelly, key: str, name: str) -> None:
        super().__init__(f"{shelly.mac}-{key}", name)
        self.shelly = shelly
        self.kind, _, channel = key.partition(":")
        self.id = int(channel)
        self.status: dict[str, Any] = shelly.status[key]
        self.config: dict[str, Any] = shelly.config[key]

    async def call(self, work: Callable[[], Awaitable[None]]) -> None:
        await self.shelly.call(self.name, work)


class Switch(Component):
    def description(self) -> DiscoveredSwitchDevice | DiscoveredOutletDevice:
        return {
            "deviceKind": "switch",
            **self.identity,
            "channels": [{"index": 0, "name": self.name, "stateKey": "output", "isControllable": True}],
        }

    def state(self) -> SwitchDevice | OutletDevice:
        return {
            "type": "Switch",
            **self.identity,
            "online": True,
            "channels": [{"index": 0, "isOn": bool(self.status["output"]), "label": self.name}],
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        for key, value in values.items():
            match channel_of(key), value:
                case ("switch.channels[].isOn" | "outlet.channels[].isOn", 0), bool(is_on):
                    await self.call(lambda is_on=is_on: self.shelly.device.switch_set(self.id, is_on))
                case _:
                    raise self.cannot_set(key)


class Outlet(Switch):
    """A relay with a meter. In Reeve only an outlet has members for that."""

    def __init__(self, shelly: Shelly, key: str, name: str) -> None:
        super().__init__(shelly, key, name)
        self.readings, _ = _measured(shelly, key)

    def description(self) -> DiscoveredOutletDevice:
        members = {MEASUREMENTS[member][0]: number(member, MEASUREMENTS[member][1]) for member in self.readings}
        return cast("DiscoveredOutletDevice", {**super().description(), "deviceKind": "outlet", **members})

    def state(self) -> OutletDevice:
        return cast(
            "OutletDevice", {**super().state(), "type": "Outlet", "power": cast("PowerSpec", dict(self.readings))}
        )


class Light(Component):
    """A dimmer or a lamp with colours, or a relay that switches a lamp."""

    @property
    def has_brightness(self) -> bool:
        return self.kind != "switch"

    @property
    def kelvins(self) -> tuple[int, int]:
        warmest, coldest = self.config.get("ct_range") or (WARMEST_KELVIN, COLDEST_KELVIN)
        return warmest, coldest

    def description(self) -> DiscoveredLightDevice:
        description: DiscoveredLightDevice = {
            "deviceKind": "light",
            **self.identity,
            "state": toggle("output", "Power", controllable=True),
        }
        if self.has_brightness:
            description["brightness"] = number(
                "brightness", "Brightness", controllable=True, minimum=0, maximum=100, unit="percent"
            )
            description["transition"] = number(
                "transition_duration",
                "Transition",
                controllable=True,
                minimum=SHORTEST_TRANSITION_SECONDS,
                maximum=LONGEST_TRANSITION_SECONDS,
                step=0.1,
                unit="second",
            )
        if self.kind in WITH_COLOR:
            description["color"] = {
                "redKey": "red",
                "greenKey": "green",
                "blueKey": "blue",
                "displayName": "Color",
                "isControllable": True,
            }
        if self.kind in WITH_TEMPERATURE:
            warmest, coldest = self.kelvins
            description["colorTemperature"] = number(
                "ct", "Color temperature", controllable=True, minimum=warmest, maximum=coldest, unit="kelvin"
            )
        if self.kind == "rgbcct":
            description["colorMode"] = enum("mode", "Color mode", ["rgb", "color_temp"])
        return description

    def state(self) -> LightDevice:
        status = self.status
        state: LightDevice = {
            "type": "Light",
            **self.identity,
            "online": True,
            "isOn": bool(status["output"]),
        }
        if self.has_brightness:
            state["brightness"] = round(status["brightness"])
        is_white = self.kind == "cct" or status.get("mode") == "cct"
        if self.kind == "rgbcct":
            state["colorMode"] = "color_temp" if is_white else "rgb"
        if is_white:
            state["colorTemperature"] = status["ct"]
        elif self.kind in WITH_COLOR:
            red, green, blue = status["rgb"]
            state["color"] = {"red": red, "green": green, "blue": blue}
            if self.kind == "rgbw":
                state["color"]["white"] = status["white"]
        return state

    async def command(self, values: Mapping[str, Value]) -> None:
        params: dict[str, Any] = {}
        transition = None
        for key, value in values.items():
            match key, value:
                case "light.isOn", bool():
                    params["on"] = params.get("on", True) and value
                case "light.brightness", int() | float() if self.has_brightness:
                    params["on"] = params.get("on", True) and round(value) > 0
                    params["brightness"] = round(value)
                case "light.color", {"red": red, "green": green, "blue": blue} if self.kind in WITH_COLOR:
                    params["rgb"] = [red, green, blue]
                    if self.kind == "rgbw":
                        params["white"] = value.get("white") or 0
                    if self.kind == "rgbcct":
                        params["mode"] = "rgb"
                case "light.colorTemperature", int() | float() if self.kind in WITH_TEMPERATURE:
                    warmest, coldest = self.kelvins
                    params["ct"] = min(max(round(value), warmest), coldest)
                    if self.kind == "rgbcct":
                        params["mode"] = "cct"
                case "light.transition", int() | float() if self.has_brightness:
                    transition = max(value, SHORTEST_TRANSITION_SECONDS)
                case _:
                    raise self.cannot_set(key)
        if not params:
            raise reeve.PluginError(
                f"A transition of {self.name} goes together with what is to change.", "INVALID_OPERATION"
            )
        params = {"on": True} | params if params.get("on", True) else {"on": False}
        if transition is not None:
            params["transition_duration"] = transition
        await self.call(lambda: self._set(params))

    async def _set(self, params: dict[str, Any]) -> None:
        device = self.shelly.device
        match self.kind:
            case "switch":
                await device.switch_set(self.id, params["on"])
            case "light":
                await device.light_set(self.id, params)
            case "cct":
                await device.cct_set(self.id, params)
            case "rgb":
                await device.rgb_set(self.id, params)
            case "rgbw":
                await device.rgbw_set(self.id, params)
            case _:
                await device.rgbcct_set(self.id, params)


class Cover(Component):
    """A cover knows its position after a calibration, and before that only whether it reached an end."""

    @property
    def has_position(self) -> bool:
        return bool(self.status.get("pos_control"))

    @property
    def has_tilt(self) -> bool:
        return bool(_part(self.config, "slat").get("enable"))

    @property
    def is_moving(self) -> bool:
        return self.status["state"] in MOVING

    def description(self) -> DiscoveredCoverDevice:
        description: DiscoveredCoverDevice = {
            "deviceKind": "cover",
            **self.identity,
            "position": number(
                "current_pos", "Position", controllable=self.has_position, minimum=0, maximum=100, unit="percent"
            ),
            "stateControl": enum("state", "State", ["open", "close", "stop"], controllable=True),
            "moving": toggle("moving", "Moving"),
        }
        if self.has_tilt:
            description["tiltPercent"] = number(
                "slat_pos", "Tilt", controllable=True, minimum=0, maximum=100, unit="percent"
            )
        return description

    def state(self) -> CoverDevice:
        position = self.status.get("current_pos") if self.has_position else None
        state = COVER_STATES.get(self.status["state"])
        if position is not None and not self.is_moving:
            state = "close" if position == 0 else "open"
        return {
            "type": "Cover",
            **self.identity,
            "online": True,
            "position": position,
            "state": state,
            "moving": self.is_moving,
            "tiltPercent": self.status.get("slat_pos") if self.has_tilt else None,
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        device = self.shelly.device
        target: dict[str, int] = {}
        for key, value in values.items():
            match key, value:
                case "cover.position", int() | float() if self.has_position:
                    target["pos"] = round(value)
                case "cover.tiltPercent", int() | float() if self.has_tilt:
                    target["slat_pos"] = round(value)
                case "cover.state", "open":
                    await self.call(lambda: device.cover_open(self.id))
                case "cover.state", "close":
                    await self.call(lambda: device.cover_close(self.id))
                case "cover.state", "stop":
                    await self.call(lambda: device.cover_stop(self.id))
                case _:
                    raise self.cannot_set(key)
        if target:
            await self.call(lambda: device.cover_set_position(self.id, **target))


class Sensor(reeve.devices.Device):
    def __init__(self, source_id: str, name: str, readings: Mapping[str, float | None]) -> None:
        super().__init__(source_id, name)
        self.readings: dict[str, float | None] = dict(readings)

    def description(self) -> DiscoveredSensorDevice:
        members = {
            member: (toggle if member.endswith("Detected") else number)(member, LABELS[member])
            for member in self.readings
        }
        return cast("DiscoveredSensorDevice", {"deviceKind": "sensor", **self.identity, **members})

    def state(self) -> SensorDevice:
        return cast("SensorDevice", {"type": "Sensor", **self.identity, "online": True, **self.readings})


class SmokeDetector(reeve.devices.Device):
    def __init__(self, shelly: Shelly, key: str) -> None:
        super().__init__(f"{shelly.mac}-{key}", f"{shelly.name} {shelly.custom_name(key) or 'smoke'}")
        self.status: dict[str, Any] = shelly.status[key]

    def description(self) -> DiscoveredSmokeCoDetectorDevice:
        return {
            "deviceKind": "smokeCoDetector",
            **self.identity,
            "smoke": toggle("alarm", "Smoke"),
            "muted": toggle("mute", "Muted"),
        }

    def state(self) -> SmokeCoDetectorDevice:
        return {
            "type": "SmokeCoDetector",
            **self.identity,
            "online": True,
            "smokeDetected": self.status.get("alarm"),
            "muted": self.status.get("mute"),
        }


class Buttons(reeve.devices.Device):
    """The inputs of a Shelly device that are set to the type button. The number of an input is its index."""

    def __init__(self, shelly: Shelly, keys: list[str]) -> None:
        super().__init__(f"{shelly.mac}-inputs", f"{shelly.name} buttons")
        self.labels = {
            int(key.partition(":")[2]): shelly.custom_name(key) or key.replace("input:", "Input ") for key in keys
        }

    def description(self) -> DiscoveredSceneControllerDevice:
        return {
            "deviceKind": "sceneController",
            **self.identity,
            "availableEventTypes": GESTURES,
            "channels": [
                {"index": index, "name": label, "availableEventTypes": GESTURES} for index, label in self.labels.items()
            ],
        }

    def state(self) -> SceneControllerDevice:
        return {
            "type": "SceneController",
            **self.identity,
            "online": True,
            "buttons": [{"index": index, "label": label} for index, label in self.labels.items()],
        }
