import unittest
from typing import Any
from unittest import mock

import reeve
from reeve.testing import Harness, Instance

import main
import simulator
from simulator import MAC, METER, button, component, cover, light, switch

POWER = {"power": 12.5, "energy": 1.5, "voltage": 231.4, "current": 0.054}
ON = {"light.isOn": True}


def wish(state: str) -> dict[str, Any]:
    return {"cover.state": {"kind": "Enum", "tokenValue": state}}


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(main.Shelly, "reeve-plugin.json"))

    async def start(self, *components: simulator.Component, **options: Any) -> Instance:
        self.device = simulator.Device(*components, **options)
        await self.device.listen()
        self.addAsyncCleanup(self.device.close)
        instance = self.reeve.create(host=self.device.address)
        await instance.start()
        return instance

    def names(self) -> dict[str, tuple[str, str]]:
        return {
            source_id.removeprefix(f"{MAC}-"): (device["deviceKind"], device["friendlyName"])
            for source_id, device in self.reeve.devices.items()
        }

    def description(self, key: str) -> dict[str, Any]:
        return self.reeve.devices[f"{MAC}-{key}"]

    def state(self, key: str) -> dict[str, Any]:
        return self.reeve.states[f"{MAC}-{key}"]

    async def command(self, instance: Instance, key: str, values: Any) -> None:
        self.device.calls.clear()
        await instance.command(f"{MAC}-{key}", values)

    async def assert_refused(self, instance: Instance, key: str, values: Any) -> None:
        with self.assertRaises(reeve.PluginError):
            await self.command(instance, key, values)
        self.assertEqual(self.device.calls, [])


class RelayTests(DeviceTests):
    async def test_a_relay_without_a_meter_is_a_switch(self) -> None:
        instance = await self.start(switch(0))
        self.assertEqual(self.names(), {"switch:0": ("switch", "Hall")})

        await self.command(instance, "switch:0", {"switch.channels[0].isOn": True})

        self.assertEqual(self.device.calls, [("Switch.Set", {"id": 0, "on": True})])
        await self.reeve.until(lambda: self.state("switch:0")["channels"][0]["isOn"])
        await self.assert_refused(instance, "switch:0", {"switch.channels[1].isOn": True})

    async def test_a_relay_with_a_meter_is_an_outlet(self) -> None:
        instance = await self.start(switch(0, has_meter=True))
        self.assertEqual(self.names(), {"switch:0": ("outlet", "Hall")})
        self.assertEqual(self.state("switch:0")["power"], POWER)
        self.assertIn("powerWatts", self.description("switch:0"))

        await self.command(instance, "switch:0", {"outlet.channels[0].isOn": True})

        self.assertEqual(self.device.calls, [("Switch.Set", {"id": 0, "on": True})])

    async def test_each_of_several_relays_is_a_device(self) -> None:
        instance = await self.start(switch(0), switch(1, name="Garden"))
        self.assertEqual(self.names(), {"switch:0": ("switch", "Hall Output 0"), "switch:1": ("switch", "Garden")})

        await self.command(instance, "switch:1", {"switch.channels[0].isOn": True})

        self.assertEqual(self.device.calls, [("Switch.Set", {"id": 1, "on": True})])

    async def test_a_relay_for_a_lamp_is_a_light(self) -> None:
        instance = await self.start(switch(0), switch(1, has_meter=True), consumption_types=["", "Lights"])
        self.assertEqual(
            self.names(),
            {
                "switch:0": ("switch", "Hall Output 0"),
                "switch:1": ("light", "Hall Output 1"),
                "switch:1-power": ("sensor", "Hall Output 1 power"),
            },
        )

        await self.command(instance, "switch:1", ON)

        self.assertEqual(self.device.calls, [("Switch.Set", {"id": 1, "on": True})])
        await self.assert_refused(instance, "switch:1", {"light.brightness": 50})

    async def test_a_relay_of_a_thermostat_cannot_be_switched(self) -> None:
        self.device = simulator.Device(switch(0), component("temperature:0", {"tC": 21.5}))
        self.device.status["sys"]["relay_in_thermostat"] = True
        await self.device.listen()
        self.addAsyncCleanup(self.device.close)

        await self.reeve.create(host=self.device.address).start()

        self.assertEqual(self.names(), {"sensor:0": ("sensor", "Hall")})

    async def test_the_relays_of_a_cover_are_no_switches(self) -> None:
        instance = await self.start(switch(0), switch(1))
        self.device.fit(cover())
        await self.device.happen("sys", "config_changed", cfg_rev=12)
        await self.reeve.until(lambda: not any(self.reeve.online[f"{MAC}-switch:{index}"] for index in (0, 1)))

        self.assertTrue(self.reeve.online[f"{MAC}-cover:0"])
        await self.assert_refused(instance, "switch:0", {"switch.channels[0].isOn": True})

    async def test_returned_energy_is_not_consumed_energy(self) -> None:
        await self.start(switch(0, has_meter=True))
        await self.device.change("switch:0", apower=-300.0, ret_aenergy={"total": 500.0})
        await self.reeve.until(lambda: f"{MAC}-switch:0-export" in self.reeve.states)

        self.assertEqual(self.state("switch:0")["power"]["energy"], 1.0)
        export = self.state("switch:0-export")
        self.assertEqual((export["power"], export["energy"]), (300, 0.5))


