import asyncio
import sys
import unittest
from pathlib import Path

import aiohttp
from blebox_uniapi.box import Box
from blebox_uniapi.session import ApiHost

sys.path.insert(0, str(Path(__file__).parents[1]))
import devices
import simulator


async def drive(product, *commands):
    """The states of the devices of a simulated product, after its start and after each command, and its requests."""
    await product.listen()
    async with aiohttp.ClientSession() as session:
        box = await Box.async_from_host(ApiHost("127.0.0.1", product.port, 5, session, asyncio.get_running_loop()))
        await box.async_update_data()
        found = devices.of(box)
        product.requests.clear()
        states = [[device.state() for device in found]]
        for command in commands:
            await found[0].command(command)
            await box.async_update_data()
            states.append([device.state() for device in found])
    await product.close()
    return states, [request for request in product.requests if "state" not in request]


class LibraryTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_tilting_shutter(self):
        states, requests = await drive(
            simulator.ShutterBox("Blind", "a"),
            {"cover.state": "open"}, {"cover.position": 30}, {"cover.tiltPercent": 75}, {"cover.state": "stop"})

        self.assertEqual([(state["position"], state["state"], state["tiltPercent"]) for [state] in states],
                         [(0, "close", 0), (100, "opening", 0), (30, "closing", 0), (30, "closing", 75), (30, "open", 75)])
        self.assertEqual(requests, ["GET /s/u", "GET /s/p/70", "GET /s/t/25", "GET /s/s"])

    async def test_a_double_relay_with_its_meter(self):
        states, requests = await drive(simulator.SwitchBoxD("Lamps", "b"), {"switch.channels[0].isOn": True})

        self.assertEqual([[channel["isOn"] for channel in switch["channels"]] for switch, _ in states], [[False, True], [True, True]])
        self.assertEqual((states[0][1]["power"], states[0][1]["energy"]), (40, 137))
        self.assertEqual(requests, ["GET /s/0/1"])

    async def test_a_dimmer(self):
        states, _ = await drive(simulator.DimmerBox("Dimmer", "c"), {"light.isOn": True}, {"light.brightness": 40}, {"light.isOn": False})

        self.assertEqual([(state["isOn"], state["brightness"]) for [state] in states], [(False, 0), (True, 100), (True, 40), (False, 0)])

    async def test_a_colour_light_keeps_its_colour_at_another_brightness(self):
        product = simulator.LightBox("Strip", "d")

        states, _ = await drive(product, {"light.brightness": 50})

        self.assertEqual(states[-1][0]["brightness"], 50)
        self.assertEqual(product.color, "00804000")

    async def test_a_sensor_with_a_broken_probe(self):
        [[air, broken]], _ = await drive(simulator.MultiSensor("Bath", "e"))

        self.assertEqual((air["temperature"], air["humidity"], air["leakDetected"]), (21.9, 46.15, False))
        self.assertNotIn("temperature", broken)


if __name__ == "__main__":
    unittest.main()
