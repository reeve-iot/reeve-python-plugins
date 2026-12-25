import json
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from statistics import mean
from typing import Any, cast

import reeve
import reeve.devices
from aiohue.util import dataclass_to_dict
from aiohue.v2.models.bell_button import BellButton
from aiohue.v2.models.button import Button, ButtonEvent
from aiohue.v2.models.device import Device, DeviceArchetypes
from aiohue.v2.models.device_power import BatteryState, DevicePower
from aiohue.v2.models.feature import EffectStatus, TimedEffectStatus
from aiohue.v2.models.grouped_light import GroupedLight
from aiohue.v2.models.light import Light
from aiohue.v2.models.relative_rotary import RelativeRotary
from aiohue.v2.models.resource import ResourceTypes
from aiohue.v2.models.room import Room
from aiohue.v2.models.scene import Scene, SceneActiveStatus
from aiohue.v2.models.smart_scene import SmartScene, SmartSceneState
from aiohue.v2.models.zigbee_connectivity import ConnectivityServiceStatus
from aiohue.v2.models.zone import Zone
from reeve.devices import Value, channel_of, enum, number, toggle
from reeve.records import (
    ColorValue,
    DiscoveredLightDevice,
    DiscoveredOutletDevice,
    DiscoveredSceneControllerDevice,
    DiscoveredSensorDevice,
    LightDevice,
    OutletDevice,
    SceneControllerDevice,
    SensorDevice,
)

from connection import HueBridge

type Services = Mapping[ResourceTypes, Sequence[Any]]
"""What a Hue device consists of, by type."""

SINGLE_CLICK, DOUBLE_CLICK = "button.singleClick", "button.doubleClick"
HOLD, RELEASE, RAW = "button.hold", "button.release", "raw"

LONGEST_TRANSITION_SECONDS = 300
TIMED_EFFECT_SECONDS = 600
"""How long a sunrise or sunset takes when the command has no transition."""

SENSORS = {
    "motionDetected": toggle("motion", "Motion"),
    "temperature": number("temperature", "Temperature"),
    "illuminance": number("light_level", "Illuminance"),
    "contactOpen": toggle("contact", "Open"),
    "tamperDetected": toggle("tamper", "Tampered with"),
}


def of(bridge: HueBridge) -> list[reeve.devices.Device]:
    """The Reeve devices of everything on a bridge."""
    found: list[reeve.devices.Device] = []
    for device in cast("list[Device]", bridge.devices.items):
        found += _of_device(bridge, device, _services(bridge, device))
    for controller in (bridge.groups.room, bridge.groups.zone):
        for group in cast("list[Room | Zone]", controller.items):
            lights = controller.get_lights(group.id)
            grouped = cast("GroupedLight | None", bridge.groups.grouped_light.get(group.grouped_light or ""))
            if lights and grouped is not None:
                found.append(Group(bridge, group, grouped, lights))
    return found


def _services(bridge: HueBridge, device: Device) -> Services:
    sensors = bridge.sensors
    controllers: dict[ResourceTypes, Any] = {
        ResourceTypes.LIGHT: bridge.lights,
        ResourceTypes.MOTION: sensors.motion,
        ResourceTypes.CAMERA_MOTION: sensors.camera_motion,
        ResourceTypes.TEMPERATURE: sensors.temperature,
        ResourceTypes.LIGHT_LEVEL: sensors.light_level,
        ResourceTypes.CONTACT: sensors.contact,
        ResourceTypes.TAMPER: sensors.tamper,
        ResourceTypes.DEVICE_POWER: sensors.device_power,
        ResourceTypes.BUTTON: sensors.button,
        ResourceTypes.BELL_BUTTON: sensors.bell_button,
        ResourceTypes.RELATIVE_ROTARY: sensors.relative_rotary,
        ResourceTypes.ZIGBEE_CONNECTIVITY: sensors.zigbee_connectivity,
    }
    services: defaultdict[ResourceTypes, list[Any]] = defaultdict(list)
    for service in device.services:
        if service.rtype in controllers and (resource := controllers[service.rtype].get(service.rid)) is not None:
            services[service.rtype].append(resource)
    return services


