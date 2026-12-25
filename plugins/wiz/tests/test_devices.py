from collections.abc import Mapping
from typing import Any

import reeve
from reeve.testing import Instance

import simulator
from home import Home

LIGHT, FAN, OUTLET = "a8bb5006033d-light", "a8bb5006033d-fan", "a8bb5006033d-outlet"


def token(value: str) -> Mapping[str, object]:
    return {"kind": "Enum", "tokenValue": value}


def text(value: str) -> Mapping[str, object]:
    return {"kind": "OpenEnum", "textValue": value}


def rgb(red: int, green: int, blue: int) -> dict[str, int]:
    return {"red": red, "green": green, "blue": blue}


class DeviceTests(Home):
    async def state_after(self, instance: Instance, source_id: str, command: Mapping[str, Any]) -> dict[str, Any]:
        """The state once the device has pushed what the command changed."""
        reports = len(self.reeve.asked("device.state"))
        await instance.command(source_id, command)
        await self.reeve.until(lambda: len(self.reeve.asked("device.state")) > reports)
        return self.reeve.states[source_id]

    async def test_a_color_light_says_what_it_can_do(self) -> None:
        await self.start(simulator.ColorLight())

        light = self.reeve.devices[LIGHT]

        self.assertEqual(light["friendlyName"], "WiZ color light 06033D")
        self.assertEqual((light["colorTemperature"]["minValue"], light["colorTemperature"]["maxValue"]), (2200, 6500))
        self.assertIn("color", light)
        self.assertIn("Ocean", light["effect"]["allowedValues"])
        self.assertNotIn("Rhythm", light["effect"]["allowedValues"])

    async def test_a_color_light_has_its_first_state(self) -> None:
        await self.start(simulator.ColorLight())

        state = self.reeve.states[LIGHT]

        self.assertEqual((state["isOn"], state["brightness"], state["color"]), (False, 13, rgb(255, 127, 0)))
        self.assertIsNone(state["colorTemperature"])
        self.assertIsNone(state["effect"])

    async def test_a_light_is_switched_and_dimmed(self) -> None:
        device = simulator.ColorLight()
        instance = await self.start(device)

        states = [
            await self.state_after(instance, LIGHT, command)
            for command in (
                {"light.isOn": True},
                {"light.brightness": 40},
                {"light.brightness": 0},
                {"light.isOn": True, "light.brightness": 3},
                {"light.isOn": False},
            )
        ]

        self.assertEqual(
            [(state["isOn"], state["brightness"]) for state in states],
            [(True, 13), (True, 40), (False, 40), (True, 10), (False, 10)],
        )
        self.assertEqual(
            device.commands,
            [
                {"state": True},
                {"dimming": 40, "state": True},
                {"state": False},
                {"dimming": 10, "state": True},
                {"state": False},
            ],
        )

    async def test_colors_come_back_as_they_were_set(self) -> None:
        instance = await self.start(simulator.ColorLight())

        for color in (rgb(255, 0, 0), rgb(0, 0, 255), rgb(255, 128, 128), rgb(255, 200, 200), rgb(255, 255, 255)):
            with self.subTest(color=color):
                state = await self.state_after(instance, LIGHT, {"light.color": color})

                for part, value in color.items():
                    self.assertAlmostEqual(state["color"][part], value, delta=2)

    async def test_a_dark_color_is_the_same_color_and_leaves_the_brightness(self) -> None:
        instance = await self.start(simulator.ColorLight())

        state = await self.state_after(instance, LIGHT, {"light.color": rgb(0, 100, 0)})

        self.assertEqual((state["color"], state["brightness"]), (rgb(0, 255, 0), 13))

    async def test_white_takes_the_place_of_a_color(self) -> None:
        device = simulator.ColorLight()
        instance = await self.start(device)

        state = await self.state_after(instance, LIGHT, {"light.colorTemperature": 4000})

        self.assertEqual((state["colorTemperature"], state["color"]), (4000, None))
        self.assertEqual(device.commands, [{"temp": 4000, "state": True}])

    async def test_a_scene_and_its_speed(self) -> None:
        device = simulator.ColorLight()
        instance = await self.start(device)

        state = await self.state_after(instance, LIGHT, {"light.effect": text("Ocean")})
        faster = await self.state_after(instance, LIGHT, {"light.effectSpeed": 50})

        self.assertEqual(state["effect"], "Ocean")
        self.assertEqual((faster["effect"], faster["effectSpeed"]), ("Ocean", 50))
        self.assertEqual(device.commands, [{"sceneId": 1, "state": True}, {"speed": 105}])

    async def test_a_scene_the_light_does_not_have_is_refused(self) -> None:
        instance = await self.start(simulator.WhiteLight())

        for scene in ("Ocean", "Rhythm", "Moon"):
            with self.subTest(scene=scene), self.assertRaisesRegex(reeve.PluginError, "cannot be set"):
                await instance.command(LIGHT, {"light.effect": text(scene)})

    async def test_a_white_light_with_old_firmware_has_no_color(self) -> None:
        instance = await self.start(simulator.WhiteLight())

        state = await self.state_after(instance, LIGHT, {"light.colorTemperature": 6500})

        self.assertEqual(state["colorTemperature"], 6500)
        self.assertNotIn("color", self.reeve.devices[LIGHT])
        with self.assertRaisesRegex(reeve.PluginError, "cannot be set"):
            await instance.command(LIGHT, {"light.color": rgb(255, 0, 0)})

    async def test_a_dimmable_light_has_no_color_temperature(self) -> None:
        instance = await self.start(simulator.DimmableLight())

        state = await self.state_after(instance, LIGHT, {"light.brightness": 50})

        self.assertEqual((state["isOn"], state["brightness"], state["colorTemperature"]), (True, 50, None))
        self.assertNotIn("colorTemperature", self.reeve.devices[LIGHT])
        with self.assertRaisesRegex(reeve.PluginError, "cannot be set"):
            await instance.command(LIGHT, {"light.colorTemperature": 3000})

    async def test_a_plug_with_a_meter(self) -> None:
        device = simulator.Plug()
        device.milliwatts = 1065385
        instance = await self.start(device)
        first = self.reeve.states[OUTLET]

        state = await self.state_after(instance, OUTLET, {"outlet.channels[0].isOn": True})
        off = await self.state_after(instance, OUTLET, {"outlet.channels[0].isOn": False})

        self.assertEqual((first["channels"][0]["isOn"], first["power"]["power"]), (False, 1065.385))
        self.assertEqual((state["channels"][0]["isOn"], state["power"]["power"]), (True, 1065.385))
        self.assertFalse(off["channels"][0]["isOn"])
        self.assertEqual(self.reeve.devices[OUTLET]["powerWatts"]["unit"], "watt")
        self.assertEqual(device.commands, [{"state": True}, {"state": False}])

    async def test_a_plug_without_a_meter_reports_no_power(self) -> None:
        await self.start(simulator.Plug())

        self.assertNotIn("powerWatts", self.reeve.devices[OUTLET])
        self.assertIsNone(self.reeve.states[OUTLET]["power"])

    async def test_a_channel_the_plug_does_not_have_is_refused(self) -> None:
        instance = await self.start(simulator.Plug())

        with self.assertRaisesRegex(reeve.PluginError, "cannot be set"):
            await instance.command(OUTLET, {"outlet.channels[1].isOn": True})

    async def test_a_fan_and_its_light_are_two_devices(self) -> None:
        device = simulator.CeilingFan()
        instance = await self.start(device)

        light = await self.state_after(instance, LIGHT, {"light.isOn": True})

        self.assertEqual(self.reeve.devices[FAN]["friendlyName"], "WiZ fan 06033D")
        self.assertEqual(light["friendlyName"], "WiZ fan 06033D light")
        self.assertEqual((light["isOn"], self.reeve.states[FAN]["isOn"]), (True, False))
        self.assertNotIn("effect", self.reeve.devices[LIGHT])

    async def test_the_commands_of_a_fan(self) -> None:
        device = simulator.CeilingFan()
        instance = await self.start(device)

        states = [
            await self.state_after(instance, FAN, command)
            for command in (
                {"fan.isOn": True},
                {"fan.percent": 60},
                {"fan.presetMode": text("breeze")},
                {"fan.direction": token("reverse")},
                {"fan.presetMode": text("normal")},
                {"fan.percent": 0},
                {"fan.percent": 16},
                {"fan.isOn": False},
            )
        ]

        self.assertEqual(
            [(state["isOn"], state["percent"], state["presetMode"], state["direction"]) for state in states],
            [
                (True, 50, "normal", "forward"),
                (True, 66, "normal", "forward"),
                (True, 66, "breeze", "forward"),
                (True, 66, "breeze", "reverse"),
                (True, 66, "normal", "reverse"),
                (False, 66, "normal", "reverse"),
                (True, 16, "normal", "reverse"),
                (False, 16, "normal", "reverse"),
            ],
        )

    async def test_a_mode_the_fan_does_not_have_is_refused(self) -> None:
        instance = await self.start(simulator.CeilingFan())

        with self.assertRaisesRegex(reeve.PluginError, "cannot be set"):
            await instance.command(FAN, {"fan.presetMode": text("storm")})
