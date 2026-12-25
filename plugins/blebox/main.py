import asyncio

import aiohttp
import reeve
from blebox_uniapi.box import Box
from blebox_uniapi.error import ConnectionError as NoAnswer
from blebox_uniapi.error import Error, UnauthorizedRequest
from blebox_uniapi.session import ApiHost
from reeve.polling import PollingPlugin

import devices

TIMEOUT_SECONDS = 10


class BleBox(PollingPlugin):
    interval = 5
    command_errors = Error
    box: Box

    async def connect(self) -> None:
        settings = self.configuration
        host, port = settings["host"], settings["port"] or 80
        headers = {}
        if settings["username"] and settings["password"]:
            headers["Authorization"] = aiohttp.encode_basic_auth(settings["username"], settings["password"])
        session = await self.resources.enter_async_context(aiohttp.ClientSession(headers=headers))
        try:
            self.box = await Box.async_from_host(
                ApiHost(host, port, TIMEOUT_SECONDS, session, asyncio.get_running_loop())
            )
        except UnauthorizedRequest as error:
            raise reeve.PluginError(f"The BleBox device at {host} refused the user name or the password.") from error
        except NoAnswer as error:
            raise reeve.PluginError(f"No BleBox device answers at {host}.") from error
        except Error as error:
            raise reeve.PluginError(f"The BleBox device at {host} cannot be used: {error}") from error
        except (KeyError, TypeError, ValueError) as error:
            raise reeve.PluginError(f"The device at {host} does not answer like a BleBox device.") from error
        self.devices = devices.of(self.box)

    async def refresh(self) -> None:
        try:
            await self.box.async_update_data()
        except NoAnswer as error:
            raise reeve.PluginError(f"{self.box.name} does not answer.") from error
        except Error as error:
            raise reeve.PluginError(f"{self.box.name} cannot be read: {error}") from error


if __name__ == "__main__":
    reeve.run(BleBox)
