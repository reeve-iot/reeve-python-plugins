"""What a HomeWizard device is asked, with failures that people understand.

The library logs each answer of a device at the level Debug, the one that has the token too, so its log starts at Info
here. Texts of the library can hold an answer as well and are in no message.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import aiohttp
from homewizard_energy import HomeWizardEnergy, HomeWizardEnergyV1, HomeWizardEnergyV2
from homewizard_energy.errors import DisabledError, HomeWizardEnergyException, RequestError, UnauthorizedError
from reeve import PluginError

REQUEST_SECONDS = 5
TIMEOUT_SECONDS = 10

PRESS_THE_BUTTON = "Press the button on the device. The pairing goes on by itself after that."

logging.getLogger("homewizard_energy").setLevel(logging.INFO)


class TokenRefused(PluginError):
    """The device does not accept the token, or no token is there."""


def client(host: str, token: str | None, session: aiohttp.ClientSession) -> HomeWizardEnergy:
    """A device with a token has API v2, over HTTPS with a certificate of HomeWizard, and one without has API v1."""
    if token:
        return HomeWizardEnergyV2(host, token=token, clientsession=session, timeout=REQUEST_SECONDS)
    return HomeWizardEnergyV1(host, clientsession=session, timeout=REQUEST_SECONDS)


@asynccontextmanager
async def asking(host: str) -> AsyncGenerator[None]:
    """Puts a time limit on what is asked and makes a `PluginError` of what the library raises."""
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            yield
    except UnauthorizedError:
        raise TokenRefused(f"The HomeWizard device at {host} does not accept its token any more.") from None
    except DisabledError:
        raise PluginError(
            f"The local API of the HomeWizard device at {host} is off. Turn it on in the settings of the device in the "
            "HomeWizard Energy app."
        ) from None
    except (RequestError, TimeoutError) as error:
        if isinstance(error.__cause__, aiohttp.ClientConnectorCertificateError):
            raise PluginError(f"The device at {host} has no certificate of HomeWizard, so it gets no token.") from None
        raise PluginError(f"The HomeWizard device at {host} does not answer.") from None
    except HomeWizardEnergyException, LookupError, ValueError:
        raise PluginError(f"The device at {host} does not answer like a HomeWizard device.") from None


async def check(host: str) -> None:
    """Fails when there is no device with API v1 at the address."""
    async with aiohttp.ClientSession() as session, asking(host):
        await client(host, None, session).device()


async def pair(host: str, name: str) -> str:
    """A new token, which the device gives for a short time after its button was pressed. Fails before that."""
    async with aiohttp.ClientSession() as session, asking(host):
        try:
            return await HomeWizardEnergyV2(host, clientsession=session, timeout=REQUEST_SECONDS).get_token(name)
        except DisabledError:
            raise PluginError(PRESS_THE_BUTTON) from None
