import unittest

import reeve

import simulator
from main import BleBox


class Reeve:
    def __init__(self):
        self.asked = []

    async def ask(self, operation, request):
        self.asked.append((operation, request))

    def states(self):
        return [request["state"] for operation, request in self.asked if operation == "device.state"]


class BleBoxTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reeve = Reeve()
        self.host = reeve.Host(self.reeve.ask)
        self.product = simulator.DimmerBox("Dimmer", "c", login="user:secret")
        await self.product.listen()
        self.addAsyncCleanup(self.product.close)

    def plugin(self, password="secret"):
        plugin = BleBox(
            self.host, {"host": "127.0.0.1", "port": self.product.port, "username": "user", "password": password}
        )
        self.addAsyncCleanup(plugin.stop)
        return plugin

    async def test_it_describes_the_device_and_carries_out_a_command(self):
        plugin = self.plugin()
        before = await plugin.health_get(self.host, {})

        await plugin.start()
        await plugin.input_command(
            self.host,
            {
                "sourceId": "c-light1",
                "command": {
                    "deviceType": "Light",
                    "values": [{"key": "light.brightness", "kind": "Number", "numberValue": 40}],
                },
            },
        )

        self.assertEqual(before["status"], "Unknown")
        self.assertEqual((await plugin.health_get(self.host, {}))["status"], "Healthy")
        self.assertEqual(self.reeve.asked[0][0], "device.discovered")
        self.assertEqual([state["brightness"] for state in self.reeve.states()], [0, 40])

    async def test_a_wrong_password_fails_the_start(self):
        with self.assertRaisesRegex(reeve.PluginError, "refused the user name or the password"):
            await self.plugin("wrong").start()
