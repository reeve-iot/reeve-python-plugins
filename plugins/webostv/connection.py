"""How a webOS TV is reached and paired, with failures that people understand.

The library logs each message of a TV at the level Debug, and the address of the connection for the buttons of the
remote control with them, so its log starts at Info here. Its texts can hold a message of the TV as well and are in no
message of a pairing.
"""

import asyncio
import logging

import aiohttp
from aiowebostv import WebOsClient, WebOsTvConnectionError, WebOsTvPairError
from reeve import PluginError

PAIRING_SECONDS = 170
"""The library waits 130 seconds for the answer to the question on the screen, after which the TV took it back."""
UNCOLLECTED_SECONDS = 60
"""How long the result of a pairing is kept for a flow that does not ask for it any more."""

logging.getLogger("aiowebostv").setLevel(logging.INFO)


def absence(host: str, error: WebOsTvConnectionError) -> str:
    """Why there is no connection to a TV."""
    if isinstance(error.__cause__, aiohttp.ClientConnectionError | TimeoutError):
        return f"The TV at {host} does not answer."
    return f"The device at {host} does not answer like an LG webOS TV that is ready."


async def pair(host: str) -> dict[str, str]:
    """Lets the TV ask on its screen, and gives the configuration that belongs to the TV once somebody has accepted."""
    client = WebOsClient(host)
    try:
        async with asyncio.timeout(PAIRING_SECONDS):
            await client.connect()
        return {
            "clientKey": client.client_key or "",
            "deviceId": client.tv_info.hello["deviceUUID"],
            "name": " ".join(["LG webOS TV", client.tv_info.system.get("modelName", "")]).strip(),
            "mac": ",".join(client.mac_addresses.values()),
        }
    except WebOsTvPairError:
        raise PluginError(f"The TV at {host} was not told to accept Reeve. Try again and accept it.") from None
    except WebOsTvConnectionError as error:
        raise PluginError(f"{absence(host, error)} It has to be on.") from None
    except TimeoutError:
        raise PluginError(f"The TV at {host} did not finish the pairing.") from None
    finally:
        await client.disconnect()


class Pairings:
    """The pairings that go on between the steps of a flow, by the id of the flow.

    A step has to answer at once, and somebody needs up to two minutes to accept on the TV.
    """

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[dict[str, str]]] = {}

    def result(self, flow: str, host: str) -> dict[str, str] | None:
        """What `pair` gave or raised, and `None` while the TV still asks. The first call for a flow starts it."""
        task = self._tasks.get(flow)
        if task is None:
            task = self._tasks[flow] = asyncio.create_task(pair(host))
            task.add_done_callback(lambda done: self._keep_for_a_while(flow, done))
        if not task.done():
            return None
        del self._tasks[flow]
        return task.result()

    async def stop(self, flow: str) -> None:
        """Closes the connection, so that the TV takes its question back."""
        task = self._tasks.pop(flow, None)
        if task is not None:
            task.cancel()
            await asyncio.wait([task])

    def _keep_for_a_while(self, flow: str, task: asyncio.Task[dict[str, str]]) -> None:
        if not task.cancelled():
            task.exception()
            task.get_loop().call_later(UNCOLLECTED_SECONDS, self._forget, flow, task)

    def _forget(self, flow: str, task: asyncio.Task[dict[str, str]]) -> None:
        if self._tasks.get(flow) is task:
            del self._tasks[flow]
