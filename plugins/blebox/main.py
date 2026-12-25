import asyncio
import logging
from collections.abc import Mapping, Sequence

import aiohttp
import reeve
from blebox_uniapi.box import Box
from blebox_uniapi.error import Error, UnauthorizedRequest
from blebox_uniapi.session import ApiHost
from reeve.records import DeviceCommandValue, Empty, HealthReport, InputCommandRequest

import devices

POLL_SECONDS = 5
TIMEOUT_SECONDS = 10

_log = logging.getLogger("blebox")


class BleBox(reeve.Plugin):
    box: Box
    session: aiohttp.ClientSession | None = None
    polling: asyncio.Task[None] | None = None
    devices: Sequence[devices.Device] = ()
    trouble: str | None = None

    async def start(self) -> None:
        settings = self.configuration
        host, port = settings["host"], settings["port"] or 80
        headers = {}
        if settings["username"] and settings["password"]:
            headers["Authorization"] = aiohttp.encode_basic_auth(settings["username"], settings["password"])
        self.session = aiohttp.ClientSession(headers=headers)
        try:
            await self._connect(self.session, host, port)
        except BaseException:
            await self.session.close()
            raise
        self.polling = asyncio.create_task(self._poll())

    async def _connect(self, session: aiohttp.ClientSession, host: str, port: int) -> None:
        try:
            self.box = await Box.async_from_host(
                ApiHost(host, port, TIMEOUT_SECONDS, session, asyncio.get_running_loop())
            )
            await self.box.async_update_data()
        except UnauthorizedRequest as error:
            raise reeve.PluginError(f"The BleBox device at {host} refused the user name or the password.") from error
        except Error as error:
            raise reeve.PluginError(f"The BleBox device at {host} cannot be used: {error}") from error
        except (KeyError, TypeError, ValueError) as error:
            raise reeve.PluginError(f"The device at {host} does not answer like a BleBox device.") from error
        self.devices = devices.of(self.box)
        await self._describe()
        await self._report()

    async def stop(self) -> None:
        if self.polling is not None:
            self.polling.cancel()
            await asyncio.gather(self.polling, return_exceptions=True)
        if self.session is not None:
            await self.session.close()

    async def health_get(self, host: reeve.Host, request: Empty) -> HealthReport:
        if self.polling is None:
            return {"status": "Unknown", "message": "The device was not reached yet."}
        if self.trouble is not None:
            return {"status": "Degraded", "message": self.trouble}
        return {"status": "Healthy", "message": f"{self.box.name}, {len(self.devices)} devices"}

    async def input_resync(self, host: reeve.Host, request: Empty) -> None:
        await self._describe()
        await self._report()

    async def input_command(self, host: reeve.Host, request: InputCommandRequest) -> None:
        await self._command(
            request["sourceId"], {value["key"]: _value(value) for value in request["command"]["values"]}
        )

    async def _command(self, source_id: str, wanted: Mapping[str, bool | float | str]) -> None:
        device = next((device for device in self.devices if device.source_id == source_id), None)
        if device is None:
            raise reeve.PluginError("the device is not known", "INVALID_OPERATION")
        try:
            await device.command(wanted)
        except devices.Unsupported as error:
            raise reeve.PluginError(str(error), "NOT_SUPPORTED") from error
        except (Error, ValueError) as error:
            raise reeve.PluginError(f"{device.name} did not take the command: {error}") from error
        finally:
            await self._refresh()

    async def _poll(self) -> None:
        while True:
            await asyncio.sleep(POLL_SECONDS)
            try:
                await self._refresh()
            except reeve.HostError as error:
                _log.warning("Reeve did not take a report: %s", error)

    async def _refresh(self) -> None:
        try:
            await self.box.async_update_data()
        except Error as error:
            if self.trouble is None:
                self.trouble = f"{self.box.name} does not answer: {error}"
                _log.warning(self.trouble)
                await self._available(False)
            return
        if self.trouble is not None:
            self.trouble = None
            await self._available(True)
        await self._report()

    async def _describe(self) -> None:
        for device in self.devices:
            await self.host.device_discovered({"device": device.described()})

    async def _report(self) -> None:
        for device in self.devices:
            await self.host.device_state({"sourceId": device.source_id, "state": device.state()})

    async def _available(self, online: bool) -> None:
        for device in self.devices:
            await self.host.device_availability({"sourceId": device.source_id, "online": online})


def _value(value: DeviceCommandValue) -> bool | float | str:
    match value:
        case {"boolValue": bool(wanted)} | {"numberValue": int(wanted) | float(wanted)} | {"tokenValue": str(wanted)}:
            return wanted
        case _:
            raise reeve.PluginError(f"{value['key']} has no value a BleBox device takes", "NOT_SUPPORTED")


if __name__ == "__main__":
    reeve.run(BleBox)
