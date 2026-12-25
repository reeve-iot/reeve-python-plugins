import unittest

import reeve
from reeve.testing import Harness, Instance

import simulator
from main import Wled

LAMP = "aabbccddeeff"


class WledTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(Wled, "reeve-plugin.json"))
        self.controller = simulator.Controller()

    async def start(self, address: str = "port-{}") -> Instance:
        await self.controller.listen()
        self.addAsyncCleanup(self.controller.close)
        instance = self.reeve.create(host=address.format(self.controller.port))
        await instance.start()
        return instance

    async def until_pushed(self) -> None:
        """Waits for the WebSocket and for a change that came over it."""
        await self.controller.connected.wait()
        transition = self.controller.state["transition"] + 1
        await self.controller.change(transition=transition)
        await self.reeve.until(lambda: self.reeve.states[LAMP]["transition"] == transition / 10)

    async def poll_until_connected(self) -> None:
        while not self.controller.connected.is_set():
            await self.reeve.advance(10)
        await self.until_pushed()

    async def test_a_change_at_the_device_is_pushed_without_a_poll(self) -> None:
        await self.start()
        await self.until_pushed()
        asked = list(self.controller.requests)

        await self.controller.change(bri=51)
        await self.reeve.until(lambda: self.reeve.states[LAMP]["brightness"] == 20)

        self.assertEqual(self.controller.requests, asked)

    async def test_a_device_with_a_websocket_is_not_polled(self) -> None:
        await self.start()
        await self.until_pushed()
        asked = list(self.controller.requests)

        await self.reeve.advance(60)

        self.assertEqual(self.controller.requests, asked)

    async def test_a_lost_websocket_comes_back(self) -> None:
        await self.start()
        await self.until_pushed()
        await self.controller.drop()

        await self.poll_until_connected()
        asked = list(self.controller.requests)
        await self.controller.change(bri=51)
        await self.reeve.until(lambda: self.reeve.states[LAMP]["brightness"] == 20)

        self.assertEqual(self.controller.requests, asked)
        self.assertNotIn({"sourceId": LAMP, "online": False}, self.reeve.asked("device.availability"))

    async def test_a_device_that_refuses_the_websocket_is_polled(self) -> None:
        self.controller.refuses_websocket = True
        await self.start()

        await self.controller.change(bri=51)
        await self.reeve.advance(10)

        self.assertEqual(self.reeve.states[LAMP]["brightness"], 20)

    async def test_a_device_without_a_websocket_is_polled(self) -> None:
        self.controller.has_websocket = False
        await self.start()

        await self.controller.change(bri=51)
        await self.reeve.advance(10)

        self.assertEqual(self.reeve.states[LAMP]["brightness"], 20)
        self.assertNotIn("/ws", self.controller.requests)

    async def test_a_device_that_is_away_is_offline_until_it_returns(self) -> None:
        lamp = await self.start()
        await self.until_pushed()

        await self.controller.close()
        await self.reeve.until(lambda: not self.reeve.online[LAMP])
        health = await lamp.call("health.get")
        with self.assertRaisesRegex(reeve.PluginError, "Desk did not take the command"):
            await lamp.command(LAMP, {"light.isOn": False})
        await self.controller.listen()
        await self.poll_until_connected()

        self.assertEqual(health["status"], "Degraded")
        self.assertIn(f"port-{self.controller.port} does not answer", health["message"])
        self.assertTrue(self.reeve.online[LAMP])
        self.assertEqual((await lamp.call("health.get"))["status"], "Healthy")

    async def test_a_message_that_is_no_state_ends_the_websocket_and_not_the_plugin(self) -> None:
        await self.start()
        await self.until_pushed()

        await self.controller.send_text("{")
        await self.poll_until_connected()
        await self.controller.change(bri=51)
        await self.reeve.until(lambda: self.reeve.states[LAMP]["brightness"] == 20)

    async def test_an_instance_stops_while_a_websocket_is_open(self) -> None:
        lamp = await self.start()
        await self.until_pushed()

        await lamp.stop()
        reported = len(self.reeve.asked("device.state"))
        await self.controller.change(bri=51)

        self.assertEqual(len(self.reeve.asked("device.state")), reported)

    async def test_the_address_can_be_the_one_of_the_page_of_the_device(self) -> None:
        await self.start("http://port-{}/")

        self.assertEqual(self.reeve.devices[LAMP]["friendlyName"], "Desk")

    async def test_nothing_at_the_address_fails_the_start(self) -> None:
        await self.controller.listen()
        await self.controller.close()

        with self.assertRaisesRegex(reeve.PluginError, "The WLED device at port-.* does not answer\\."):
            await self.reeve.create(host=f"port-{self.controller.port}").start()

    async def test_a_device_of_another_maker_fails_the_start(self) -> None:
        for answer in ({"slots": 2}, [1, 2], "toast", None):
            with self.subTest(answer=answer):
                self.controller = simulator.Toaster(answer)

                with self.assertRaisesRegex(reeve.PluginError, "does not answer like a WLED device"):
                    await self.start()

    async def test_a_version_that_the_library_does_not_support_fails_the_start(self) -> None:
        self.controller = simulator.Controller(version="0.13.3")

        with self.assertRaisesRegex(reeve.PluginError, "Unsupported firmware version 0.13.3"):
            await self.start()
