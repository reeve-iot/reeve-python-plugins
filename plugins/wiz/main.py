import asyncio
import contextvars
from typing import ClassVar

import reeve
from pywizlight.bulb import PORT, PilotParser, wizlight
from pywizlight.discovery import find_wizlights
from pywizlight.exceptions import WizLightConnectionError, WizLightError, WizLightTimeOutError
from pywizlight.models import DiscoveredBulb
from pywizlight.push_manager import PushManager
from reeve.polling import PollingPlugin
from reeve.records import DiscoveryScanResponse, Empty, InputCommandRequest, NativePluginFacts

import devices

BROADCAST = "255.255.255.255"
SCAN_SECONDS = 5


class Wiz(PollingPlugin):
    facts: ClassVar[NativePluginFacts] = {"discoveryProviderType": "wiz"}
    scan: ClassVar[asyncio.Task[list[DiscoveredBulb]] | None] = None
    interval = 15
    bulb: wizlight
    occupancy: devices.Occupancy

    async def connect(self) -> None:
        host, key = self.configuration["host"], self.configuration["signingKey"]
        try:
            bytes.fromhex(key or "")
        except ValueError as error:
            raise reeve.PluginError("The signing key is not a hexadecimal number.") from error
        self.bulb = wizlight(host, PORT, signing_key=key)
        self.resources.push_async_callback(self.bulb.async_close)
        try:
            self.devices = await devices.of(self.bulb)
        except (WizLightConnectionError, WizLightTimeOutError, OSError) as error:
            raise reeve.PluginError(
                f"The WiZ device at {host} cannot be reached: {_reason(error)}. "
                "A light answers only while its wall switch is on."
            ) from error
        except (WizLightError, KeyError, TypeError, ValueError) as error:
            raise reeve.PluginError(f"The device at {host} does not answer like a WiZ device.") from error
        self.occupancy = devices.Occupancy(self.bulb)
        self._context = contextvars.copy_context()
        self._updates: set[asyncio.Task[None]] = set()
        await self.bulb.start_push(self._pushed)

    async def refresh(self) -> None:
        try:
            await self.bulb.updateState()
            for device in self.devices:
                if isinstance(device, devices.Outlet):
                    await device.measure()
        except WizLightError as error:
            raise reeve.PluginError(f"{devices.name_of(self.bulb)} cannot be reached: {_reason(error)}") from error
        if self.occupancy.look() and self.occupancy not in self.devices:
            self.devices = [*self.devices, self.occupancy]

    async def input_command(self, host: reeve.Host, request: InputCommandRequest, /) -> None:
        try:
            await super().input_command(host, request)
        except WizLightError as error:
            raise reeve.PluginError(
                f"{devices.name_of(self.bulb)} did not take the command: {_reason(error)}"
            ) from error

    async def discovery_scan(self, host: reeve.Host, request: Empty, /) -> DiscoveryScanResponse:
        if Wiz.scan is None or Wiz.scan.done():
            Wiz.scan = asyncio.create_task(find_wizlights(SCAN_SECONDS, BROADCAST))
        found = await asyncio.shield(Wiz.scan)
        in_use = PushManager.get().subscriptions
        return {"candidates": [devices.candidate(bulb) for bulb in found if bulb.mac_address not in in_use]}

    def _pushed(self, states: list[PilotParser | None]) -> None:
        update = asyncio.create_task(self.update(), context=self._context)
        self._updates.add(update)
        update.add_done_callback(self._updates.discard)


def _reason(error: Exception) -> str:
    """The library gives the failure of a request without an answer no text."""
    return str(error) or "it does not answer"


if __name__ == "__main__":
    reeve.run(Wiz)
