from collections.abc import Mapping
from typing import Any, Literal, cast

import reeve.devices
from reeve.devices import Value, enum, number, toggle
from reeve.records import ColorValue, DiscoveredLightDevice, DiscoveredSensorDevice, LightDevice, SensorDevice
from wled import WLED, Device, LightCapability, Segment, SensorReading

WARMEST_KELVIN, COLDEST_KELVIN = 2000, 6535
LONGEST_TRANSITION_SECONDS = 65.5

RGB = LightCapability.RGB_COLOR
WHITE = LightCapability.WHITE_CHANNEL
TEMPERATURE = LightCapability.COLOR_TEMPERATURE

type Member = Literal["temperature", "humidity"]

SENSORS: dict[str, dict[Member, str]] = {
    "temperature": {"temperature": "temperature"},
    "climate": {"temperature": "temp", "humidity": "humidity"},
}
"""The sensors that can be connected to a controller: for each member the name that WLED has for the reading."""

CELSIUS = {"°C", "C"}
FAHRENHEIT = {"°F", "F"}
RELATIVE_HUMIDITY = {"RH", "%RH", "%"}


def of(wled: WLED, device: Device) -> list[reeve.devices.Device]:
    """The Reeve devices of one controller."""
    segments = sorted(device.state.segments)
    lights = [Light(wled, device, segments[0])] if len(segments) == 1 else [Light(wled, device, None)]
    if len(segments) > 1:
        lights += [SegmentLight(wled, device, segment) for segment in segments]
    sensors = [Sensor(device, kind) for kind in SENSORS]
    return [*lights, *(sensor for sensor in sensors if sensor.readings)]


class Light(reeve.devices.Device):
    """The whole of what is connected to a controller. With one segment it has the colours and effects of that one."""

    def __init__(self, wled: WLED, device: Device, segment: int | None) -> None:
        super().__init__(device.info.mac_address, device.info.name)
        self.wled = wled
        self.device = device
        self.segment_id = segment

    @property
    def segment(self) -> Segment | None:
        return None if self.segment_id is None else self.device.state.segments[self.segment_id]

    @property
    def capabilities(self) -> LightCapability:
        """What the LEDs can do: brightness alone for several segments, or for one of which WLED does not say it."""
        segment = self.segment
        if segment is None or segment.light_capabilities is None:
            return WHITE
        return segment.light_capabilities

    @property
    def effects(self) -> list[str]:
        return list(dict.fromkeys(effect.name for effect in self.device.effects.values()))

    @property
    def is_on(self) -> bool:
        return self.device.state.on and (self.segment is None or bool(self.segment.on))

    @property
    def brightness(self) -> float:
        """The brightness from 0 to 255."""
        master = self.device.state.brightness
        return master if self.segment is None else master * int(self.segment.brightness) / 255

    @property
    def audio(self) -> bool | None:
        audio = self.device.state.audio_reactive
        return None if audio is None else audio.on

    def description(self) -> DiscoveredLightDevice:
        capabilities = self.capabilities
        description: DiscoveredLightDevice = {
            "deviceKind": "light",
            **self.identity,
            "state": toggle("on", "Power", controllable=True),
            "transition": number(
                "transition",
                "Transition",
                controllable=True,
                minimum=0,
                maximum=LONGEST_TRANSITION_SECONDS,
                step=0.1,
                unit="second",
            ),
        }
        if capabilities & (RGB | WHITE | TEMPERATURE):
            description["brightness"] = number(
                "bri", "Brightness", controllable=True, minimum=0, maximum=100, unit="percent"
            )
        if RGB in capabilities:
            description["color"] = {
                "redKey": "red",
                "greenKey": "green",
                "blueKey": "blue",
                "displayName": "Color",
                "isControllable": True,
            }
        if TEMPERATURE in capabilities:
            description["colorTemperature"] = number(
                "cct",
                "Color temperature",
                controllable=True,
                minimum=WARMEST_KELVIN,
                maximum=COLDEST_KELVIN,
                unit="kelvin",
            )
        if modes := self._color_modes():
            description["colorMode"] = enum("colorMode", "Color mode", modes)
        if self.segment is not None and self.effects:
            description["effect"] = enum("fx", "Effect", self.effects, controllable=True)
            description["effectSpeed"] = number(
                "sx", "Effect speed", controllable=True, minimum=0, maximum=100, step=1, unit="percent"
            )
        if self.audio is not None:
            description["musicMode"] = toggle("AudioReactive", "Reacts to sound", controllable=True)
        return description

    def state(self) -> LightDevice:
        capabilities = self.capabilities
        state: LightDevice = {
            "type": "Light",
            **self.identity,
            "online": True,
            "isOn": self.is_on,
            "transition": self.device.state.transition / 10,
            "musicMode": self.audio,
        }
        if capabilities & (RGB | WHITE | TEMPERATURE):
            state["brightness"] = round(self.brightness * 100 / 255)
        if (segment := self.segment) is None:
            return state
        if RGB in capabilities and segment.color is not None:
            red, green, blue, *white = segment.color.primary
            state["color"] = {"red": red, "green": green, "blue": blue}
            if WHITE in capabilities and white:
                state["color"]["white"] = white[0]
        if TEMPERATURE in capabilities:
            state["colorTemperature"] = _kelvin(segment.cct)
        if self._color_modes():
            state["colorMode"] = self._color_mode(segment)
        if effect := self.device.effects.get(int(segment.effect_id)):
            state["effect"] = effect.name
            state["effectSpeed"] = round(int(segment.speed) * 100 / 255)
        return state

    async def command(self, values: Mapping[str, Value]) -> None:
        capabilities = self.capabilities
        segment: dict[str, Any] = {}
        is_on = level = transition = audio = None
        for key, value in values.items():
            match key, value:
                case "light.isOn", bool():
                    is_on = value
                case "light.brightness", int() | float() if capabilities & (RGB | WHITE | TEMPERATURE):
                    level = round(value * 255 / 100)
                case "light.color", {"red": _, "green": _, "blue": _} if RGB in capabilities:
                    segment["color_primary"] = self._primary(value)
                case "light.colorTemperature", int() | float() if TEMPERATURE in capabilities:
                    segment["cct"] = _cct(value)
                    segment.setdefault("color_primary", self._full_white)
                case "light.effect", str() if self.segment is not None and value in self.effects:
                    segment["effect"] = value
                case "light.effectSpeed", int() | float() if self.segment is not None:
                    segment["speed"] = round(value * 255 / 100)
                case "light.transition", int() | float():
                    transition = round(value * 10)
                case "light.musicMode", bool() if self.audio is not None:
                    audio = value
                case _:
                    raise self.cannot_set(key)
        if audio is not None:
            await self.wled.audio_reactive(on=audio)
        if is_on is False or level == 0:
            await self.turn_off(transition)
        elif is_on or level is not None or segment.keys() - {"speed"}:
            await self.turn_on(level, segment, transition)
        elif segment:
            await self._set(**segment, transition=transition)
        elif transition is not None:
            await self.wled.transition(transition)

    async def turn_off(self, transition: int | None) -> None:
        await self.wled.master(on=False, transition=transition)

    async def turn_on(self, level: int | None, segment: dict[str, Any], transition: int | None) -> None:
        await self._set(on=True, brightness=None if level is None else 255, **segment, transition=transition)
        await self.wled.master(on=True, brightness=level, transition=transition)

    async def _set(self, **changes: Any) -> None:
        if self.segment_id is not None:
            await self.wled.segment(self.segment_id, **changes)

    @property
    def _full_white(self) -> tuple[int, ...]:
        """The colour with which a colour temperature shows."""
        return (0, 0, 0, 255) if WHITE in self.capabilities else (255, 255, 255)

    def _primary(self, color: ColorValue) -> tuple[int, ...]:
        rgb = (color["red"], color["green"], color["blue"])
        return (*rgb, color.get("white") or 0) if WHITE in self.capabilities else rgb

    def _color_modes(self) -> list[str]:
        """The two modes of a light that shows a colour or a colour temperature."""
        capabilities = self.capabilities
        if RGB | TEMPERATURE not in capabilities:
            return []
        return ["rgbw" if WHITE in capabilities else "rgb", "color_temp"]

    def _color_mode(self, segment: Segment) -> str:
        white = self._full_white
        is_white = segment.color is not None and segment.color.primary[: len(white)] == white
        return self._color_modes()[is_white]


