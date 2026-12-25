import asyncio
import colorsys
import math
from collections.abc import Mapping, Sequence
from typing import Any

import reeve
import reeve.devices
from pywizlight.bulb import PIR_SOURCE, PilotBuilder, PilotParser, wizlight
from pywizlight.bulblibrary import BulbClass, BulbType, KelvinRange
from pywizlight.models import DiscoveredBulb
from pywizlight.rgbcw import CWMAX
from pywizlight.scenes import get_id_from_scene_name
from pywizlight.utils import hex_to_percent, percent_to_hex
from reeve.devices import Value, enum, number, toggle
from reeve.records import (
    ColorValue,
    DiscoveredCandidate,
    DiscoveredFanDevice,
    DiscoveredLightDevice,
    DiscoveredOutletDevice,
    DiscoveredSensorDevice,
    FanDevice,
    LightDevice,
    OutletDevice,
    SensorDevice,
)

KINDS = {
    BulbClass.RGB: "color light",
    BulbClass.TW: "white light",
    BulbClass.DW: "dimmable light",
    BulbClass.SOCKET: "plug",
    BulbClass.FANDIM: "fan",
    BulbClass.FANTW: "fan",
}

RHYTHM = "Rhythm"
SLOWEST, FASTEST = 10, 200

FAN_MODES = {1: "normal", 2: "breeze"}
FAN_DIRECTIONS = {0: "forward", 1: "reverse"}
FAN_SPEEDS = 6

OCCUPANCY_SOURCES = (PIR_SOURCE, "wfsens")

SETTLE_SECONDS = 0.35
"""How long a device goes on answering with its old state after a command."""


async def of(bulb: wizlight) -> list[reeve.devices.Device]:
    """The Reeve devices of one WiZ device."""
    kind = await bulb.get_bulbtype()
    if await bulb.getMac() is None:
        raise ValueError("The device does not tell its MAC address.")
    if kind.bulb_type == BulbClass.SOCKET:
        return [Outlet(bulb)]
    light = Light(bulb, kind, await bulb.getSupportedScenes())
    return [Fan(bulb, kind), light] if kind.features.fan else [light]


def name_of(bulb: wizlight) -> str:
    assert bulb.bulbtype is not None
    return f"WiZ {KINDS[bulb.bulbtype.bulb_type]} {_short(bulb.mac)}"


def candidate(bulb: DiscoveredBulb) -> DiscoveredCandidate:
    """A device that a scan found, with the names of Reeve for what is known about it."""
    mac = bulb.mac_address
    return {
        "type": "wiz",
        "identifier": mac,
        "metadata": {
            "name": f"WiZ {_short(mac)}",
            "manufacturer": "WiZ",
            "ip": bulb.ip_address,
            "mac": mac,
            "oui": mac[:6].upper(),
        },
    }


