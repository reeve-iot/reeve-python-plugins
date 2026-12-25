import unittest

import reeve
from reeve.testing import Harness

import simulator
from main import BleBox


class BleBoxTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(BleBox, "reeve-plugin.json"))
        self.product = simulator.DimmerBox("Dimmer", "c", login="user:secret")
        await self.product.listen()
        self.addAsyncCleanup(self.product.close)

    async def start(self, password: str = "secret") -> None:
        self.box = self.reeve.create(host="127.0.0.1", port=self.product.port, username="user", password=password)
        await self.box.start()

    async def test_a_wrong_password_fails_the_start(self) -> None:
        with self.assertRaisesRegex(reeve.PluginError, "refused the user name or the password"):
            await self.start("wrong")

    async def test_nothing_at_the_address_fails_the_start(self) -> None:
        await self.product.close()

        with self.assertRaisesRegex(reeve.PluginError, r"^No BleBox device answers at 127\.0\.0\.1\.$"):
            await self.start()

    async def test_a_device_of_another_maker_fails_the_start(self) -> None:
        self.product.type = "toaster"

        with self.assertRaisesRegex(reeve.PluginError, "toaster is not a supported type"):
            await self.start()

    async def test_a_change_at_the_device_is_reported_after_five_seconds(self) -> None:
        await self.start()
        self.product.brightness = 255

        await self.reeve.advance(5)

        self.assertEqual(self.reeve.states["c-light1"]["brightness"], 100)

    async def test_a_device_that_is_away_is_offline_until_it_returns(self) -> None:
        await self.start()
        await self.product.close()

        await self.reeve.advance(5)
        away, health = self.reeve.online["c-light1"], await self.box.call("health.get")
        await self.product.listen()
        await self.reeve.advance(5)

        self.assertFalse(away)
        self.assertEqual(health["status"], "Degraded")
        self.assertEqual(health["message"], "Dimmer does not answer.")
        self.assertTrue(self.reeve.online["c-light1"])
        self.assertEqual((await self.box.call("health.get"))["status"], "Healthy")
