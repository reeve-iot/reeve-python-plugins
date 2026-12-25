import unittest
from collections.abc import Mapping
from typing import Any

import reeve
from reeve.testing import Harness, Instance

import simulator
from main import Wled
from simulator import Controller, segment

LAMP = "aabbccddeeff"


def effect(name: str) -> dict[str, Any]:
    return {"light.effect": {"kind": "OpenEnum", "textValue": name}}


def color(red: int, green: int, blue: int, **more: int) -> dict[str, Any]:
    return {"light.color": {"red": red, "green": green, "blue": blue, **more}}


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(Wled, "reeve-plugin.json"))

    async def start(self, controller: Controller) -> Instance:
        controller.has_websocket = False
        await controller.listen()
        self.addAsyncCleanup(controller.close)
        instance = self.reeve.create(host=f"port-{controller.port}")
        await instance.start()
        return instance

    async def refused(self, instance: Instance, source_id: str, command: Mapping[str, Any]) -> None:
        with self.assertRaisesRegex(reeve.PluginError, "cannot be set") as failure:
            await instance.command(source_id, command)
        self.assertEqual(failure.exception.code, "NOT_SUPPORTED")

    def state(self, source_id: str = LAMP, *members: str) -> tuple[Any, ...]:
        return tuple(self.reeve.states[source_id].get(member) for member in members)

    async def test_one_segment_is_one_lamp_with_everything(self) -> None:
        await self.start(Controller(segment(0, color=[1, 2, 3]) | {"bri": 128, "fx": 3, "sx": 51}))

        self.assertEqual(list(self.reeve.devices), [LAMP])
        lamp = self.reeve.devices[LAMP]
        self.assertEqual(lamp["friendlyName"], "Desk")
        self.assertEqual(lamp["effect"]["allowedValues"], ["Solid", "Blink", "Breathe", "Rainbow"])
        self.assertEqual(
            self.state(LAMP, "isOn", "brightness", "color", "effect", "effectSpeed", "transition"),
            (True, 50, {"red": 1, "green": 2, "blue": 3}, "Breathe", 20, 0.7),
        )

    async def test_several_segments_are_lamps_below_the_whole(self) -> None:
        await self.start(Controller(segment(0) | {"on": False}, segment(2, name="Shelf") | {"bri": 51}))

        self.assertEqual(
            {source_id: device["friendlyName"] for source_id, device in self.reeve.devices.items()},
            {LAMP: "Desk", f"{LAMP}-segment0": "Desk segment 0", f"{LAMP}-segment2": "Desk Shelf"},
        )
        self.assertNotIn("color", self.reeve.devices[LAMP])
        self.assertNotIn("effect", self.reeve.devices[LAMP])
        self.assertEqual(self.state(LAMP, "isOn", "brightness"), (True, 100))
        self.assertEqual(self.state(f"{LAMP}-segment0", "isOn", "brightness"), (False, 100))
        self.assertEqual(self.state(f"{LAMP}-segment2", "isOn", "brightness"), (True, 20))

    async def test_segments_come_and_go(self) -> None:
        controller = Controller()
        await self.start(controller)

        await controller.change(seg=[{"id": 1}])
        await self.reeve.advance(10)
        several = dict(self.reeve.online), "color" in self.reeve.devices[LAMP]
        await controller.change(seg=[{"id": 1, "stop": 0}])
        await self.reeve.advance(10)

        self.assertEqual(several, ({LAMP: True, f"{LAMP}-segment0": True, f"{LAMP}-segment1": True}, False))
        self.assertEqual(self.reeve.online, {LAMP: True, f"{LAMP}-segment0": False, f"{LAMP}-segment1": False})
        self.assertIn("color", self.reeve.devices[LAMP])

    async def test_power_and_brightness_of_one_segment(self) -> None:
        controller = Controller(segment(0) | {"bri": 128})
        lamp = await self.start(controller)

        await lamp.command(LAMP, {"light.brightness": 40})
        dimmed = self.state(LAMP, "isOn", "brightness")
        await lamp.command(LAMP, {"light.isOn": False})
        off = self.state(LAMP, "isOn", "brightness")
        await lamp.command(LAMP, {"light.isOn": True})
        on = self.state(LAMP, "isOn", "brightness")
        await lamp.command(LAMP, {"light.brightness": 0})

        self.assertEqual((dimmed, off, on), ((True, 40), (False, 40), (True, 40)))
        self.assertFalse(self.reeve.states[LAMP]["isOn"])
        self.assertEqual(
            controller.commands,
            [
                {"seg": [{"id": 0, "on": True, "bri": 255}]},
                {"on": True, "bri": 102},
                {"on": False},
                {"seg": [{"id": 0, "on": True}]},
                {"on": True},
                {"on": False},
            ],
        )

    async def test_the_whole_and_a_segment_are_switched_apart(self) -> None:
        controller = Controller(segment(0), segment(1))
        lamp = await self.start(controller)

        await lamp.command(LAMP, {"light.isOn": True, "light.brightness": 20})
        await lamp.command(f"{LAMP}-segment1", {"light.isOn": False})
        await lamp.command(f"{LAMP}-segment0", {"light.brightness": 60, **color(0, 0, 255)})

        self.assertEqual(
            controller.commands,
            [
                {"on": True, "bri": 51},
                {"seg": [{"id": 1, "on": False}]},
                {"seg": [{"id": 0, "on": True, "bri": 153, "col": [[0, 0, 255]]}]},
            ],
        )
        self.assertEqual(self.state(LAMP, "isOn", "brightness"), (True, 20))
        self.assertEqual(self.state(f"{LAMP}-segment1", "isOn"), (False,))
        self.assertEqual(self.state(f"{LAMP}-segment0", "color"), ({"red": 0, "green": 0, "blue": 255},))

    async def test_a_color_switches_the_lamp_on(self) -> None:
        controller = Controller()
        controller.state["on"] = False
        lamp = await self.start(controller)

        await lamp.command(LAMP, color(10, 20, 30))

        self.assertEqual(self.state(LAMP, "isOn", "color"), (True, {"red": 10, "green": 20, "blue": 30}))

    async def test_a_color_of_leds_with_white(self) -> None:
        controller = Controller(segment(0, color=[1, 2, 3, 4]), capabilities=simulator.RGBW)
        lamp = await self.start(controller)
        before = self.state(LAMP, "color")

        await lamp.command(LAMP, color(10, 20, 30, white=40))
        with_white = self.state(LAMP, "color")
        await lamp.command(LAMP, color(10, 20, 30))

        self.assertEqual(before, ({"red": 1, "green": 2, "blue": 3, "white": 4},))
        self.assertEqual(with_white, ({"red": 10, "green": 20, "blue": 30, "white": 40},))
        self.assertEqual(controller.state["seg"][0]["col"][0], [10, 20, 30, 0])

    async def test_a_color_temperature_shows_as_white(self) -> None:
        for capabilities, start, white, modes in (
            (simulator.RGB_CCT, [1, 2, 3], [255, 255, 255], ["rgb", "color_temp"]),
            (simulator.RGBW_CCT, [1, 2, 3, 4], [0, 0, 0, 255], ["rgbw", "color_temp"]),
        ):
            with self.subTest(capabilities=capabilities):
                controller = Controller(segment(0, color=start), capabilities=capabilities)
                lamp = await self.start(controller)
                before = self.state(LAMP, "colorMode")

                await lamp.command(LAMP, {"light.colorTemperature": 4000})

                self.assertEqual(self.reeve.devices[LAMP]["colorMode"]["allowedValues"], modes)
                self.assertEqual(before, (modes[0],))
                self.assertEqual(self.state(LAMP, "colorMode", "colorTemperature"), ("color_temp", 3992))
                self.assertEqual(controller.state["seg"][0]["col"][0], white)

                await lamp.command(LAMP, color(0, 255, 0))

                self.assertEqual(self.state(LAMP, "colorMode"), (modes[0],))

    async def test_the_limits_of_the_color_temperature(self) -> None:
        controller = Controller(segment(0, color=[0, 0, 0, 255]), capabilities=simulator.WHITE_CCT)
        lamp = await self.start(controller)

        reached: list[Any] = []
        for kelvin in (1000, 2000, 6535, 9000):
            await lamp.command(LAMP, {"light.colorTemperature": kelvin})
            reached.append((controller.state["seg"][0]["cct"], *self.state(LAMP, "colorTemperature")))

        self.assertEqual(reached, [(0, 2000), (0, 2000), (255, 6535), (255, 6535)])
        self.assertNotIn("color", self.reeve.devices[LAMP])
        self.assertNotIn("colorMode", self.reeve.devices[LAMP])

    async def test_the_values_of_a_scene_bring_the_lamp_back(self) -> None:
        for primary in ([0, 0, 0, 255], [9, 8, 7, 0]):
            with self.subTest(primary=primary):
                controller = Controller(segment(0, color=primary), capabilities=simulator.RGBW_CCT)
                lamp = await self.start(controller)
                saved = self.reeve.states[LAMP]

                await lamp.command(LAMP, {"light.colorTemperature": 2500})
                await lamp.command(
                    LAMP, {"light.color": saved["color"], "light.colorTemperature": saved["colorTemperature"]}
                )

                self.assertEqual(self.reeve.states[LAMP], saved)

    async def test_an_effect_and_its_speed(self) -> None:
        controller = Controller()
        lamp = await self.start(controller)

        await lamp.command(LAMP, effect("Rainbow"))
        await lamp.command(LAMP, {"light.effectSpeed": 80})

        self.assertEqual(self.state(LAMP, "effect", "effectSpeed"), ("Rainbow", 80))
        self.assertEqual(controller.commands[0], {"seg": [{"id": 0, "on": True, "fx": 4}]})
        self.assertEqual(controller.commands[-1], {"seg": [{"id": 0, "sx": 204}]})

    async def test_a_transition_is_for_a_command_and_alone_the_setting(self) -> None:
        controller = Controller()
        lamp = await self.start(controller)

        await lamp.command(LAMP, {"light.isOn": False, "light.transition": 2})
        after_a_command = self.state(LAMP, "transition")
        await lamp.command(LAMP, {"light.transition": 1.5})

        self.assertEqual(controller.commands, [{"on": False, "tt": 20}, {"transition": 15}])
        self.assertEqual((*after_a_command, *self.state(LAMP, "transition")), (0.7, 1.5))

    async def test_the_microphone_is_the_music_mode(self) -> None:
        controller = Controller()
        controller.state["AudioReactive"] = {"on": False}
        lamp = await self.start(controller)

        await lamp.command(LAMP, {"light.musicMode": True})

        self.assertEqual(self.state(LAMP, "musicMode"), (True,))
        self.assertEqual(controller.commands, [{"AudioReactive": {"enabled": True}}])

    async def test_a_relay_is_only_switched(self) -> None:
        lamp = await self.start(Controller(capabilities=simulator.RELAY))

        self.assertNotIn("brightness", self.reeve.devices[LAMP])
        self.assertIsNone(self.reeve.states[LAMP].get("brightness"))
        await self.refused(lamp, LAMP, {"light.brightness": 40})

    async def test_what_a_lamp_cannot_do_is_refused_and_nothing_is_sent(self) -> None:
        controller = Controller(segment(0), segment(1), capabilities=simulator.WHITE)
        lamp = await self.start(controller)

        for source_id, command in (
            (LAMP, color(1, 2, 3)),
            (LAMP, effect("Rainbow")),
            (LAMP, {"light.effectSpeed": 40}),
            (LAMP, {"light.musicMode": True}),
            (f"{LAMP}-segment0", color(1, 2, 3)),
            (f"{LAMP}-segment0", {"light.colorTemperature": 3000}),
            (f"{LAMP}-segment0", {"light.isOn": True, **effect("Fireworks")}),
            (f"{LAMP}-segment0", {"light.musicMode": True}),
        ):
            with self.subTest(source_id=source_id, command=command):
                await self.refused(lamp, source_id, command)

        self.assertEqual(controller.commands, [])

    async def test_sensors_at_the_controller(self) -> None:
        controller = Controller()
        controller.sensors = {"temperature": [70.7, "°F"], "temp": [21.5, " °C"], "humidity": [40, " RH"], "PIR": True}
        await self.start(controller)

        self.assertEqual(self.reeve.devices[f"{LAMP}-climate"]["friendlyName"], "Desk climate")
        self.assertEqual(self.state(f"{LAMP}-temperature", "temperature", "humidity"), (21.5, None))
        self.assertEqual(self.state(f"{LAMP}-climate", "temperature", "humidity"), (21.5, 40))

    async def test_a_sensor_with_an_error_is_offline(self) -> None:
        controller = Controller()
        controller.sensors = {"temperature": [20, "°C"]}
        await self.start(controller)

        controller.sensors = {"temperature": ["Sensor Error!", ""]}
        await self.reeve.advance(10)

        self.assertEqual(self.reeve.online, {LAMP: True, f"{LAMP}-temperature": False})