class Light(reeve.devices.Device):
    def __init__(self, bulb: wizlight, kind: BulbType, scenes: Sequence[str]) -> None:
        super().__init__(f"{bulb.mac}-light", f"{name_of(bulb)} light" if kind.features.fan else name_of(bulb))
        self.bulb = bulb
        self.kind = kind
        self.effects = [scene for scene in scenes if scene != RHYTHM]

    def description(self) -> DiscoveredLightDevice:
        description: DiscoveredLightDevice = {
            "deviceKind": "light",
            **self.identity,
            "state": toggle("state", "Power", controllable=True),
            "brightness": _percent("dimming", "Brightness"),
        }
        if kelvin := self._kelvin:
            description["colorTemperature"] = number(
                "temp", "Color temperature", controllable=True, minimum=kelvin.min, maximum=kelvin.max, unit="kelvin"
            )
        if self.kind.features.color:
            description["color"] = {
                "redKey": "r",
                "greenKey": "g",
                "blueKey": "b",
                "displayName": "Color",
                "isControllable": True,
            }
        if self.effects:
            description["effect"] = enum("sceneId", "Scene", self.effects, controllable=True)
            description["effectSpeed"] = _percent("speed", "Scene speed")
        return description

    def state(self) -> LightDevice:
        pilot = _pilot(self.bulb)
        brightness, speed = pilot.get_brightness(), pilot.get_speed()
        kelvin = pilot.get_colortemp() if self._kelvin else None
        return {
            "type": "Light",
            **self.identity,
            "online": True,
            "isOn": bool(pilot.get_state()),
            "brightness": None if brightness is None else round(hex_to_percent(brightness)),
            "colorTemperature": kelvin or None,
            "color": _color(pilot) if self.kind.features.color and not kelvin else None,
            "effect": pilot.get_scene(),
            "effectSpeed": None if speed is None else round((speed - SLOWEST) * 100 / (FASTEST - SLOWEST)),
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        pilot: dict[str, Any] = {}
        speed = None
        for key, value in values.items():
            match key, value:
                case "light.isOn", bool():
                    pass
                case "light.brightness", int() | float():
                    pilot["brightness"] = percent_to_hex(value)
                case "light.colorTemperature", int() | float() if self._kelvin:
                    pilot["colortemp"] = round(value)
                case "light.color", {"red": int(red), "green": int(green), "blue": int(blue)} if (
                    self.kind.features.color
                ):
                    hue, saturation, _ = colorsys.rgb_to_hsv(red, green, blue)
                    pilot["hucolor"] = (hue * 360, saturation * 100)
                case "light.effect", str() if value in self.effects:
                    pilot["scene"] = get_id_from_scene_name(value)
                case "light.effectSpeed", int() | float() if self.effects:
                    speed = round(SLOWEST + value * (FASTEST - SLOWEST) / 100)
                case _:
                    raise self.cannot_set(key)
        if values.get("light.isOn") is False or values.get("light.brightness") == 0:
            await self.bulb.turn_off()
        elif pilot or "light.isOn" in values:
            await self.bulb.turn_on(PilotBuilder(**pilot))
        if speed is not None:
            await self.bulb.set_speed(speed)
        await asyncio.sleep(SETTLE_SECONDS)

    @property
    def _kelvin(self) -> KelvinRange | None:
        return self.kind.kelvin_range if self.kind.features.color_tmp else None


class Fan(reeve.devices.Device):
    def __init__(self, bulb: wizlight, kind: BulbType) -> None:
        super().__init__(f"{bulb.mac}-fan", name_of(bulb))
        self.bulb = bulb
        self.speeds = kind.fan_speed_range or FAN_SPEEDS

    def description(self) -> DiscoveredFanDevice:
        return {
            "deviceKind": "fan",
            **self.identity,
            "state": toggle("fanState", "Power", controllable=True),
            "speedPercent": _percent("fanSpeed", "Speed"),
            "presetMode": enum("fanMode", "Mode", list(FAN_MODES.values()), controllable=True),
            "direction": enum("fanRevrs", "Direction", list(FAN_DIRECTIONS.values()), controllable=True),
        }

    def state(self) -> FanDevice:
        pilot = _pilot(self.bulb)
        speed, mode, reverse = pilot.get_fan_speed(), pilot.get_fan_mode(), pilot.get_fan_reverse()
        return {
            "type": "Fan",
            **self.identity,
            "online": True,
            "isOn": bool(pilot.get_fan_state()),
            "percent": None if speed is None else speed * 100 // self.speeds,
            "presetMode": None if mode is None else FAN_MODES.get(mode),
            "direction": None if reverse is None else FAN_DIRECTIONS.get(reverse),
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        wanted: dict[str, int] = {}
        for key, value in values.items():
            match key, value:
                case "fan.isOn", bool():
                    wanted["state"] = int(value)
                case "fan.percent", int() | float():
                    wanted |= {"state": 1, "mode": 1, "speed": math.ceil(value * self.speeds / 100)}
                case "fan.presetMode", "normal" | "breeze":
                    wanted |= {"state": 1, "mode": 1 if value == "normal" else 2}
                case "fan.direction", "forward" | "reverse":
                    wanted["reverse"] = int(value == "reverse")
                case _:
                    raise self.cannot_set(key)
        if values.get("fan.isOn") is False or values.get("fan.percent") == 0:
            await self.bulb.fan_turn_off()
        else:
            await self.bulb.fan_set_state(**wanted)
        await asyncio.sleep(SETTLE_SECONDS)


class Outlet(reeve.devices.Device):
    def __init__(self, bulb: wizlight) -> None:
        super().__init__(f"{bulb.mac}-outlet", name_of(bulb))
        self.bulb = bulb
        self.watts: float | None = None
        self.has_meter = False

    async def measure(self) -> None:
        self.watts = await self.bulb.get_power()
        self.has_meter |= self.watts is not None

    def description(self) -> DiscoveredOutletDevice:
        description: DiscoveredOutletDevice = {
            "deviceKind": "outlet",
            **self.identity,
            "channels": [{"index": 0, "name": self.name, "stateKey": "state", "isControllable": True}],
        }
        if self.has_meter:
            description["powerWatts"] = number("power", "Power", unit="watt")
        return description

    def state(self) -> OutletDevice:
        return {
            "type": "Outlet",
            **self.identity,
            "online": True,
            "channels": [{"index": 0, "isOn": bool(_pilot(self.bulb).get_state()), "label": self.name}],
            "power": {"power": self.watts} if self.has_meter else None,
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        for key, value in values.items():
            if key != "outlet.channels[0].isOn":
                raise self.cannot_set(key)
            await (self.bulb.turn_on(PilotBuilder()) if value else self.bulb.turn_off())
        await asyncio.sleep(SETTLE_SECONDS)


class Occupancy(reeve.devices.Device):
    """The motion sensors that switch a WiZ device. They are known only from what the device names as the reason."""

    def __init__(self, bulb: wizlight) -> None:
        super().__init__(f"{bulb.mac}-occupancy", f"{name_of(bulb)} occupancy")
        self.bulb = bulb
        self.detected = False

    def look(self) -> bool:
        """Whether a motion sensor made the last change."""
        pilot = _pilot(self.bulb)
        if pilot.get_source() not in OCCUPANCY_SOURCES:
            return False
        self.detected = bool(pilot.get_state())
        return True

    def description(self) -> DiscoveredSensorDevice:
        return {
            "deviceKind": "sensor",
            **self.identity,
            "occupancyDetected": toggle("occupancy", "Occupancy"),
        }

    def state(self) -> SensorDevice:
        return {"type": "Sensor", **self.identity, "online": True, "occupancyDetected": self.detected}


def _short(mac: str | None) -> str:
    return (mac or "")[-6:].upper()


def _percent(key: str, name: str) -> Any:
    return number(key, name, controllable=True, minimum=0, maximum=100, unit="percent")


def _pilot(bulb: wizlight) -> PilotParser:
    pilot = next((state for state in bulb.state if state), None)
    if pilot is None:
        raise reeve.PluginError(f"{name_of(bulb)} answers without its state.")
    return pilot


def _color(pilot: PilotParser) -> ColorValue | None:
    red, green, blue = pilot.get_rgb()
    if red is None or green is None or blue is None:
        return None
    white = min(CWMAX, max(pilot.get_warm_white() or 0, pilot.get_cold_white() or 0)) / CWMAX
    hue, saturation, strength = colorsys.rgb_to_hsv(red / 255, green / 255, blue / 255)
    saturation *= strength / 2 if white == 1 else 1 - white / 2
    red, green, blue = (round(part * 255) for part in colorsys.hsv_to_rgb(hue, saturation, 1))
    return {"red": red, "green": green, "blue": blue}