class SegmentLight(Light):
    """One of several segments. Its power and brightness are its own, below those of the whole."""

    def __init__(self, wled: WLED, device: Device, segment: int) -> None:
        super().__init__(wled, device, segment)
        self.source_id = f"{device.info.mac_address}-segment{segment}"
        self.name = f"{device.info.name} {device.state.segments[segment].name or f'segment {segment}'}"

    @property
    def is_on(self) -> bool:
        return self.segment is not None and bool(self.segment.on)

    @property
    def brightness(self) -> float:
        return 0 if self.segment is None else int(self.segment.brightness)

    @property
    def audio(self) -> None:
        return None

    async def turn_off(self, transition: int | None) -> None:
        await self._set(on=False, transition=transition)

    async def turn_on(self, level: int | None, segment: dict[str, Any], transition: int | None) -> None:
        await self._set(on=True, brightness=level, **segment, transition=transition)


class Sensor(reeve.devices.Device):
    """What a sensor that is connected to the controller measures. Without a usable reading it is not there."""

    def __init__(self, device: Device, kind: str) -> None:
        super().__init__(f"{device.info.mac_address}-{kind}", f"{device.info.name} {kind}")
        self.readings: dict[Member, float] = {}
        reported = device.info.sensor or {}
        for member, key in SENSORS[kind].items():
            if key in reported and (value := _measured(member, reported[key])) is not None:
                self.readings[member] = value

    def description(self) -> DiscoveredSensorDevice:
        members = {member: number(member, member.capitalize()) for member in self.readings}
        return cast("DiscoveredSensorDevice", {"deviceKind": "sensor", **self.identity, **members})

    def state(self) -> SensorDevice:
        return cast("SensorDevice", {"type": "Sensor", **self.identity, "online": True, **self.readings})


def _measured(member: Member, reading: SensorReading) -> float | None:
    """The reading in the unit of Reeve. WLED modules name units as they like, and show an error as text."""
    value, unit = reading.value, (reading.unit or "").replace(" ", "")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if member == "humidity":
        return value if unit in RELATIVE_HUMIDITY else None
    if unit in FAHRENHEIT:
        return round((value - 32) / 1.8, 2)
    return value if unit in CELSIUS else None


def _kelvin(cct: int) -> int:
    return round(WARMEST_KELVIN + cct * (COLDEST_KELVIN - WARMEST_KELVIN) / 255)


def _cct(kelvin: float) -> int:
    share = (kelvin - WARMEST_KELVIN) / (COLDEST_KELVIN - WARMEST_KELVIN)
    return round(min(max(share, 0), 1) * 255)
