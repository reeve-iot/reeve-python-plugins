import re
from collections.abc import Mapping
from typing import Any

NO_ID = "00000000-0000-0000-0000-000000000000"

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


class Unsupported(Exception):
    pass


def of(box):
    """The Reeve devices of one BleBox product."""
    features = box.features
    devices = []
    if switches := features.get("switches"):
        devices.append(Switch(box, switches))
    lights = features.get("lights", [])
    covers = features.get("covers", [])
    devices += [Light(box, light, len(lights)) for light in lights]
    devices += [Cover(box, cover, number, len(covers)) for number, cover in enumerate(covers, 1)]
    return devices + _sensors(box)


class Device:
    kind = ""

    def __init__(self, box, part, name):
        self.source_id = f"{box.unique_id}-{part}"
        self.name = name

    def abilities(self) -> dict[str, Any]:
        raise NotImplementedError

    def values(self) -> dict[str, Any]:
        raise NotImplementedError

    def described(self) -> Any:
        return {
            "deviceKind": self.kind.lower(),
            "sourceId": self.source_id,
            "friendlyName": self.name,
            **self.abilities(),
        }

    def state(self) -> Any:
        values = {key: value for key, value in self.values().items() if value is not None}
        return {
            "type": self.kind,
            "id": NO_ID,
            "sourceId": self.source_id,
            "friendlyName": self.name,
            "online": True,
            **values,
        }

    async def command(self, values: Mapping[str, Any]) -> None:
        raise Unsupported(f"{self.name} takes no commands")


class Switch(Device):
    kind = "Switch"

    def __init__(self, box, switches):
        super().__init__(box, "switch", box.name)
        self.switches = switches

    def abilities(self):
        return {
            "channels": [
                {"index": index, "name": self._label(index), "stateKey": f"relay{index}", "isControllable": True}
                for index in range(len(self.switches))
            ]
        }

    def values(self):
        return {
            "channels": [
                {"index": index, "isOn": bool(switch.is_on), "label": self._label(index)}
                for index, switch in enumerate(self.switches)
            ]
        }

    async def command(self, values: Mapping[str, Any]) -> None:
        for key, value in values.items():
            channel = re.fullmatch(r"switch\.channels\[(\d+)\]\.isOn", key)
            if channel is None or int(channel[1]) >= len(self.switches):
                raise Unsupported(f"{key} cannot be set on {self.name}")
            switch = self.switches[int(channel[1])]
            await (switch.async_turn_on() if value else switch.async_turn_off())

    def _label(self, index):
        return self.switches[index].name or (self.name if len(self.switches) == 1 else f"Channel {index + 1}")


class Light(Device):
    kind = "Light"

    def __init__(self, box, light, count):
        number = (light.index or 0) + 1
        super().__init__(box, f"light{number}", box.name if count == 1 else f"{box.name} {number}")
        self.light = light

    def abilities(self):
        abilities = {"state": _toggle("on", "Power", True)}
        if self.light.brightness is not None:
            abilities["brightness"] = _number(
                "brightness", "Brightness", True, minValue=0, maxValue=100, unit="percent"
            )
        return abilities

    def values(self):
        brightness = self.light.brightness
        return {
            "isOn": bool(self.light.is_on),
            "brightness": None if brightness is None else round(brightness * 100 / 255),
        }

    async def command(self, values: Mapping[str, Any]) -> None:
        if unknown := values.keys() - {"light.isOn", "light.brightness"}:
            raise Unsupported(f"{', '.join(sorted(unknown))} cannot be set on {self.name}")
        percent = values.get("light.brightness")
        if values.get("light.isOn") is False or percent == 0:
            await self.light.async_off()
        elif percent is None:
            await self.light.async_on(self.light.sensible_on_value)
        else:
            await self.light.async_on(self._at(round(percent * 255 / 100)))

    def _at(self, brightness):
        light = self.light
        if light.color_mode in COLOR_TEMPERATURE_MODES:
            return light.return_color_temp_with_brightness(light.color_temp, brightness)
        return light.apply_brightness(light.sensible_on_value, brightness)