class LightTests(DeviceTests):
    async def test_a_dimmer(self) -> None:
        instance = await self.start(light("light"))
        state = self.state("light:0")
        self.assertEqual((self.names(), state["isOn"], state["brightness"]), ({"light:0": ("light", "Hall")}, True, 40))

        for values, params in (
            ({"light.isOn": False}, {"on": False}),
            ({"light.isOn": True}, {"on": True}),
            ({"light.brightness": 65}, {"on": True, "brightness": 65}),
            ({"light.brightness": 0}, {"on": False}),
            ({"light.isOn": False, "light.brightness": 65}, {"on": False}),
            ({"light.isOn": False, "light.transition": 3}, {"on": False, "transition_duration": 3}),
            (
                {"light.brightness": 65, "light.transition": 0},
                {"on": True, "brightness": 65, "transition_duration": 0.5},
            ),
        ):
            with self.subTest(values=values):
                await self.command(instance, "light:0", values)
                self.assertEqual(self.device.calls, [("Light.Set", {"id": 0} | params)])
        await self.assert_refused(instance, "light:0", {"light.transition": 3})
        await self.assert_refused(instance, "light:0", {"light.colorTemperature": 3000})

    async def test_lights_with_colours(self) -> None:
        instance = await self.start(light("rgb"), light("rgbw", 1), light("cct", 2), light("rgbcct", 3))
        color = {"red": 255, "green": 128, "blue": 0}
        green = {"red": 0, "green": 255, "blue": 0}

        self.assertEqual(self.state("rgb:0")["color"], color)
        self.assertEqual(self.state("rgbw:1")["color"], color | {"white": 20})
        self.assertEqual(self.state("cct:2")["colorTemperature"], 3000)
        self.assertEqual((self.state("rgbcct:3")["colorMode"], self.state("rgbcct:3")["color"]), ("rgb", color))
        self.assertEqual(self.names()["cct:2"], ("light", "Hall CCT light 2"))
        for key, values, call in (
            ("rgb:0", {"light.color": green}, ("RGB.Set", {"id": 0, "on": True, "rgb": [0, 255, 0]})),
            (
                "rgbw:1",
                {"light.color": green | {"white": 99}},
                ("RGBW.Set", {"id": 1, "on": True, "rgb": [0, 255, 0], "white": 99}),
            ),
            ("cct:2", {"light.colorTemperature": 9000}, ("CCT.Set", {"id": 2, "on": True, "ct": 6500})),
            (
                "rgbcct:3",
                {"light.colorTemperature": 4000},
                ("RGBCCT.Set", {"id": 3, "on": True, "ct": 4000, "mode": "cct"}),
            ),
            (
                "rgbcct:3",
                {"light.color": green},
                ("RGBCCT.Set", {"id": 3, "on": True, "rgb": [0, 255, 0], "mode": "rgb"}),
            ),
        ):
            with self.subTest(key=key, values=values):
                await self.command(instance, key, values)
                self.assertEqual(self.device.calls, [call])

        await self.device.change("rgbcct:3", mode="cct", ct=2700)
        await self.reeve.until(lambda: self.state("rgbcct:3")["colorMode"] == "color_temp")
        self.assertEqual(self.state("rgbcct:3")["colorTemperature"], 2700)