def _of_device(bridge: HueBridge, device: Device, services: Services) -> Iterator[reeve.devices.Device]:
    name = device.metadata.name
    is_online = all(
        connection.status is ConnectivityServiceStatus.CONNECTED
        for connection in services[ResourceTypes.ZIGBEE_CONNECTIVITY]
    )
    lights: Sequence[Light] = services[ResourceTypes.LIGHT]
    for position, light in enumerate(lights, 1):
        if device.product_data.product_archetype is DeviceArchetypes.PLUG:
            yield Plug(bridge, name, light, is_online)
        else:
            yield Lamp(bridge, name if len(lights) == 1 else f"{name} {position}", light, is_online)
    battery = next(iter(services[ResourceTypes.DEVICE_POWER]), None)
    controls = [
        *sorted(services[ResourceTypes.BUTTON], key=lambda button: button.metadata.control_id),
        *services[ResourceTypes.BELL_BUTTON],
        *services[ResourceTypes.RELATIVE_ROTARY],
    ]
    if controls:
        yield Buttons(device, controls, battery, is_online)
    if readings := _readings(services):
        yield Sensor(device, readings, battery, is_online)


class Lights(reeve.devices.Device):
    """One lamp, or the lamps of a room or zone. A group can do what any of its lamps can."""

    effect_name = "Effect"

    def __init__(self, source_id: str, name: str, bridge: HueBridge, lights: Sequence[Light]) -> None:
        super().__init__(source_id, name)
        self.bridge = bridge
        self.lights = lights
        self.is_online = True
        self.is_on = False
        self.brightness: float | None = None
        self.effects: Sequence[str] = ()
        self.effect: str | None = None
        self.has_brightness = any(light.supports_dimming for light in lights)
        self.has_color = any(light.supports_color for light in lights)
        ranges = [light.color_temperature.mirek_schema for light in lights if light.color_temperature is not None]
        self.mireks = (
            (min(schema.mirek_minimum for schema in ranges), max(schema.mirek_maximum for schema in ranges))
            if ranges
            else None
        )

    async def change(self, effect: str | None, transition: int | None, changes: dict[str, Any]) -> None:
        """Sends what `set_state` of the library takes, and an effect. The transition is in milliseconds."""
        raise NotImplementedError

    def description(self) -> DiscoveredLightDevice:
        description: DiscoveredLightDevice = {
            "deviceKind": "light",
            **self.identity,
            "state": toggle("on", "Power", controllable=True),
        }
        if self.has_brightness:
            description["brightness"] = number(
                "dimming", "Brightness", controllable=True, minimum=0, maximum=100, unit="percent"
            )
            description["transition"] = number(
                "dynamics",
                "Transition",
                controllable=True,
                minimum=0,
                maximum=LONGEST_TRANSITION_SECONDS,
                step=0.1,
                unit="second",
            )
        if self.has_color:
            description["color"] = {
                "redKey": "red",
                "greenKey": "green",
                "blueKey": "blue",
                "displayName": "Color",
                "isControllable": True,
            }
        if self.mireks is not None:
            coldest, warmest = self.mireks
            description["colorTemperature"] = number(
                "color_temperature",
                "Color temperature",
                controllable=True,
                minimum=_reciprocal(warmest),
                maximum=_reciprocal(coldest),
                unit="kelvin",
            )
        if self.has_color and self.mireks is not None:
            description["colorMode"] = enum("color_mode", "Color mode", ["rgb", "color_temp"])
        if self.effects:
            description["effect"] = enum("effect", self.effect_name, self.effects, controllable=True)
        return description

    def state(self) -> LightDevice:
        state: LightDevice = {"type": "Light", **self.identity, "online": self.is_online, "isOn": self.is_on}
        if self.brightness is not None:
            state["brightness"] = max(round(self.brightness), int(self.is_on))
        lit = [light for light in self.lights if light.is_on] or self.lights
        mireks = [mirek for light in lit if (mirek := _mirek(light)) is not None]
        points = [light.color.xy for light in lit if light.color is not None and _mirek(light) is None]
        if len(mireks) > len(points):
            state["colorMode"] = "color_temp"
            state["colorTemperature"] = _reciprocal(mean(mireks))
        elif points:
            state["colorMode"] = "rgb"
            state["color"] = _color(mean(point.x for point in points), mean(point.y for point in points))
        if self.effects:
            state["effect"] = self.effect
        return state

    async def command(self, values: Mapping[str, Value]) -> None:
        changes: dict[str, Any] = {}
        is_off = False
        effect = transition = None
        for key, value in values.items():
            match key, value:
                case "light.isOn", bool():
                    is_off = is_off or not value
                    changes["on"] = True
                case "light.brightness", int() | float() if self.has_brightness:
                    is_off = is_off or round(value) == 0
                    changes["brightness"] = float(value)
                case "light.color", {"red": _, "green": _, "blue": _} if self.has_color:
                    changes["color_xy"] = _xy(value)
                case "light.colorTemperature", int() | float() if self.mireks is not None:
                    coldest, warmest = self.mireks
                    changes["color_temp"] = min(max(_reciprocal(value), coldest), warmest)
                case "light.effect", str() if value in self.effects:
                    effect = value
                case "light.transition", int() | float() if self.has_brightness:
                    transition = round(value * 1000)
                case _:
                    raise self.cannot_set(key)
        if is_off:
            await self.change(None, transition, {"on": False})
        elif changes or effect is not None:
            await self.change(effect, transition, changes | {"on": True})
        else:
            raise reeve.PluginError(
                f"A transition of {self.name} goes together with what is to change.", "INVALID_OPERATION"
            )


