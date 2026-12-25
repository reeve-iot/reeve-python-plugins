import colorsys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, cast

import reeve
import reeve.devices
from pyfritzhome import Fritzhome, FritzhomeDevice, InvalidError
from pyfritzhome.devicetypes import FritzhomeTrigger
from pyfritzhome.devicetypes.fritzhomedevicebutton import FritzhomeButton
from pyfritzhome.devicetypes.fritzhomedevicefeatures import FritzhomeDeviceFeatures
from reeve.devices import Value, channel_of, enum, number, toggle
from reeve.records import (
    ClimateDevice,
    CoverDevice,
    DiscoveredClimateDevice,
    DiscoveredCoverDevice,
    DiscoveredLightDevice,
    DiscoveredOutletDevice,
    DiscoveredSceneControllerDevice,
    DiscoveredSensorDevice,
    DiscoveredSwitchDevice,
    LightDevice,
    OutletDevice,
    PowerSpec,
    SceneControllerDevice,
    SensorDevice,
    SwitchDevice,
)
from requests import HTTPError

from connection import Box

LOWEST_CELSIUS, HIGHEST_CELSIUS = 8, 28
OFF_CELSIUS, ON_CELSIUS = 126.5, 127.0
"""What the library reports for a valve that is closed for good and for one that is open for good."""
CLOSE_VALVE, OPEN_VALVE = 0, 100
"""What the library takes for them: anything below the lowest and above the highest temperature."""

COLOR_MODES = {"1": "rgb", "4": "color_temp"}
WARMEST_KELVIN, COLDEST_KELVIN = 2700, 6500

SINGLE_CLICK = "button.singleClick"

METER = {
    "power": ("powerWatts", "Power", 1000),
    "energy": ("energyKWh", "Energy", 1),
    "voltage": ("voltageVolts", "Voltage", 1000),
    "current": ("currentAmperes", "Current", 1000),
}
"""For each reading its feature of an outlet, its name, and what the box divides one unit of Reeve into."""

TEMPERATURE = {"key": "temperature", "displayName": "Temperature", "valueType": "Number", "unit": "°C"}
WINDOW_OPEN = {"key": "windowOpen", "displayName": "Open window detected", "valueType": "Boolean"}


@dataclass(frozen=True)
class Palette:
    """What a coloured lamp can show: the pairs of hue and saturation, from 0 to 359 and to 255, and the whites."""

    colors: Sequence[tuple[int, int]] = ()
    warmest: int = WARMEST_KELVIN
    coldest: int = COLDEST_KELVIN


class Home:
    """The smart home devices of a FRITZ!Box."""

    def __init__(self, box: Box) -> None:
        self._box = box
        self._has_routines: bool | None = None
        self._palettes: dict[str, Palette] = {}

    async def read(self) -> list[reeve.devices.Device]:
        """The devices there are now, with their newest values."""
        return await self._box.ask(self._read)

    def _read(self) -> list[reeve.devices.Device]:
        library = self._box.library
        library.update_devices(ignore_removed=False)
        if self._has_routines is None:
            self._has_routines = _has_routines(library)
        if self._has_routines:
            library.update_triggers(ignore_removed=False)
        found: dict[str, FritzhomeDevice] = library.get_devices_as_dict() or {}
        routines: list[FritzhomeTrigger] = library.get_triggers() if self._has_routines else []
        devices = [device for unit in found.values() for device in self._devices_of(unit, found)]
        return [*devices, *(Routine(self._box, routine) for routine in routines)]

    def _devices_of(
        self, unit: FritzhomeDevice, found: Mapping[str, FritzhomeDevice]
    ) -> Sequence[reeve.devices.Device]:
        """A device that consists of units has one entry for itself, which may know the battery, and one for each."""
        if unit.has_thermostat:
            return [Thermostat(self._box, unit)]
        if unit.has_lightbulb:
            return [Light(self._box, unit, self._palette_of(unit))]
        if unit.has_blind:
            return [Blind(self._box, unit)]
        if unit.has_switch:
            return [Plug(self._box, unit)]
        measures = unit.has_temperature_sensor or unit.has_humidity_sensor or unit.has_powermeter or unit.has_alarm
        whole = found.get(unit.device_and_unit_id[0], unit)
        powered_by = whole if _battery(unit)[0] is None else unit
        if unit.has_button:
            return [Buttons(unit), *([Sensor(unit, None)] if measures else [])]
        return [Sensor(unit, powered_by)] if measures else []

    def _palette_of(self, lamp: FritzhomeDevice) -> Palette:
        if not lamp.has_color or not lamp.present:
            return self._palettes.get(lamp.ain, Palette())
        if lamp.ain not in self._palettes:
            colors = [(int(hue), int(sat)) for tones in lamp.get_colors().values() for hue, sat, _ in tones]
            whites = [int(kelvin) for kelvin in lamp.get_color_temps()] or [WARMEST_KELVIN, COLDEST_KELVIN]
            self._palettes[lamp.ain] = Palette(colors, min(whites), max(whites))
        return self._palettes[lamp.ain]