class Cover(Device):
    kind = "Cover"

    def __init__(self, box, cover, number, count):
        super().__init__(box, f"cover{number}", box.name if count == 1 else f"{box.name} {number}")
        self.cover = cover

    def abilities(self):
        states = ["open", "close"] + (["stop"] if self.cover.has_stop else [])
        abilities = {
            "position": _number(
                "position", "Position", bool(self.cover.is_slider), minValue=0, maxValue=100, unit="percent"
            ),
            "stateControl": {
                "stateKey": "state",
                "displayName": "State",
                "isControllable": True,
                "allowedValues": states,
            },
        }
        if self.cover.has_tilt and self.cover.is_calibrated:
            abilities["tiltPercent"] = _number("tilt", "Tilt", True, minValue=0, maxValue=100, unit="percent")
        return abilities

    def values(self):
        cover = self.cover
        state = cover.state
        return {
            "position": self._position(),
            "state": None if state is None else COVER_STATES.get(state, "open"),
            "moving": state in (MOVING_DOWN, MOVING_UP),
            "tiltPercent": 100 - cover.tilt_current if cover.has_tilt and cover.tilt_current is not None else None,
            "deviceClass": COVER_CLASSES.get(getattr(cover.cover_type, "name", "")),
        }

    async def command(self, values: Mapping[str, Any]) -> None:
        for key, value in values.items():
            if key == "cover.position" and self.cover.is_slider:
                await self.cover.async_set_position(100 - round(value))
            elif key == "cover.tiltPercent" and self.cover.has_tilt and self.cover.is_calibrated:
                await self.cover.async_set_tilt_position(100 - round(value))
            elif key == "cover.state" and value == "open":
                await self.cover.async_open()
            elif key == "cover.state" and value == "close":
                await self.cover.async_close()
            elif key == "cover.state" and value == "stop" and self.cover.has_stop:
                await self.cover.async_stop()
            else:
                raise Unsupported(f"{key} cannot be set to {value} on {self.name}")

    def _position(self):
        position = self.cover.current
        if position is None or position == -1:
            return None
        return 100 - position if self.cover.is_position_inverted else position


class Sensor(Device):
    kind = "Sensor"

    def __init__(self, box, number):
        super().__init__(box, f"sensor{number}", f"{box.name} sensor" if number == 1 else f"{box.name} sensor {number}")
        self.readings = {}

    def abilities(self):
        return {
            member: _toggle(member, label, False) if scale is None else _number(member, label, False)
            for member, (_, label, scale) in self.readings.items()
        }

    def values(self):
        return {member: self._read(feature, scale) for member, (feature, _, scale) in self.readings.items()}

    @staticmethod
    def _read(feature, scale):
        if scale is None:
            return feature.state
        if feature.is_error or feature.native_value is None:
            return None
        return round(feature.native_value * scale, 6)


def _sensors(box):
    found = [
        (*SENSORS[feature.device_class], feature)
        for feature in box.features.get("sensors", [])
        if feature.device_class in SENSORS
    ]
    found += [
        (*BINARY_SENSORS[feature.device_class], None, feature)
        for feature in box.features.get("binary_sensors", [])
        if feature.device_class in BINARY_SENSORS
    ]
    sensors = []
    for member, label, scale, feature in found:
        sensor = next((sensor for sensor in sensors if member not in sensor.readings), None)
        if sensor is None:
            sensor = Sensor(box, len(sensors) + 1)
            sensors.append(sensor)
        sensor.readings[member] = (feature, label, scale)
    return sensors


def _toggle(key, name, controllable):
    return {"stateKey": key, "displayName": name, "isControllable": controllable}


def _number(key, name, controllable, **limits):
    return {"stateKey": key, "displayName": name, "isControllable": controllable, **limits}
