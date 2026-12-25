from collections.abc import Mapping, Sequence
from typing import Any, cast

import reeve.devices
from blebox_uniapi.box import Box
from blebox_uniapi.cover import Cover as BoxCover
from blebox_uniapi.light import Light as BoxLight
from blebox_uniapi.switch import Switch as BoxSwitch
from reeve.devices import Value, channel_of, enum, number, toggle
from reeve.records import (
    CoverDevice,
    DiscoveredCoverDevice,
    DiscoveredLightDevice,
    DiscoveredSensorDevice,
    DiscoveredSwitchDevice,
    LightDevice,
    SensorDevice,
    SwitchDevice,
)

SENSORS = {
    "temperature": ("temperature", "Temperature", 1),
    "humidity": ("humidity", "Humidity", 1),
    "illuminance": ("illuminance", "Illuminance", 1),
    "pm1": ("pm1", "PM1", 1),
    "pm2_5": ("pm25", "PM2.5", 1),
    "pm10": ("pm10", "PM10", 1),
    "co2": ("co2", "CO2", 1),
    "activePower": ("power", "Power", 1),
    "forwardActiveEnergy": ("energy", "Energy", 1000),
    "powerConsumption": ("energy", "Energy", 1000),
    "voltage": ("voltage", "Voltage", 1),
    "current": ("current", "Current", 0.001),
}

BINARY_SENSORS = {
    "moisture": ("leakDetected", "Leak"),
    "open": ("contactOpen", "Open"),
}

MOVING_DOWN, MOVING_UP, LOWER_LIMIT_REACHED = 0, 1, 3
COVER_STATES = {
    MOVING_DOWN: "closing",
    MOVING_UP: "opening",
    LOWER_LIMIT_REACHED: "close",
}

COLOR_TEMPERATURE_MODES = (5, 6)

COVER_CLASSES = {
    "BLIND": "blind",
    "SHUTTER": "blind",
    "CURTAIN": "curtain",
    "GARAGE": "garage",
    "SHADE": "shade",
    "AWNING": "shade",
}

type Reading = tuple[Any, str, float | None]
"""A measurement of the library, its name, and the factor to the unit of Reeve or `None` for a yes or no."""


def of(box: Box) -> list[reeve.devices.Device]:
    """The Reeve devices of one BleBox product."""
    features = cast("Mapping[str, Sequence[Any]]", box.features)
    devices: list[reeve.devices.Device] = []
    if switches := features.get("switches"):
        devices.append(Switch(box, switches))
    lights = features.get("lights", [])
    covers = features.get("covers", [])
    devices += [Light(box, light, len(lights)) for light in lights]
    devices += [Cover(box, cover, position, len(covers)) for position, cover in enumerate(covers, 1)]
    devices += _sensors(box, features)
    return devices