class Thermostat(reeve.devices.Device):
    def __init__(self, box: Box, unit: FritzhomeDevice) -> None:
        super().__init__(unit.ain, unit.name)
        self.box = box
        self.unit = unit

    @property
    def mode(self) -> str:
        unit = self.unit
        is_closed = unit.summer_active or unit.target_temperature == OFF_CELSIUS
        return "system_off" if is_closed and not unit.holiday_active else "heat"

    @property
    def preset(self) -> str | None:
        unit = self.unit
        if unit.holiday_active or unit.summer_active:
            return None
        if unit.boost_active or unit.target_temperature == ON_CELSIUS:
            return "boost"
        if unit.target_temperature is None:
            return None
        return {unit.eco_temperature: "eco", unit.comfort_temperature: "comfort"}.get(unit.target_temperature)

    def description(self) -> DiscoveredClimateDevice:
        description: DiscoveredClimateDevice = {
            "deviceKind": "climate",
            **self.identity,
            "currentTemperature": number("tist", "Temperature"),
            "targetTemperature": number(
                "tsoll",
                "Target temperature",
                controllable=True,
                minimum=LOWEST_CELSIUS,
                maximum=HIGHEST_CELSIUS,
                step=0.5,
            ),
            "mode": enum("mode", "Mode", ["system_off", "heat"], controllable=True),
            "preset": enum("preset", "Preset", ["comfort", "eco", "boost"], controllable=True),
            "comfortTemperature": number("komfort", "Comfort temperature"),
            "ecoTemperature": number("absenk", "Eco temperature"),
            "awayMode": enum("holidayactive", "Holiday", ["enabled", "disabled"]),
            "childLock": enum("devicelock", "Child lock", ["locked", "unlocked"]),
            "unmappedProperties": [cast("Any", WINDOW_OPEN | {"isControllable": False})],
        }
        if not self.unit.is_group:
            description["batteryLevel"] = number("battery", "Battery level")
            description["batteryLow"] = toggle("batterylow", "Battery low")
        return description

    def state(self) -> ClimateDevice:
        unit = self.unit
        target = unit.target_temperature
        measured = unit.temperature if unit.has_temperature_sensor else None
        return {
            "type": "Climate",
            **self.identity,
            "online": bool(unit.present),
            "currentTemperature": unit.actual_temperature if measured is None else measured,
            "targetTemperature": None if target in (OFF_CELSIUS, ON_CELSIUS) else target,
            "mode": self.mode,
            "preset": self.preset,
            "comfortTemperature": unit.comfort_temperature,
            "ecoTemperature": unit.eco_temperature,
            "awayMode": _token(unit.holiday_active, "enabled", "disabled"),
            "childLock": _token(unit.device_lock, "locked", "unlocked"),
            "batteryLevel": unit.battery_level,
            "batteryLow": unit.battery_low,
            "unmappedProperties": [cast("Any", WINDOW_OPEN | {"currentValue": _text(unit.window_open)})],
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        unit = self.unit
        celsius: float | None = None
        for key, value in values.items():
            match key, value:
                case "climate.targetTemperature", int() | float():
                    celsius = value
                case "climate.mode", "system_off":
                    celsius = CLOSE_VALVE
                case "climate.mode", "heat":
                    pass
                case "climate.preset", "comfort":
                    celsius = unit.comfort_temperature
                case "climate.preset", "eco":
                    celsius = unit.eco_temperature
                case "climate.preset", "boost":
                    celsius = OPEN_VALVE
                case _:
                    raise self.cannot_set(key)
        if unit.holiday_active or unit.summer_active:
            season = "holiday" if unit.holiday_active else "summer"
            raise reeve.PluginError(
                f"{self.name} is in {season} mode, which is changed in the FRITZ!Box.", "INVALID_OPERATION"
            )
        _refuse_locked(unit)
        if celsius is None and self.mode == "system_off":
            celsius = self._scheduled_celsius
        if celsius is not None:
            await self.box.ask(partial(unit.set_target_temperature, celsius, wait=True))

    @property
    def _scheduled_celsius(self) -> float | None:
        """The temperature of the schedule now, which is the one of the two that it does not change to next."""
        unit = self.unit
        changes_to_comfort = unit.nextchange_endperiod and unit.nextchange_temperature != unit.eco_temperature
        return unit.eco_temperature if changes_to_comfort else unit.comfort_temperature


class Light(reeve.devices.Device):
    def __init__(self, box: Box, lamp: FritzhomeDevice, palette: Palette) -> None:
        super().__init__(lamp.ain, lamp.name)
        self.box = box
        self.lamp = lamp
        self.palette = palette

    def description(self) -> DiscoveredLightDevice:
        description: DiscoveredLightDevice = {
            "deviceKind": "light",
            **self.identity,
            "state": toggle("simpleonoff", "Power", controllable=True),
        }
        if self.lamp.has_level:
            description["brightness"] = number(
                "levelpercentage", "Brightness", controllable=True, minimum=0, maximum=100, unit="percent"
            )
        if self.lamp.has_color:
            description["color"] = {
                "redKey": "red",
                "greenKey": "green",
                "blueKey": "blue",
                "displayName": "Color",
                "isControllable": True,
            }
            description["colorTemperature"] = number(
                "temperature",
                "Color temperature",
                controllable=True,
                minimum=self.palette.warmest,
                maximum=self.palette.coldest,
                unit="kelvin",
            )
            description["colorMode"] = enum("current_mode", "Color mode", list(COLOR_MODES.values()))
        return description

    def state(self) -> LightDevice:
        lamp = self.lamp
        state: LightDevice = {
            "type": "Light",
            **self.identity,
            "online": bool(lamp.present),
            "isOn": bool(lamp.state),
            "brightness": lamp.levelpercentage,
        }
        if lamp.has_color:
            mode = state["colorMode"] = COLOR_MODES.get(lamp.color_mode or "")
            state["colorTemperature"] = lamp.color_temp if mode == "color_temp" else None
            hue, saturation = lamp.unmapped_hue, lamp.unmapped_saturation
            if mode == "rgb" and hue is not None and saturation is not None:
                red, green, blue = colorsys.hsv_to_rgb(hue / 360, saturation / 255, 1)
                state["color"] = {"red": round(red * 255), "green": round(green * 255), "blue": round(blue * 255)}
        return state

    async def command(self, values: Mapping[str, Value]) -> None:
        lamp = self.lamp
        steps = [partial(lamp.set_state_on, wait=True)]
        is_off = False
        for key, value in values.items():
            match key, value:
                case "light.isOn", bool():
                    is_off = is_off or not value
                case "light.brightness", int() | float() if lamp.has_level:
                    is_off = is_off or round(value) == 0
                    steps.insert(0, partial(lamp.set_level_percentage, round(value), wait=True))
                case "light.color", {"red": int(red), "green": int(green), "blue": int(blue)} if lamp.has_color:
                    steps.insert(0, self._show(red, green, blue))
                case "light.colorTemperature", int() | float() if lamp.has_color:
                    steps.insert(0, partial(lamp.set_color_temp, round(value), wait=True))
                case _:
                    raise self.cannot_set(key)
        if is_off:
            steps = [partial(lamp.set_state_off, wait=True)]

        def take_steps() -> None:
            for step in steps:
                step()

        await self.box.ask(take_steps)

    def _show(self, red: int, green: int, blue: int) -> partial[None]:
        """A lamp that cannot show every colour gets the nearest one of those it has, once the box named them."""
        if not self.palette.colors:
            raise self.cannot_set("light.color")
        hue, saturation, _ = colorsys.rgb_to_hsv(red, green, blue)
        degrees, strength = round(hue * 360) % 360, round(saturation * 255)
        if self.lamp.fullcolorsupport:
            return partial(self.lamp.set_unmapped_color, (degrees, strength), wait=True)

        def distance(color: tuple[int, int]) -> tuple[int, int]:
            apart = abs(color[0] - degrees)
            return min(apart, 360 - apart), abs(color[1] - strength)

        return partial(self.lamp.set_color, min(self.palette.colors, key=distance), wait=True)


class Blind(reeve.devices.Device):
    """The box counts how far a blind is closed, and Reeve how far it is open."""

    def __init__(self, box: Box, unit: FritzhomeDevice) -> None:
        super().__init__(unit.ain, unit.name)
        self.box = box
        self.unit = unit

    def description(self) -> DiscoveredCoverDevice:
        return {
            "deviceKind": "cover",
            **self.identity,
            "position": number(
                "levelpercentage", "Position", controllable=True, minimum=0, maximum=100, unit="percent"
            ),
            "stateControl": enum("blind", "State", ["open", "close", "stop"], controllable=True),
        }

    def state(self) -> CoverDevice:
        closed = self.unit.levelpercentage
        return {
            "type": "Cover",
            **self.identity,
            "online": bool(self.unit.present),
            "position": None if closed is None else 100 - closed,
            "state": None if closed is None else "close" if closed == 100 else "open",
            "deviceClass": "blind",
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        unit = self.unit
        for key, value in values.items():
            match key, value:
                case "cover.position", int() | float():
                    await self.box.ask(partial(unit.set_level_percentage, 100 - round(value), wait=True))
                case "cover.state", "open":
                    await self.box.ask(partial(unit.set_blind_open, wait=True))
                case "cover.state", "close":
                    await self.box.ask(partial(unit.set_blind_close, wait=True))
                case "cover.state", "stop":
                    await self.box.ask(partial(unit.set_blind_stop, wait=True))
                case _:
                    raise self.cannot_set(key)


class Plug(reeve.devices.Device):
    def __init__(self, box: Box, unit: FritzhomeDevice) -> None:
        super().__init__(unit.ain, unit.name)
        self.box = box
        self.unit = unit
        self.has_locks = FritzhomeDeviceFeatures.SWITCH in (unit.supported_features or [])

    def description(self) -> DiscoveredOutletDevice:
        description: dict[str, Any] = {
            "deviceKind": "outlet",
            **self.identity,
            "channels": [{"index": 0, "name": self.name, "stateKey": "state", "isControllable": True}],
        }
        if self.unit.has_powermeter:
            description |= {feature: number(member, name) for member, (feature, name, _) in METER.items()}
        if self.has_locks:
            description["childLock"] = enum("devicelock", "Child lock", ["locked", "unlocked"])
        if self.unit.has_temperature_sensor:
            description["unmappedProperties"] = [TEMPERATURE | {"isControllable": False}]
        return cast("DiscoveredOutletDevice", description)

    def state(self) -> OutletDevice:
        unit = self.unit
        state: OutletDevice = {
            "type": "Outlet",
            **self.identity,
            "online": bool(unit.present) and not _is_without_mains(unit),
            "channels": [{"index": 0, "isOn": bool(unit.switch_state), "label": self.name}],
        }
        if unit.has_powermeter:
            state["power"] = cast("PowerSpec", _readings(unit))
        if self.has_locks:
            state["childLock"] = _token(unit.device_lock, "locked", "unlocked")
        if unit.has_temperature_sensor:
            state["unmappedProperties"] = [cast("Any", TEMPERATURE | {"currentValue": _text(unit.temperature)})]
        return state

    async def command(self, values: Mapping[str, Value]) -> None:
        unit = self.unit
        for key, value in values.items():
            match channel_of(key), value:
                case ("outlet.channels[].isOn", 0), bool():
                    _refuse_locked(unit)
                    switch = unit.set_switch_state_on if value else unit.set_switch_state_off
                    await self.box.ask(partial(switch, wait=True))
                case _:
                    raise self.cannot_set(key)


class Sensor(reeve.devices.Device):
    """What a device without another kind measures. Beside its buttons a device has one with an id of its own."""

    def __init__(self, unit: FritzhomeDevice, powered_by: FritzhomeDevice | None) -> None:
        if powered_by is None:
            super().__init__(f"{unit.ain}-sensor", f"{unit.name} sensor")
        else:
            super().__init__(unit.ain, unit.name)
        self.unit = unit
        self.powered_by = powered_by

    def description(self) -> DiscoveredSensorDevice:
        unit = self.unit
        low, level = _battery(self.powered_by)
        members: dict[str, Any] = {}
        if unit.has_temperature_sensor:
            members["temperature"] = number("celsius", "Temperature")
        if unit.has_humidity_sensor:
            members["humidity"] = number("rel_humidity", "Humidity")
        if unit.has_powermeter:
            members |= {member: number(member, name) for member, (_, name, _) in METER.items()}
        if unit.has_alarm:
            members["contactOpen"] = toggle("alert", "Open")
        if low is not None:
            members["batteryLow"] = toggle("batterylow", "Battery low")
        if level is not None:
            members["batteryLevel"] = number("battery", "Battery level")
        return cast("DiscoveredSensorDevice", {"deviceKind": "sensor", **self.identity, **members})

    def state(self) -> SensorDevice:
        unit = self.unit
        low, level = _battery(self.powered_by)
        state: SensorDevice = {
            "type": "Sensor",
            **self.identity,
            "online": bool(unit.present) and not _is_without_mains(unit),
            "temperature": unit.temperature,
            "humidity": unit.rel_humidity,
            "contactOpen": unit.alert_state,
            "batteryLow": low,
            "batteryLevel": level,
        }
        return cast("SensorDevice", {**state, **(_readings(unit) if unit.has_powermeter else {})})


class Buttons(reeve.devices.Device):
    def __init__(self, unit: FritzhomeDevice) -> None:
        super().__init__(unit.ain, unit.name)
        self.unit = unit
        found: dict[str, FritzhomeButton] = getattr(unit, "buttons", {})
        self.buttons = [found[ain] for ain in sorted(found)]
        """A device that has not been there since the start has none yet."""

    def description(self) -> DiscoveredSceneControllerDevice:
        description: DiscoveredSceneControllerDevice = {
            "deviceKind": "sceneController",
            **self.identity,
            "availableEventTypes": [SINGLE_CLICK],
            "channels": [
                {"index": index, "name": self._label(button), "availableEventTypes": [SINGLE_CLICK]}
                for index, button in enumerate(self.buttons)
            ],
        }
        low, level = _battery(self.unit)
        if low is not None:
            description["batteryLow"] = toggle("batterylow", "Battery low")
        if level is not None:
            description["batteryLevel"] = number("battery", "Battery level")
        return description

    def state(self) -> SceneControllerDevice:
        return {
            "type": "SceneController",
            **self.identity,
            "online": bool(self.unit.present),
            "buttons": [{"index": index, "label": self._label(button)} for index, button in enumerate(self.buttons)],
            "batteryLow": self.unit.battery_low,
            "batteryLevel": self.unit.battery_level,
        }

    def _label(self, button: FritzhomeButton) -> str:
        return str(button.name).removeprefix(f"{self.name}: ")


class Routine(reeve.devices.Device):
    """A routine of the box, which runs only while it is active."""

    def __init__(self, box: Box, routine: FritzhomeTrigger) -> None:
        super().__init__(routine.ain, routine.name)
        self.box = box
        self.routine = routine

    def description(self) -> DiscoveredSwitchDevice:
        return {
            "deviceKind": "switch",
            **self.identity,
            "channels": [{"index": 0, "name": self.name, "stateKey": "active", "isControllable": True}],
        }

    def state(self) -> SwitchDevice:
        return {
            "type": "Switch",
            **self.identity,
            "online": True,
            "channels": [{"index": 0, "isOn": bool(self.routine.active), "label": self.name}],
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        library = self.box.library
        for key, value in values.items():
            match channel_of(key), value:
                case ("switch.channels[].isOn", 0), bool():
                    switch = library.set_trigger_active if value else library.set_trigger_inactive
                    await self.box.ask(partial(switch, self.source_id))
                case _:
                    raise self.cannot_set(key)


def _has_routines(library: Fritzhome) -> bool:
    """FRITZ!OS before 7.39 answers the question for them with an error."""
    try:
        return library.has_triggers()
    except HTTPError, InvalidError:
        return False


def _battery(unit: FritzhomeDevice | None) -> tuple[bool | None, int | None]:
    return (None, None) if unit is None else (unit.battery_low, unit.battery_level)


def _readings(unit: FritzhomeDevice) -> dict[str, float | None]:
    readings = {member: getattr(unit, member) for member in METER}
    return {
        member: None if reading is None else round(reading / METER[member][2], 3)
        for member, reading in readings.items()
    }


def _is_without_mains(unit: FritzhomeDevice) -> bool:
    """The box goes on calling a plug present for a while after it was pulled out, with nothing but zeros."""
    readings = (unit.voltage, unit.power, unit.energy)
    return unit.has_powermeter and all(reading is not None and reading <= 0 for reading in readings)


def _refuse_locked(unit: FritzhomeDevice) -> None:
    if unit.lock:
        raise reeve.PluginError(
            f"{unit.name} is locked for apps in the FRITZ!Box. Unlock it there to control it.", "INVALID_OPERATION"
        )


def _token(value: bool | None, yes: str, no: str) -> str | None:
    if value is None:
        return None
    return yes if value else no


def _text(value: float | bool | None) -> str | None:
    if isinstance(value, bool):
        return str(value).lower()
    return None if value is None else str(value)