class Lamp(Lights):
    def __init__(self, bridge: HueBridge, name: str, light: Light, is_online: bool) -> None:
        super().__init__(light.id, name, bridge, [light])
        self.is_online = is_online
        self.is_on = light.is_on
        self.brightness = None if light.dimming is None else light.dimming.brightness
        features = [feature for feature in (light.effects, light.timed_effects) if feature is not None]
        names = dict.fromkeys(status.value for feature in features for status in feature.status_values)
        self.effects = [name for name in names if name != "unknown"] if len(names) > 1 else []
        active = [feature.status.value for feature in features if feature.status.value != "no_effect"]
        self.effect = active[0] if active else "no_effect"

    async def change(self, effect: str | None, transition: int | None, changes: dict[str, Any]) -> None:
        if effect is not None and effect != self.effect:
            changes["effect"] = EffectStatus(effect)
            if changes["effect"] is EffectStatus.UNKNOWN:
                changes["effect"] = TimedEffectStatus(effect)
                transition = transition or TIMED_EFFECT_SECONDS * 1000
        lights = self.bridge.lights
        await self.bridge.command(lights.set_state(self.source_id, transition_time=transition, **changes))


class Group(Lights):
    """A room or a zone. Its scenes are its effects. An active smart scene goes before the scenes it activates."""

    effect_name = "Scene"

    def __init__(self, bridge: HueBridge, group: Room | Zone, grouped: GroupedLight, lights: Sequence[Light]) -> None:
        super().__init__(group.id, group.metadata.name, bridge, lights)
        self.grouped = grouped
        self.is_on = grouped.on is not None and grouped.on.on
        self.brightness = None if grouped.dimming is None else grouped.dimming.brightness
        scenes = cast("list[Scene | SmartScene]", [*bridge.scenes.smart_scene.items, *bridge.scenes.scene.items])
        self.scenes = {scene.metadata.name: scene for scene in reversed(scenes) if scene.group.rid == group.id}
        self.effects = sorted(self.scenes, key=str.casefold)
        self.effect = next(
            (scene.metadata.name for scene in scenes if scene.group.rid == group.id and _is_active(scene)), None
        )

    async def change(self, effect: str | None, transition: int | None, changes: dict[str, Any]) -> None:
        bridge = self.bridge
        if effect is None:
            lights = bridge.groups.grouped_light
            await bridge.command(lights.set_state(self.grouped.id, transition_time=transition, **changes))
        elif isinstance(scene := self.scenes[effect], SmartScene):
            await bridge.command(bridge.scenes.smart_scene.recall(scene.id))
        else:
            brightness = changes.get("brightness")
            await bridge.command(bridge.scenes.scene.recall(scene.id, duration=transition, brightness=brightness))


