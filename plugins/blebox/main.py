import asyncio
import logging

import aiohttp
from blebox_uniapi.box import Box
from blebox_uniapi.error import Error, UnauthorizedRequest
from blebox_uniapi.session import ApiHost

import devices
import reeve

POLL_SECONDS = 5
TIMEOUT_SECONDS = 10

_log = logging.getLogger("blebox")


class BleBox(reeve.Plugin):
    session = None
    polling = None
    box = None
    devices = ()
    trouble = None

    async def start(self):
        settings = self.configuration
        host, port = settings["host"], int(settings.get("port") or 80)
        headers = {}
        if settings.get("username") and settings.get("password"):
            headers["Authorization"] = aiohttp.encode_basic_auth(settings["username"], settings["password"])
        self.session = aiohttp.ClientSession(headers=headers)
        try:
            await self._connect(host, port)
        except BaseException:
            await self.session.close()
            raise
        self.polling = asyncio.create_task(self._poll())

    async def _connect(self, host, port):
        try:
            self.box = await Box.async_from_host(
                ApiHost(host, port, TIMEOUT_SECONDS, self.session, asyncio.get_running_loop())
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

    async def stop(self):
        if self.polling is not None:
            self.polling.cancel()
            await asyncio.gather(self.polling, return_exceptions=True)
        if self.session is not None:
            await self.session.close()

    async def call(self, host, operation, request):
        match operation:
            case "health.get":
                if self.trouble is not None:
                    return {"status": "Degraded", "message": self.trouble}
                return {"status": "Healthy", "message": f"{self.box.name}, {len(self.devices)} devices"}
            case "input.resync":
                await self._describe()
                await self._report()
            case "input.command":
                await self._command(request["sourceId"], request["command"]["values"])
            case _:
                return await super().call(host, operation, request)

    async def _command(self, source_id, values):
        device = next((device for device in self.devices if device.source_id == source_id), None)
        if device is None:
            raise reeve.PluginError("the device is not known", "INVALID_OPERATION")
        wanted = {value["key"]: _value(value) for value in values}
        try:
            await device.command(wanted)
        except devices.Unsupported as error:
            raise reeve.PluginError(str(error), "NOT_SUPPORTED") from error
        except (Error, ValueError) as error:
            raise reeve.PluginError(f"{device.name} did not take the command: {error}") from error
        finally:
            await self._refresh()

    async def _poll(self):
        while True:
            await asyncio.sleep(POLL_SECONDS)
            try:
                await self._refresh()
            except reeve.HostError as error:
                _log.warning("Reeve did not take a report: %s", error)

    async def _refresh(self):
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

    async def _describe(self):
        for device in self.devices:
            await self.host.call("device.discovered", {"device": device.described()})

    async def _report(self):
        for device in self.devices:
            await self.host.call("device.state", {"sourceId": device.source_id, "state": device.state()})

    async def _available(self, online):
        for device in self.devices:
            await self.host.call("device.availability", {"sourceId": device.source_id, "online": online})


def _value(value):
    return next(value[member] for member in ("boolValue", "numberValue", "tokenValue") if value.get(member) is not None)


if __name__ == "__main__":
    reeve.run("blebox", BleBox, ["health.get", "input.command", "input.resync"])