class Switch(reeve.devices.Device):
    def __init__(self, box: Box, switches: Sequence[BoxSwitch]) -> None:
        super().__init__(f"{box.unique_id}-switch", box.name)
        self.switches = switches

    def description(self) -> DiscoveredSwitchDevice:
        return {
            "deviceKind": "switch",
            **self.identity,
            "channels": [
                {"index": index, "name": self._label(index), "stateKey": f"relay{index}", "isControllable": True}
                for index in range(len(self.switches))
            ],
        }

    def state(self) -> SwitchDevice:
        return {
            "type": "Switch",
            **self.identity,
            "online": True,
            "channels": [
                {"index": index, "isOn": bool(switch.is_on), "label": self._label(index)}
                for index, switch in enumerate(self.switches)
            ],
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        for key, value in values.items():
            match channel_of(key):
                case "switch.channels[].isOn", int(index) if index < len(self.switches):
                    switch = self.switches[index]
                    await (switch.async_turn_on() if value else switch.async_turn_off())
                case _:
                    raise self.cannot_set(key)

    def _label(self, index: int) -> str:
        return self.switches[index].name or (self.name if len(self.switches) == 1 else f"Channel {index + 1}")


class Light(reeve.devices.Device):
    def __init__(self, box: Box, light: BoxLight, count: int) -> None:
        position = (light.index or 0) + 1
        super().__init__(f"{box.unique_id}-light{position}", box.name if count == 1 else f"{box.name} {position}")
        self.light = light

    def description(self) -> DiscoveredLightDevice:
        description: DiscoveredLightDevice = {
            "deviceKind": "light",
            **self.identity,
            "state": toggle("on", "Power", controllable=True),
        }
        if self.light.brightness is not None:
            description["brightness"] = number(
                "brightness", "Brightness", controllable=True, minimum=0, maximum=100, unit="percent"
            )
        return description

    def state(self) -> LightDevice:
        brightness = self.light.brightness
        return {
            "type": "Light",
            **self.identity,
            "online": True,
            "isOn": bool(self.light.is_on),
            "brightness": None if brightness is None else round(brightness * 100 / 255),
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        wanted: dict[str, Any] = dict(values)
        is_on, percent = wanted.pop("light.isOn", None), wanted.pop("light.brightness", None)
        if wanted:
            raise self.cannot_set(", ".join(sorted(wanted)))
        if is_on is False or percent == 0:
            await self.light.async_off()
        elif percent is None:
            await self.light.async_on(self.light.sensible_on_value)
        else:
            await self.light.async_on(self._at(max(1, round(percent * 255 / 100))))

    def _at(self, brightness: int) -> Any:
        light = self.light
        if light.color_mode in COLOR_TEMPERATURE_MODES:
            return light.return_color_temp_with_brightness(light.color_temp, brightness)
        return light.apply_brightness(light.sensible_on_value, brightness)


class Cover(reeve.devices.Device):
    def __init__(self, box: Box, cover: BoxCover, position: int, count: int) -> None:
        super().__init__(f"{box.unique_id}-cover{position}", box.name if count == 1 else f"{box.name} {position}")
        self.cover = cover

    def description(self) -> DiscoveredCoverDevice:
        cover = self.cover
        description: DiscoveredCoverDevice = {
            "deviceKind": "cover",
            **self.identity,
            "position": number(
                "position", "Position", controllable=bool(cover.is_slider), minimum=0, maximum=100, unit="percent"
            ),
            "stateControl": enum(
                "state", "State", ["open", "close"] + (["stop"] if cover.has_stop else []), controllable=True
            ),
        }
        if self._can_tilt:
            description["tiltPercent"] = number(
                "tilt", "Tilt", controllable=True, minimum=0, maximum=100, unit="percent"
            )
        return description

    def state(self) -> CoverDevice:
        cover = self.cover
        state = cover.state
        return {
            "type": "Cover",
            **self.identity,
            "online": True,
            "position": self._position(),
            "state": None if state is None else COVER_STATES.get(state, "open"),
            "moving": state in (MOVING_DOWN, MOVING_UP),
            "tiltPercent": 100 - cover.tilt_current if self._can_tilt and cover.tilt_current is not None else None,
            "deviceClass": COVER_CLASSES.get(cover.cover_type.name) if cover.cover_type else None,
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        cover = self.cover
        for key, value in values.items():
            match key, value:
                case "cover.position", int() | float() if cover.is_slider:
                    await cover.async_set_position(100 - round(value) if cover.is_position_inverted else round(value))
                case "cover.tiltPercent", int() | float() if self._can_tilt:
                    await cover.async_set_tilt_position(100 - round(value))
                case "cover.state", "open":
                    await cover.async_open()
                case "cover.state", "close":
                    await cover.async_close()
                case "cover.state", "stop" if cover.has_stop:
                    await cover.async_stop()
                case _:
                    raise self.cannot_set(key)

    @property
    def _can_tilt(self) -> bool:
        return bool(self.cover.has_tilt and self.cover.is_calibrated)

    def _position(self) -> int | None:
        position = self.cover.current
        if position is None or position == -1:
            return None
        return 100 - position if self.cover.is_position_inverted else position


class Sensor(reeve.devices.Device):
    def __init__(self, box: Box, position: int) -> None:
        name = f"{box.name} sensor" if position == 1 else f"{box.name} sensor {position}"
        super().__init__(f"{box.unique_id}-sensor{position}", name)
        self.readings: dict[str, Reading] = {}

    def description(self) -> DiscoveredSensorDevice:
        members = {
            member: toggle(member, label) if scale is None else number(member, label)
            for member, (_, label, scale) in self.readings.items()
        }
        return cast("DiscoveredSensorDevice", {"deviceKind": "sensor", **self.identity, **members})

    def state(self) -> SensorDevice:
        members = {member: _value(feature, scale) for member, (feature, _, scale) in self.readings.items()}
        return cast("SensorDevice", {"type": "Sensor", **self.identity, "online": True, **members})


def _value(feature: Any, scale: float | None) -> float | bool | None:
    if scale is None:
        return feature.state
    if feature.is_error or feature.native_value is None:
        return None
    return round(feature.native_value * scale, 6)


def _sensors(box: Box, features: Mapping[str, Sequence[Any]]) -> list[Sensor]:
    found: list[tuple[str, Reading]] = []
    for feature in features.get("sensors", []):
        if feature.device_class in SENSORS:
            member, label, scale = SENSORS[feature.device_class]
            found.append((member, (feature, label, scale)))
    for feature in features.get("binary_sensors", []):
        if feature.device_class in BINARY_SENSORS:
            member, label = BINARY_SENSORS[feature.device_class]
            found.append((member, (feature, label, None)))
    sensors: list[Sensor] = []
    for member, reading in found:
        sensor = next((sensor for sensor in sensors if member not in sensor.readings), None)
        if sensor is None:
            sensor = Sensor(box, len(sensors) + 1)
            sensors.append(sensor)
        sensor.readings[member] = reading
    return sensors
