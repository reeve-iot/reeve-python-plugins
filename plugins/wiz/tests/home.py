import unittest
from unittest import mock

import pywizlight.discovery
from reeve.testing import Harness, Instance

import main
import simulator


class Home(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(main.Wiz, "reeve-plugin.json"))
        self.addresses = (f"127.0.0.{number}" for number in range(1, 255))
        self.port = 0

    async def listen(self, device: simulator.Device) -> str:
        """Every device has an address of its own, and all of them the same port, as in a home."""
        address = next(self.addresses)
        self.port = await device.listen(address, self.port)
        self.addCleanup(device.close)
        self.enterContext(mock.patch.object(main, "PORT", self.port))
        self.enterContext(mock.patch.object(pywizlight.discovery, "PORT", self.port))
        return address

    async def start(self, device: simulator.Device, signing_key: str | None = None) -> Instance:
        instance = self.reeve.create(host=await self.listen(device), signingKey=signing_key)
        await instance.start()
        return instance
