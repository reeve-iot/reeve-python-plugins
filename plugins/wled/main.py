import asyncio
import logging
from collections.abc import Coroutine
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import reeve
from reeve.polling import PollingPlugin
from reeve.records import InputCommandRequest
from wled import WLED, Device, WLEDConnectionError, WLEDError, WLEDUnsupportedVersionError

import devices

_log = logging.getLogger(__name__)


class Wled(PollingPlugin):
    """One controller. It reports each change over its WebSocket, and it is polled while there is none."""

    interval = 10
    wled: WLED
    controller: Device

    async def connect(self) -> None:
        address: str = self.configuration["host"].strip()
        self.address = urlsplit(address).hostname or address
        session = await self.resources.enter_async_context(aiohttp.ClientSession())
        self.wled = await self.resources.enter_async_context(WLED(self.address, session=session))
        self._tasks: set[asyncio.Task[None]] = set()
        self._listener: asyncio.Task[None] | None = None
        self.resources.push_async_callback(self._cancel_tasks)

    async def refresh(self) -> None:
        if not self.wled.connected:
            self.controller = await self._ask()
            if self.controller.info.websocket is not None and (self._listener is None or self._listener.done()):
                self._listener = self._run(self._listen())
        self.devices = devices.of(self.wled, self.controller)

    async def input_command(self, host: reeve.Host, request: InputCommandRequest, /) -> None:
        try:
            await super().input_command(host, request)
        except WLEDError as error:
            raise reeve.PluginError(f"{self.controller.info.name} did not take the command: {error}") from error

    async def _ask(self) -> Device:
        try:
            return await self.wled.update()
        except WLEDUnsupportedVersionError as error:
            raise reeve.PluginError(str(error)) from error
        except WLEDConnectionError as error:
            raise reeve.PluginError(f"The WLED device at {self.address} does not answer.") from error
        except (WLEDError, AttributeError, LookupError, TypeError, ValueError) as error:
            raise reeve.PluginError(f"The device at {self.address} does not answer like a WLED device.") from error

    async def _listen(self) -> None:
        """Reports what the controller pushes until the connection is lost. The next poll connects again."""
        try:
            await self.wled.connect()
            await self.wled.listen(self._pushed)
        except Exception as error:
            _log.info("No WebSocket to %s, it is polled: %s", self.address, error)
        await self.wled.disconnect()
        await self.update()

    def _pushed(self, controller: Device) -> None:
        self.devices = devices.of(self.wled, controller)
        self._run(self.report())

    def _run(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _cancel_tasks(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


if __name__ == "__main__":
    reeve.run(Wled)
