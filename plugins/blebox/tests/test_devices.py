import unittest
from collections.abc import Mapping
from typing import Any

import reeve
from reeve.testing import Harness, Instance

import simulator
from main import BleBox


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(BleBox, "reeve-plugin.json"))

    async def start(self, product: simulator.Product) -> Instance:
        await product.listen()
        self.addAsyncCleanup(product.close)
        box = self.reeve.create(host="127.0.0.1", port=product.port)
        await box.start()
        return box

    async def states_after(self, box: Instance, source_id: str, *commands: Mapping[str, Any]) -> list[dict[str, Any]]:
        states = [self.reeve.states[source_id]]
        for command in commands:
            await box.command(source_id, command)
            states.append(self.reeve.states[source_id])
        return states

    async def test_a_tilting_shutter(self) -> None:
        product = simulator.ShutterBox("Blind", "a")
        box = await self.start(product)

        states = await self.states_after(
            box, "a-cover1", state("open"), {"cover.position": 30}, {"cover.tiltPercent": 75}, state("stop")
        )

        self.assertEqual(
            [(state["position"], state["state"], state["tiltPercent"]) for state in states],
            [(0, "close", 0), (100, "opening", 0), (30, "closing", 0), (30, "closing", 75), (30, "open", 75)],
        )
        self.assertEqual(product.commands, ["GET /s/u", "GET /s/p/70", "GET /s/t/25", "GET /s/s"])

    async def test_a_garage_door_opens_and_closes_and_takes_no_position(self) -> None:
        box = await self.start(simulator.GateBox("Garage", "g"))

        states = await self.states_after(box, "g-cover1", state("open"), state("close"))

        self.assertEqual(
            [(state["position"], state["state"]) for state in states], [(0, "close"), (100, "open"), (0, "close")]
        )
        self.assertEqual(states[0]["deviceClass"], "garage")
        self.assertFalse(self.reeve.devices["g-cover1"]["position"]["isControllable"])
        with self.assertRaisesRegex(reeve.PluginError, "cannot be set"):
            await box.command("g-cover1", {"cover.position": 30})

    async def test_a_gate_that_does_not_know_its_position_reports_none(self) -> None:
        product = simulator.GateBox("Gate", "g")
        product.position = -1

        await self.start(product)

        self.assertIsNone(self.reeve.states["g-cover1"].get("position"))
        self.assertIsNone(self.reeve.states["g-cover1"].get("state"))

    async def test_the_relays_of_a_box_are_channels_of_one_switch(self) -> None:
        product = simulator.SwitchBoxD("Lamps", "b")
        box = await self.start(product)

        states = await self.states_after(box, "b-switch", {"switch.channels[0].isOn": True})

        self.assertEqual(
            [[(channel["label"], channel["isOn"]) for channel in state["channels"]] for state in states],
            [[("Kitchen", False), ("Hall", True)], [("Kitchen", True), ("Hall", True)]],
        )
        self.assertEqual(product.commands, ["GET /s/0/1"])
        meter = self.reeve.states["b-sensor1"]
        self.assertEqual((meter["power"], meter["energy"]), (80, 137))

    async def test_a_channel_the_box_does_not_have_is_refused(self) -> None:
        box = await self.start(simulator.SwitchBoxD("Lamps", "b"))

        with self.assertRaises(reeve.PluginError) as refused:
            await box.command("b-switch", {"switch.channels[2].isOn": True})

        self.assertEqual(refused.exception.code, "NOT_SUPPORTED")

    async def test_a_dimmer(self) -> None:
        box = await self.start(simulator.DimmerBox("Dimmer", "c"))

        states = await self.states_after(
            box,
            "c-light1",
            {"light.isOn": True},
            {"light.isOn": True, "light.brightness": 40},
            {"light.brightness": 0},
            {"light.brightness": 0.1},
            {"light.isOn": False},
        )

        self.assertEqual(
            [(state["isOn"], state["brightness"]) for state in states],
            [(False, 0), (True, 100), (True, 40), (False, 0), (True, 0), (False, 0)],
        )

    async def test_a_colour_light_keeps_its_colour_at_another_brightness(self) -> None:
        product = simulator.LightBox("Strip", "d")
        box = await self.start(product)

        states = await self.states_after(box, "d-light1", {"light.brightness": 50})

        self.assertEqual(states[-1]["brightness"], 50)
        self.assertEqual(product.color, "00804000")

    async def test_different_readings_share_a_sensor_and_equal_ones_do_not(self) -> None:
        await self.start(
            simulator.MultiSensor(
                "Bath", "e", ("temperature", 2187), ("humidity", 4615), ("flood", 0), ("wind", 12), ("temperature", 400)
            )
        )

        first, second = self.reeve.states["e-sensor1"], self.reeve.states["e-sensor2"]
        self.assertEqual((first["temperature"], first["humidity"], first["leakDetected"]), (21.9, 46.15, False))
        self.assertEqual(second["temperature"], 4.0)
        self.assertNotIn("humidity", second)
        self.assertNotIn("wind", self.reeve.devices["e-sensor1"])

    async def test_milliamperes_and_kilowatt_hours_become_the_units_of_reeve(self) -> None:
        await self.start(simulator.MultiSensor("Meter", "m", ("current", 1500), ("forwardActiveEnergy", 2500)))

        meter = self.reeve.states["m-sensor1"]
        self.assertEqual((meter["current"], meter["energy"]), (1.5, 2500))

    async def test_a_broken_probe_reports_no_value(self) -> None:
        product = simulator.MultiSensor("Air", "f", ("temperature", 0))
        product.sensors[0]["state"] = product.broken

        await self.start(product)

        self.assertIsNone(self.reeve.states["f-sensor1"].get("temperature"))


def state(wanted: str) -> Mapping[str, Any]:
    return {"cover.state": {"kind": "Enum", "tokenValue": wanted}}
