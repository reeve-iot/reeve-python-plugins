"""The session on a Synology NAS, with failures that people understand.

The id of the session and the device token are secrets like the password. The library hides them in what it logs at the
level Debug except in the headers of an answer, so its log starts at Info here. The texts of its errors can hold an
address with the id of the session and are in no message.
"""

import asyncio
import logging
import ssl
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping
from contextlib import asynccontextmanager, contextmanager, suppress
from typing import Any, override
from urllib.parse import urlsplit

import aiohttp
from reeve import PluginError
from synology_dsm import SynologyDSM
from synology_dsm.const import API_AUTH
from synology_dsm.exceptions import (
    SynologyDSMAPIInsufficientPrivilegeException,
    SynologyDSMAPINoDataException,
    SynologyDSMAPINotExistsException,
    SynologyDSMException,
    SynologyDSMLoginFailedException,
    SynologyDSMNotLoggedInException,
    SynologyDSMRequestException,
)

from certificates import Certificate, accept, look, remembered_in

PORTS = {"https": 5001, "http": 5000}
DEVICE_NAME = "Reeve"

TIMEOUT_SECONDS = 25
PATIENT_SECONDS = 60
"""For a NAS that worked before. Its disks may have to start first."""
SIGN_OUT_SECONDS = 2
CONNECT_SECONDS = 15

SESSION_ENDED = (106, 107)
"""The errors for a session that has expired and for one that another login replaced."""
CODE_WANTED, CODE_WRONG = 403, 404
REFUSALS = {
    400: "does not accept the user {user} or the password.",
    401: "has disabled the user {user}.",
    402: "does not let the user {user} sign in.",
    406: "demands two-factor authentication. Set it up for the user {user} in DSM first.",
    408: "does not accept the password of the user {user} any more. Set a new one in DSM first.",
    409: "does not accept the password of the user {user} any more. Set a new one in DSM first.",
    410: "wants the user {user} to change the password. Do that in DSM first.",
}
"""The errors of a login that the next one would get too."""
BLOCKED = {
    407: "blocks the address of Reeve because of wrong logins. You find the block in DSM under Control Panel > "
    "Security > Protection.",
    411: "has locked the user {user} for a while because of wrong logins.",
}

FOREIGN = (
    SynologyDSMAPINotExistsException,
    SynologyDSMAPINoDataException,
    AttributeError,
    LookupError,
    TypeError,
    ValueError,
)
"""What the library raises for an answer that no NAS gives."""

logging.getLogger("synology_dsm").setLevel(logging.INFO)


class LoginRefused(PluginError):
    """The NAS does not accept the login, and would not accept it the next time."""


class CertificateProblem(PluginError):
    """The password goes nowhere until somebody confirms the certificate."""

    hint: str


class CertificateChanged(CertificateProblem):
    """The device has another certificate than the NAS had."""

    hint = (
        "A NAS that made a new certificate or was reset has another one. Then confirm it. Otherwise look which device "
        "has the address."
    )


class CertificateUnreadable(CertificateProblem):
    hint = "Confirm the certificate that the NAS has now."


class CodeWanted(LoginRefused):
    """The login needs a one-time code, because there is no device token or the NAS does not accept it."""


