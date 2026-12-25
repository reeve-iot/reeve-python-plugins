"""The WebSocket to a Shelly device, with failures that people understand.

The library logs every message at the level Debug. The messages to a protected device hold the answer to its challenge,
from which a weak password can be guessed, so that log starts above it.
"""

import asyncio
import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any, cast

import aiohttp
from aioshelly.common import ConnectionOptions, get_info, is_firmware_supported
from aioshelly.const import RPC_GENERATIONS
from aioshelly.exceptions import DeviceConnectionError, InvalidAuthError, InvalidHostError
from aioshelly.rpc_device import RpcDevice, RpcUpdateType
from reeve import PluginError
from yarl import URL

OPEN_SECONDS = 25
USER = "admin"

logging.getLogger("aioshelly.rpc_device.wsrpc").setLevel(logging.INFO)

type Listener = Callable[[RpcDevice, RpcUpdateType], None]


class LoginRefused(PluginError):
    """The device wants a password, or another one."""


async def find(session: aiohttp.ClientSession, address: str) -> dict[str, Any]:
    """What the device at the address says about itself. Fails when the plugin does not work with it."""
    with _explaining(address):
        url = _url(address)
        info = await get_info(session, url.host or "", port=url.port or 0, verify_ssl=True)
        generation, name = info.get("gen", 1), info.get("name") or info.get("id") or info["mac"]
        if generation not in RPC_GENERATIONS:
            raise PluginError(
                f"The Shelly device at {address} is of generation {generation}. "
                "This plugin works with the generations 2, 3 and 4."
            )
        if not is_firmware_supported(generation, info["model"], info["fw_id"]):
            raise PluginError(
                f"This plugin does not work with {name}, a {info['model']} with the firmware {info['ver']}. "
                "Update the firmware and try again."
            )
        return info


async def connect(
    session: aiohttp.ClientSession, address: str, password: str | None, listener: Listener | None = None
) -> RpcDevice:
    """Opens the WebSocket and gets the configuration and the state, which `listener` hears the changes of."""
    try:
        async with asyncio.timeout(OPEN_SECONDS):
            await find(session, address)
            with _explaining(address):
                url = _url(address)
                options = ConnectionOptions(
                    url.host, USER if password else None, password or None, port=url.port or 0, verify_ssl=True
                )
                device = await RpcDevice.create(session, None, options)
                try:
                    if listener is not None:
                        cast("Any", device).subscribe_updates(listener)
                    await device.initialize()
                    if device.status["sys"].get("wakeup_period"):
                        raise PluginError(
                            f"{device.name} runs on a battery and sleeps most of the time. Such a device calls Reeve "
                            "when it wakes up, which this plugin cannot receive."
                        )
                except BaseException:
                    await device.shutdown()
                    raise
                return device
    except TimeoutError:
        raise _no_answer(address) from None
    except InvalidAuthError:
        wish = "does not accept the password" if password else "wants a password"
        raise LoginRefused(f"The Shelly device at {address} {wish}.") from None


@contextmanager
def _explaining(address: str) -> Generator[None]:
    try:
        yield
    except DeviceConnectionError as error:
        if isinstance(error.__cause__, aiohttp.ClientResponseError):
            raise _no_shelly(address) from error
        raise _no_answer(address) from error
    except (InvalidHostError, AttributeError, LookupError, TypeError, ValueError) as error:
        raise _no_shelly(address) from error


def _url(address: str) -> URL:
    return URL(address if "://" in address else f"http://{address}")


def _no_answer(address: str) -> PluginError:
    return PluginError(
        f"No Shelly device answers at {address}. One that runs on a battery and sleeps does not work with this plugin."
    )


def _no_shelly(address: str) -> PluginError:
    return PluginError(f"The device at {address} does not answer like a Shelly device.")