class CoverTests(DeviceTests):
    async def test_a_cover_with_slats(self) -> None:
        instance = await self.start(cover(has_slats=True))
        self.assertEqual(self.names(), {"cover:0": ("cover", "Hall"), "cover:0-power": ("sensor", "Hall power")})
        state = self.state("cover:0")
        self.assertEqual((state["position"], state["state"], state["tiltPercent"]), (100, "open", 50))

        for values, call in (
            (
                {"cover.position": 0, "cover.tiltPercent": 20},
                ("Cover.GoToPosition", {"id": 0, "pos": 0, "slat_pos": 20}),
            ),
            ({"cover.tiltPercent": 70}, ("Cover.GoToPosition", {"id": 0, "slat_pos": 70})),
            (wish("stop"), ("Cover.Stop", {"id": 0})),
            (wish("open"), ("Cover.Open", {"id": 0})),
            (wish("close"), ("Cover.Close", {"id": 0})),
        ):
            with self.subTest(values=values):
                await self.command(instance, "cover:0", values)
                self.assertEqual(self.device.calls, [call])

    async def test_a_cover_that_was_not_calibrated_has_no_position(self) -> None:
        instance = await self.start(cover(is_calibrated=False))
        state = self.state("cover:0")

        self.assertEqual((state.get("position"), state.get("state"), state["moving"]), (None, None, False))
        self.assertFalse(self.description("cover:0")["position"]["isControllable"])
        await self.assert_refused(instance, "cover:0", {"cover.position": 50})
        await self.assert_refused(instance, "cover:0", {"cover.tiltPercent": 50})
        await self.device.change("cover:0", state="closed")
        await self.reeve.until(lambda: self.state("cover:0").get("state") == "close")

    async def test_the_position_follows_a_cover_that_moves(self) -> None:
        with mock.patch.object(main, "COVER_SECONDS", 0.01):
            await self.start(cover())
            await self.device.change("cover:0", state="closing")
            self.device.status["cover:0"]["current_pos"] = 60
            await self.reeve.until(lambda: self.state("cover:0")["position"] == 60)
            self.assertEqual((self.state("cover:0")["state"], self.state("cover:0")["moving"]), ("closing", True))

            self.device.status["cover:0"] |= {"state": "closed", "current_pos": 0}
            await self.reeve.until(lambda: not self.state("cover:0")["moving"])

        self.assertEqual((self.state("cover:0")["state"], self.state("cover:0")["position"]), ("close", 0))


class MeterTests(DeviceTests):
    async def test_a_meter_for_three_phases(self) -> None:
        phases = {"a": (2166.2, 227.0, 9.592), "b": (-3.6, 230.0, 0.044), "c": (244.0, 230.2, 1.479)}
        status: dict[str, Any] = {"total_act_power": 2406.6, "total_current": 11.1}
        data: dict[str, Any] = {"total_act": 5415414.19, "total_act_ret": 0.0}
        for phase, (power, voltage, current) in phases.items():
            status |= {f"{phase}_act_power": power, f"{phase}_voltage": voltage, f"{phase}_current": current}
            data[f"{phase}_total_act_energy"] = 2000.0
        await self.start(component("em:0", status), component("emdata:0", data))

        self.assertEqual(
            self.names(),
            {
                "em:0": ("sensor", "Hall"),
                "em:0-a": ("sensor", "Hall Phase A"),
                "em:0-b": ("sensor", "Hall Phase B"),
                "em:0-c": ("sensor", "Hall Phase C"),
            },
        )
        whole, phase = self.state("em:0"), self.state("em:0-b")
        self.assertEqual((whole["power"], whole["energy"], whole["current"]), (2406.6, 5415.41419, 11.1))
        self.assertEqual(
            (phase["power"], phase["energy"], phase["voltage"], phase["current"]), (-3.6, 2.0, 230.0, 0.044)
        )

    async def test_single_meters(self) -> None:
        await self.start(
            component("em1:0", {"act_power": -800.0, "voltage": 230.0, "current": 3.5}, name="Solar"),
            component("em1:1", {"act_power": 90.0, "voltage": 231.0, "current": 0.4}),
            component("em1data:0", {"total_act_energy": 10.0, "total_act_ret_energy": 4000.0}),
            component("em1data:1", {"total_act_energy": 7000.0, "total_act_ret_energy": 0.0}),
        )

        self.assertEqual(
            self.names(),
            {
                "em1:0": ("sensor", "Solar"),
                "em1:0-export": ("sensor", "Solar export"),
                "em1:1": ("sensor", "Hall Energy Meter 1"),
            },
        )
        self.assertEqual((self.state("em1:0")["power"], self.state("em1:0")["energy"]), (-800, 0.01))
        self.assertEqual((self.state("em1:0-export")["power"], self.state("em1:0-export")["energy"]), (800, 4))

    async def test_a_meter_without_a_relay(self) -> None:
        await self.start(component("pm1:0", METER))

        self.assertEqual(self.names(), {"pm1:0": ("sensor", "Hall")})
        self.assertEqual({member: self.state("pm1:0")[member] for member in POWER}, POWER)