class Plug(reeve.devices.Device):
    def __init__(self, bridge: HueBridge, name: str, light: Light, is_online: bool) -> None:
        super().__init__(light.id, name)
        self.bridge = bridge
        self.is_on = light.is_on
        self.is_online = is_online

    def description(self) -> DiscoveredOutletDevice:
        return {
            "deviceKind": "outlet",
            **self.identity,
            "channels": [{"index": 0, "name": self.name, "stateKey": "on", "isControllable": True}],
        }

    def state(self) -> OutletDevice:
        return {
            "type": "Outlet",
            **self.identity,
            "online": self.is_online,
            "channels": [{"index": 0, "isOn": self.is_on, "label": self.name}],
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        for key, value in values.items():
            match channel_of(key), value:
                case ("outlet.channels[].isOn", 0), bool():
                    await self.bridge.command(self.bridge.lights.set_state(self.source_id, on=value))
                case _:
                    raise self.cannot_set(key)


class Sensor(reeve.devices.Device):
    def __init__(
        self, device: Device, readings: Mapping[str, Any], battery: DevicePower | None, is_online: bool
    ) -> None:
        super().__init__(device.id, device.metadata.name)
        self.readings = readings
        self.battery = battery
        self.is_online = is_online

    def description(self) -> DiscoveredSensorDevice:
        members = {member: SENSORS[member] for member in self.readings} | _battery_members(self.battery)
        return cast("DiscoveredSensorDevice", {"deviceKind": "sensor", **self.identity, **members})

    def state(self) -> SensorDevice:
        members = {**self.readings, **_battery_state(self.battery)}
        return cast("SensorDevice", {"type": "Sensor", **self.identity, "online": self.is_online, **members})


class Buttons(reeve.devices.Device):
    """A remote control, a wall switch or a doorbell. A dial comes after the buttons, as one more of them."""

    def __init__(
        self,
        device: Device,
        controls: Sequence[Button | BellButton | RelativeRotary],
        battery: DevicePower | None,
        is_online: bool,
    ) -> None:
        super().__init__(f"{device.id}-buttons", device.metadata.name)
        self.controls = controls
        self.indexes = {control.id: index for index, control in enumerate(controls)}
        self.battery = battery
        self.is_online = is_online

    def description(self) -> DiscoveredSceneControllerDevice:
        gestures = [_gestures_of(control) for control in self.controls]
        description = {
            "deviceKind": "sceneController",
            **self.identity,
            "availableEventTypes": list(dict.fromkeys(event for events in gestures for event in events)),
            "channels": [
                {"index": index, "name": _label(control), "availableEventTypes": gestures[index]}
                for index, control in enumerate(self.controls)
            ],
            **_battery_members(self.battery),
        }
        return cast("DiscoveredSceneControllerDevice", description)

    def state(self) -> SceneControllerDevice:
        state = {
            "type": "SceneController",
            **self.identity,
            "online": self.is_online,
            "buttons": [{"index": index, "label": _label(control)} for index, control in enumerate(self.controls)],
            **_battery_state(self.battery),
        }
        return cast("SceneControllerDevice", state)


def gesture(control: Button | BellButton | RelativeRotary, held: set[str]) -> tuple[str, str | None, str | None] | None:
    """The event that a report of the bridge is, with the direction and the details of a turn.

    A press is a row of reports: `initial_press`, then `short_release`, or `repeat` and `long_press` until
    `long_release`. `held` has the buttons that are held down, whose further reports are no events.
    """
    if isinstance(control, RelativeRotary):
        if control.relative_rotary is None or (turn := control.relative_rotary.value) is None:
            return None
        return RAW, turn.rotation.direction.value, json.dumps(dataclass_to_dict(turn.rotation))
    event_type = None
    match None if control.button is None else control.button.value:
        case ButtonEvent.INITIAL_PRESS:
            held.discard(control.id)
            event_type = SINGLE_CLICK if _is_press_only(control) else None
        case ButtonEvent.SHORT_RELEASE if control.id not in held:
            event_type = SINGLE_CLICK
        case ButtonEvent.REPEAT | ButtonEvent.LONG_PRESS if control.id not in held:
            held.add(control.id)
            event_type = HOLD
        case ButtonEvent.DOUBLE_SHORT_RELEASE:
            event_type = DOUBLE_CLICK
        case ButtonEvent.LONG_RELEASE:
            event_type = RELEASE
        case _:
            pass
    return None if event_type is None else (event_type, None, None)


def _gestures_of(control: Button | BellButton | RelativeRotary) -> list[str]:
    if isinstance(control, RelativeRotary):
        return [RAW]
    if _is_press_only(control):
        return [SINGLE_CLICK]
    values = control.button.event_values if control.button is not None else None
    has_double = values is not None and ButtonEvent.DOUBLE_SHORT_RELEASE in values
    return [SINGLE_CLICK, *([DOUBLE_CLICK] if has_double else []), HOLD, RELEASE]


def _is_press_only(control: Button | BellButton) -> bool:
    """A switch without a battery, such as the Hue tap switch, does not tell when a button is let go."""
    return control.button is not None and control.button.event_values == [ButtonEvent.INITIAL_PRESS]


def _label(control: Button | BellButton | RelativeRotary) -> str:
    match control:
        case RelativeRotary():
            return "Dial"
        case BellButton():
            return "Doorbell"
        case Button():
            return f"Button {control.metadata.control_id}"


def _readings(services: Services) -> dict[str, Any]:
    """The values by the name of the member, `None` for one that is not known or turned off in the Hue app."""
    readings: dict[str, Any] = {}
    for sensor in [*services[ResourceTypes.MOTION], *services[ResourceTypes.CAMERA_MOTION]]:
        readings["motionDetected"] = sensor.motion.value if sensor.enabled and sensor.motion else None
    for sensor in services[ResourceTypes.TEMPERATURE]:
        value = sensor.temperature.value if sensor.enabled else None
        readings["temperature"] = None if value is None else round(value, 1)
    for sensor in services[ResourceTypes.LIGHT_LEVEL]:
        level = sensor.light.value if sensor.enabled else None
        readings["illuminance"] = None if level is None else int(10 ** ((level - 1) / 10000))
    for sensor in services[ResourceTypes.CONTACT]:
        report = sensor.contact_report if sensor.enabled else None
        readings["contactOpen"] = None if report is None else report.state.value == "no_contact"
    for sensor in services[ResourceTypes.TAMPER]:
        readings["tamperDetected"] = any(report.state.value == "tampered" for report in sensor.tamper_reports)
    return readings


def _battery_members(battery: DevicePower | None) -> dict[str, Any]:
    if battery is None:
        return {}
    return {
        "batteryLevel": number("battery_level", "Battery level"),
        "batteryLow": toggle("battery_state", "Battery low"),
    }


def _battery_state(battery: DevicePower | None) -> dict[str, Any]:
    if battery is None:
        return {}
    level, state = battery.power_state.battery_level, battery.power_state.battery_state
    return {"batteryLevel": level, "batteryLow": None if state is None else state is not BatteryState.NORMAL}


def _is_active(scene: Scene | SmartScene) -> bool:
    if isinstance(scene, SmartScene):
        return scene.state is SmartSceneState.ACTIVE
    active = (SceneActiveStatus.STATIC, SceneActiveStatus.DYNAMIC_PALETTE)
    return scene.status is not None and scene.status.active in active


def _mirek(light: Light) -> int | None:
    """The color temperature that a light shows now, or `None` when it shows a color."""
    temperature = light.color_temperature
    return temperature.mirek if temperature is not None and temperature.mirek_valid and temperature.mirek else None


def _reciprocal(value: float) -> int:
    """Kelvin from mirek, and mirek from kelvin."""
    return round(1_000_000 / value)


def _color(x: float, y: float) -> ColorValue:
    """The brightest sRGB color with this chromaticity."""
    if y <= 0:
        return {"red": 255, "green": 255, "blue": 255, "model": "Xy", "x": x, "y": y}
    big_x, big_z = x / y, (1 - x - y) / y
    linear = [
        max(0.0, 3.2404542 * big_x - 1.5371385 - 0.4985314 * big_z),
        max(0.0, -0.9692660 * big_x + 1.8760108 + 0.0415560 * big_z),
        max(0.0, 0.0556434 * big_x - 0.2040259 + 1.0572252 * big_z),
    ]
    brightest = max(linear)
    red, green, blue = (round(255 * _companded(channel / brightest)) for channel in linear)
    return {"red": red, "green": green, "blue": blue, "model": "Xy", "x": round(x, 4), "y": round(y, 4)}


def _xy(color: ColorValue) -> tuple[float, float]:
    x, y = color.get("x"), color.get("y")
    if color.get("model") == "Xy" and x is not None and y is not None:
        return x, y
    red, green, blue = (_linear(color[channel] / 255) for channel in ("red", "green", "blue"))
    big_x = 0.4124564 * red + 0.3575761 * green + 0.1804375 * blue
    big_y = 0.2126729 * red + 0.7151522 * green + 0.0721750 * blue
    big_z = 0.0193339 * red + 0.1191920 * green + 0.9503041 * blue
    total = big_x + big_y + big_z
    return (0.3127, 0.3290) if total == 0 else (round(big_x / total, 4), round(big_y / total, 4))


def _linear(channel: float) -> float:
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def _companded(channel: float) -> float:
    return 12.92 * channel if channel <= 0.0031308 else 1.055 * channel ** (1 / 2.4) - 0.055