class _Library(SynologyDSM):
    async def post(self, api: str, method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        """Gives the login one name for all computers that Reeve runs on, and sends it to no other address.

        The device token goes with it. The library takes the name of the host, which is a new one for each pod.
        """
        if (api, method) == (API_AUTH, "login"):
            params = (params or {}) | {"device_name": DEVICE_NAME}
            kwargs["allow_redirects"] = False
        library: Any = super()
        return await library.post(api, method, params, **kwargs)


class _Pin(aiohttp.Fingerprint):
    """Remembers that a device had another certificate.

    When a name has several addresses, the error of the last one is all that is told, which can be that it is silent.
    """

    has_failed = False

    @override
    def check(self, transport: asyncio.Transport) -> None:
        try:
            super().check(transport)
        except aiohttp.ServerFingerprintMismatch:
            self.has_failed = True
            raise


class Nas:
    """Asks a NAS one thing at a time and signs in when it has to, but never twice with a refused login."""

    def __init__(self, configuration: Mapping[str, Any], session: aiohttp.ClientSession) -> None:
        self.scheme, self.host, self.port = _address(configuration["host"])
        self.address = f"{self.scheme}://{f'[{self.host}]' if ':' in self.host else self.host}:{self.port}"
        self.certificate: Certificate | None = None
        """The only one that is accepted, when the check is off."""
        self.pin: _Pin | None = None
        self._session = session
        self._turn = asyncio.Lock()
        self.use(configuration["username"], configuration["password"], configuration.get("deviceToken"))

    def use(self, user: str, password: str, token: str | None) -> None:
        """Goes on with another login."""
        self.user = user
        self._refusal: LoginRefused | None = None
        self.library = _Library(
            self._session,
            self.host,
            self.port,
            user,
            password,
            self.scheme == "https",
            timeout=aiohttp.ClientTimeout(total=PATIENT_SECONDS, connect=CONNECT_SECONDS),
            device_token=token or None,
        )

    async def ask[T](
        self, work: Callable[[], Awaitable[T]], *, code: str | None = None, seconds: float = TIMEOUT_SECONDS
    ) -> T:
        """Does `work`, which uses the library, with a session."""
        with self._explaining():
            async with asyncio.timeout(seconds), self._turn:
                if self.pin is not None:
                    self.pin.has_failed = False
                try:
                    return await work()
                except SynologyDSMNotLoggedInException:
                    pass
                except SynologyDSMException as error:
                    if _code_of(error) not in SESSION_ENDED:
                        raise
                    await self.library.logout()
                await self._sign_in(code)
                return await work()

    @property
    def has_other_certificate(self) -> bool:
        return self.pin is not None and self.pin.has_failed

    async def close(self) -> None:
        with suppress(SynologyDSMException, TimeoutError, *FOREIGN):
            async with asyncio.timeout(SIGN_OUT_SECONDS):
                await self.library.logout()

    async def _sign_in(self, code: str | None) -> None:
        if self._refusal is not None:
            raise self._refusal
        try:
            await self.library.login(code)
        except SynologyDSMLoginFailedException as error:
            number = _code_of(error)
            if number == CODE_WRONG:
                raise PluginError("The NAS does not accept the code. Enter a new one.") from None
            if number == CODE_WANTED:
                self._refusal = CodeWanted(f"The NAS at {self.address} wants a one-time code for the user {self.user}.")
            elif number in REFUSALS:
                self._refusal = LoginRefused(self._sentence(REFUSALS[number]))
            else:
                reason = BLOCKED.get(number, f"does not let Reeve sign in and gives the error {number}.")
                raise PluginError(self._sentence(reason)) from None
            raise self._refusal from None

    def _sentence(self, end: str) -> str:
        return f"The NAS at {self.address} {end.format(user=self.user)}"

    @contextmanager
    def _explaining(self) -> Generator[None]:
        try:
            yield
        except TimeoutError:
            if self.has_other_certificate:
                raise _changed(self.address) from None
            raise PluginError(f"The NAS at {self.address} does not answer in time.") from None
        except SynologyDSMAPIInsufficientPrivilegeException:
            raise PluginError(
                f"The user {self.user} may not read the state of the NAS at {self.address}. DSM lets only members of "
                "the group administrators do that."
            ) from None
        except SynologyDSMRequestException as error:
            if self.has_other_certificate:
                raise _changed(self.address) from None
            raise PluginError(self._absence(error.__cause__)) from None
        except FOREIGN:
            raise PluginError(self._foreign) from None
        except SynologyDSMException as error:
            raise PluginError(f"The NAS at {self.address} answers with the error {_code_of(error)}.") from None

    @property
    def _foreign(self) -> str:
        return f"The device at {self.address} does not answer like a Synology NAS."

    def _absence(self, cause: BaseException | None) -> str:
        match cause:
            case aiohttp.ClientConnectorCertificateError():
                return (
                    f"The certificate of the NAS at {self.address} was not accepted. A NAS mostly makes its "
                    "certificate itself, which no check accepts: turn the check off in the configuration to use it "
                    "anyway."
                )
            case aiohttp.ClientConnectorSSLError():
                return f"The NAS at {self.address} offers no encrypted connection there."
            case aiohttp.ClientConnectionError() | TimeoutError():
                return f"The NAS at {self.address} does not answer."
            case aiohttp.ClientError(args=[aiohttp.ClientResponse(status=status)]):
                return f"The device at {self.address} answers with the HTTP error {status}. Is it a Synology NAS?"
            case _:
                return self._foreign


@asynccontextmanager
async def opened(configuration: Mapping[str, Any]) -> AsyncGenerator[Nas]:
    """The NAS of a configuration. The end of the block ends the session on it.

    With the check of the certificate off, the NAS has to have the one that is remembered or its renewal. Without a
    remembered one it is the one that the NAS has now.
    """
    pin = None
    certificate = None
    if is_pinned(configuration):
        scheme, host, port = _address(configuration["host"])
        with _reaching(host, port):
            certificate = await asyncio.to_thread(accept, host, port, remembered(configuration))
        if certificate is None:
            raise _changed(f"{scheme}://{host}:{port}")
        pin = _Pin(bytes.fromhex(certificate.fingerprint))
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=pin or True)) as session:
        nas = Nas(configuration, session)
        nas.certificate, nas.pin = certificate, pin
        try:
            yield nas
        finally:
            await nas.close()


def is_pinned(configuration: Mapping[str, Any]) -> bool:
    """Whether the plugin itself looks after the certificate."""
    return configuration["verifyCertificate"] is False and _address(configuration["host"])[0] == "https"


def remembered(configuration: Mapping[str, Any]) -> Certificate | None:
    try:
        return remembered_in(configuration)
    except ValueError:
        raise CertificateUnreadable(
            "The saved fingerprint of the certificate of the NAS cannot be read, so the NAS gets no password."
        ) from None


async def certificate_of(entered: str) -> Certificate:
    """The certificate that the device at the address has now, whoever signed it."""
    _, host, port = _address(entered)
    with _reaching(host, port):
        return await asyncio.to_thread(look, host, port)


@contextmanager
def _reaching(host: str, port: int) -> Generator[None]:
    try:
        yield
    except ssl.SSLError:
        raise PluginError(f"The NAS at {host}:{port} offers no encrypted connection there.") from None
    except OSError:
        raise PluginError(f"The NAS at {host}:{port} does not answer.") from None


def _changed(address: str) -> CertificateChanged:
    return CertificateChanged(
        f"The device at {address} has another certificate than the NAS had, so it gets no password."
    )


def _address(entered: str) -> tuple[str, str, int]:
    text = entered.strip()
    try:
        parts = urlsplit(text if "://" in text else f"https://{text}")
        if parts.scheme in PORTS and parts.hostname:
            return parts.scheme, parts.hostname, parts.port or PORTS[parts.scheme]
    except ValueError:
        pass
    raise PluginError("The address has to be a name or an IP address, or look like http://192.0.2.20:5000.")


def _code_of(error: SynologyDSMException) -> int:
    return error.args[0]["code"]