class SensorTests(DeviceTests):
    async def test_values_of_one_probe_are_one_sensor(self) -> None:
        await self.start(
            switch(0),
            component("temperature:0", {"tC": 21.5}),
            component("humidity:0", {"rh": 48.0}),
            component("illuminance:0", {"lux": 120, "illumination": "twilight"}),
            component("devicepower:0", {"battery": {"V": 5.2, "percent": 87}, "external": {"present": True}}),
            component("flood:0", {"alarm": True, "mute": False}),
            component("motion:0", {"motion": True}),
            component("temperature:100", {"tC": None, "errors": ["read"]}, name="Boiler"),
            component("voltmeter:101", {"voltage": 4.32}),
            component("presencezone:200", {"value": True, "num_objects": 1}, name="Sofa"),
        )

        first = self.state("sensor:0")
        members = ("temperature", "humidity", "illuminance", "batteryLevel", "leakDetected", "motionDetected")
        self.assertEqual([first[member] for member in members], [21.5, 48, 120, 87, True, True])
        self.assertEqual(
            {key: name for key, (kind, name) in self.names().items() if kind == "sensor"},
            {
                "sensor:0": "Hall sensor",
                "sensor:100": "Hall Boiler",
                "sensor:101": "Hall sensor 101",
                "sensor:200": "Hall Sofa",
            },
        )
        self.assertIsNone(self.state("sensor:100").get("temperature"))
        self.assertEqual(self.state("sensor:101")["voltage"], 4.32)
        self.assertTrue(self.state("sensor:200")["presenceDetected"])

    async def test_what_a_device_does_not_have_is_no_sensor(self) -> None:
        missing = ["Sensor driver missing from firmware"]
        await self.start(
            switch(0),
            component("temperature:0", {"tC": -275.1, "errors": missing}),
            component("devicepower:0", {"battery": None, "external": {"present": True}}),
            component("illuminance:0", {"illumination": "twilight"}),
        )

        self.assertEqual(self.names(), {"switch:0": ("switch", "Hall")})

    async def test_a_smoke_detector(self) -> None:
        await self.start(component("smoke:0", {"alarm": True, "mute": False}))

        self.assertEqual(self.names(), {"smoke:0": ("smokeCoDetector", "Hall")})
        self.assertEqual((self.state("smoke:0")["smokeDetected"], self.state("smoke:0")["muted"]), (True, False))


class ButtonTests(DeviceTests):
    def events(self) -> list[tuple[str, int]]:
        events = [request["event"] for request in self.reeve.asked("device.event")]
        return [(event["eventType"], event["payload"]["buttonIndex"]) for event in events]

    async def test_presses_are_events(self) -> None:
        rocker = component("input:1", {"state": False}, type="switch")
        await self.start(button(0), rocker, button(2, "Door"))
        self.assertEqual(self.names(), {"inputs": ("sceneController", "Hall")})
        self.assertEqual(
            self.state("inputs")["buttons"], [{"index": 0, "label": "Input 0"}, {"index": 2, "label": "Door"}]
        )

        for index, *presses in (
            (0, "btn_down", "btn_up", "single_push"),
            (2, "btn_down", "btn_up", "btn_down", "btn_up", "double_push"),
            (1, "single_push"),
            (0, "triple_push"),
            (2, "btn_down", "long_push", "btn_up"),
        ):
            for press in presses:
                await self.device.happen(f"input:{index}", press)
        await self.reeve.until(lambda: len(self.events()) == 5)

        self.assertEqual(
            self.events(),
            [
                ("button.singleClick", 0),
                ("button.doubleClick", 2),
                ("button.tripleClick", 0),
                ("button.hold", 2),
                ("button.release", 2),
            ],
        )
