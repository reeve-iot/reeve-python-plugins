"""How an Android TV is reached and paired, with failures that people understand.

At the level Debug the library logs each message and a code that somebody mistyped, so its log starts at Info here.
"""

import asyncio
import logging
import os
import ssl
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from typing import NamedTuple

from androidtvremote2 import AndroidTVRemote, CannotConnect, ConnectionClosed, InvalidAuth
from androidtvremote2.certificate_generator import generate_selfsigned_cert
from reeve import PluginError

CLIENT_NAME = "Reeve"
"""What the TV calls this side of the connection."""
START_SECONDS = 15
"""How long a TV has to show the code. The library waits up to 10 seconds for each answer."""
CODE_SECONDS = 300
"""How long a TV shows the code when nobody enters it."""

logging.getLogger("androidtvremote2").setLevel(logging.INFO)


class CodeWrong(PluginError):
    """The TV shows another code."""


class CodeGone(PluginError):
    """The TV does not show the code any more, so there has to be a new one."""


@contextmanager
def in_memory(credentials: str) -> Generator[str]:
    """A path of the certificate and the key for as long as the block runs, without a file on a disk.

    The library takes paths only. This one leads to memory of the process.
    """
    with open(os.memfd_create("credentials"), "w", encoding="ascii") as file:
        file.write(credentials)
        file.flush()
        yield f"/proc/self/fd/{file.fileno()}"


def absence(host: str, error: Exception) -> str:
    """Why there is no connection to a TV."""
    if isinstance(error, TimeoutError) or (
        isinstance(error, CannotConnect) and not isinstance(error.__cause__, ssl.SSLError)
    ):
        return f"The TV at {host} does not answer."
    return f"The device at {host} does not answer like an Android TV that is ready."


def is_refusal(error: Exception) -> bool:
    """Whether a TV answered that it does not know the certificate. Anything else can be a device that is no TV."""
    cause = error.__cause__
    return isinstance(cause, ssl.SSLError) and "ALERT" in (cause.reason or "")


class Paired(NamedTuple):
    credentials: str
    device_id: str
    name: str


class Pairing:
    """A TV that shows a code.

    The code belongs to one connection, which has to stay open until somebody has entered it. So the steps of a flow
    find it here by the id of the flow. One that is not here, because the plugin was started again in between, is begun
    again, and the TV shows another code.
    """

    def __init__(self, host: str) -> None:
        self.host = host
        self._open = ExitStack[bool | None]()

    @classmethod
    async def begin(cls, flow_id: str, host: str, device_id: str | None = None) -> None:
        """Lets the TV show a code. With `device_id` it has to be that TV."""
        cls.end(flow_id)
        pairing = cls(host)
        try:
            async with asyncio.timeout(START_SECONDS):
                await pairing._start(device_id)
        except (CannotConnect, ConnectionClosed, TimeoutError, ValueError) as error:
            pairing._open.close()
            raise PluginError(f"{absence(host, error)} It has to be on.") from None
        except BaseException:
            pairing._open.close()
            raise
        _begun[flow_id] = pairing
        timer = asyncio.get_running_loop().call_later(CODE_SECONDS, cls.end, flow_id)
        pairing._open.callback(timer.cancel)

    @classmethod
    async def finish(cls, flow_id: str, code: str) -> Paired:
        """Ends the pairing with the code that somebody read from the TV."""
        pairing = _begun.get(flow_id)
        if pairing is None:
            raise CodeGone("The TV does not show that code any more.")
        try:
            await pairing.remote.async_finish_pairing(code)
        except InvalidAuth:
            raise CodeWrong("The TV shows another code. It has six characters, 0 to 9 and A to F.") from None
        except ConnectionClosed:
            cls.end(flow_id)
            raise CodeGone("The TV ended the pairing.") from None
        cls.end(flow_id)
        return pairing.paired

    @classmethod
    def end(cls, flow_id: str) -> None:
        """Closes the connection, which takes the code from the screen."""
        if (pairing := _begun.pop(flow_id, None)) is not None:
            pairing._open.close()

    async def _start(self, device_id: str | None) -> None:
        certificate, key = await asyncio.to_thread(generate_selfsigned_cert, CLIENT_NAME)
        credentials = (certificate + key).decode("ascii")
        path = self._open.enter_context(in_memory(credentials))
        self.remote = AndroidTVRemote(CLIENT_NAME, path, path, self.host)
        self._open.callback(self.remote.disconnect)
        name, mac = await self.remote.async_get_name_and_mac()
        self.paired = Paired(credentials, mac.lower(), name or "Android TV")
        if device_id not in (None, self.paired.device_id):
            raise PluginError(f"Another TV has the address {self.host} now. Correct the address of this one first.")
        await self.remote.async_start_pairing()


_begun: dict[str, Pairing] = {}
