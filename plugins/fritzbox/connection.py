"""The session on a FRITZ!Box, with failures that people understand.

The library waits for the box in the thread that calls it, so everything it does runs in a thread of its own.

The id of the session is a secret like the password. The library logs it at the level Debug, and urllib3 logs it there
with the addresses it asks, so the logs of both start above that. The texts of their errors can hold it too and are in
no message.
"""

import asyncio
import logging
import socket
import ssl
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from typing import Any, override
from urllib.parse import urlsplit
from xml.etree import ElementTree

import urllib3
from pyfritzhome import Fritzhome, InvalidError, LoginError, NotLoggedInError
from reeve import PluginError
from requests import HTTPError, RequestException
from requests.adapters import HTTPAdapter
from requests.exceptions import SSLError
from urllib3.exceptions import InsecureRequestWarning

from certificates import Certificate, accept, fields_of, look, remembered_in

REQUEST_SECONDS = 20
CONNECT_SECONDS = 3
"""For each address of a name that has several, as one of them can be silent."""
TIMEOUT_SECONDS = 25
SIGN_OUT_SECONDS = 2

FORBIDDEN = 403

_log = logging.getLogger(__name__)

logging.getLogger("pyfritzhome").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.INFO)


class LoginRefused(PluginError):
    """The box does not accept the user name or the password."""


class CertificateProblem(PluginError):
    """Nobody signs in until somebody confirms the certificate."""

    hint: str


class CertificateChanged(CertificateProblem):
    """The device has another certificate than the box had."""

    hint = (
        "A FRITZ!Box that made a new certificate, for example after a reset, has another one. Then confirm it. "
        "Otherwise look which device has the address."
    )


class CertificateUnreadable(CertificateProblem):
    hint = "Confirm the certificate that the FRITZ!Box has now."


class _OneCertificate(HTTPAdapter):
    """Sends a request only to a device whose certificate has this fingerprint."""

    def __init__(self, certificate: str) -> None:
        self._certificate = certificate
        super().__init__()

    @override
    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any) -> None:
        super().init_poolmanager(connections, maxsize, block, assert_fingerprint=self._certificate, **pool_kwargs)


class _Library(Fritzhome):
    def trust(self, certificate: str) -> None:
        """Goes straight to the box, as the fingerprint is not checked on the way through a proxy."""
        assert self._session is not None
        self._session.close()
        self._session.trust_env = False
        self._session.mount("https://", _OneCertificate(certificate))

    def _login_request(
        self, username: str | None = None, secret: str | None = None
    ) -> tuple[str | None, str | None, int]:
        """Fails while the box blocks logins, where the library would sleep until the block ends."""
        session, challenge, blocked_seconds = super()._login_request(username, secret)
        if secret is None and blocked_seconds > 0:
            raise PluginError(
                f"The FRITZ!Box blocks logins for another {blocked_seconds} seconds, because of wrong ones before."
            )
        return session, challenge, blocked_seconds

    def hurry(self, host: str) -> None:
        """Gives an address of the box less time for a connection when the name has others."""
        try:
            addresses = {address for *_, address in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
        except OSError:
            addresses = set[Any]()
        self._timeout = (CONNECT_SECONDS, REQUEST_SECONDS) if len(addresses) > 1 else REQUEST_SECONDS

    def close(self) -> None:
        if self._session is not None:
            self._session.close()


class Box:
    """Asks a FRITZ!Box one thing at a time and signs in when it has to, but never twice with a refused password."""

    def __init__(self, configuration: Mapping[str, Any]) -> None:
        self.address: str = configuration["host"].strip().rstrip("/")
        self.user: str = configuration["username"]
        is_certificate_checked = configuration["verifyCertificate"] is not False
        self.is_pinned = is_pinned(configuration)
        """Whether the plugin itself looks after the certificate."""
        self.certificate = remembered(configuration) if self.is_pinned else None
        """The only one that is accepted then."""
        self.is_accepted = not self.is_pinned
        """Whether the box had it, or somebody else looks after it."""
        if not is_certificate_checked:
            urllib3.disable_warnings(InsecureRequestWarning)
        self.library = _Library(
            self.address,
            self.user,
            configuration["password"],
            ssl_verify=is_certificate_checked,
            timeout=REQUEST_SECONDS,
        )
        self._turn = asyncio.Lock()
        self._thread: asyncio.Task[Any] | None = None
        self._is_signed_in = False
        self._is_refused = False

    async def ask[T](self, work: Callable[[], T]) -> T:
        """Runs `work`, which uses the library, in a thread.

        A thread cannot be stopped. One that is given up here ends by itself, and the next one starts only after it.
        """
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS), self._turn:
                if self._thread is not None:
                    await asyncio.wait([self._thread])
                self._thread = thread = asyncio.create_task(asyncio.to_thread(self._do, work))
                thread.add_done_callback(_look_at)
                await asyncio.wait([thread])
                return thread.result()
        except TimeoutError:
            raise PluginError(f"The FRITZ!Box at {self.address} does not answer.") from None

    async def close(self) -> None:
        """Ends the session on the box. When a request is still running it is not waited for, and the box ends it."""
        if self._is_signed_in and (self._thread is None or self._thread.done()):
            thread = asyncio.create_task(asyncio.to_thread(self._sign_out))
            await asyncio.wait([thread], timeout=SIGN_OUT_SECONDS)
        self.library.close()

    def _look(self) -> None:
        """Accepts the remembered certificate, its renewal, or the one that the box has now when none is remembered."""
        certificate = accept(*_place(self.address), self.certificate)
        if certificate is None:
            raise self._changed()
        self.certificate, self.is_accepted = certificate, True
        self.library.trust(certificate.fingerprint)

    def _changed(self) -> CertificateChanged:
        return CertificateChanged(
            f"The device at {self.address} has another certificate than the FRITZ!Box had, so it gets no login."
        )

    def _do[T](self, work: Callable[[], T]) -> T:
        with self._explaining():
            if not self.is_accepted:
                with _reaching(self.address):
                    self._look()
            if self._is_signed_in:
                try:
                    return work()
                except HTTPError as error:
                    if not _is_forbidden(error):
                        raise
            self._sign_in()
            try:
                return work()
            except HTTPError as error:
                if _is_forbidden(error):
                    self._sign_out()
                raise

    def _sign_in(self) -> None:
        self._is_signed_in = False
        if not self._is_refused:
            self.library.hurry(_place(self.address)[0])
            try:
                self.library.login()
            except LoginError:
                self._is_refused = True
        if self._is_refused:
            raise LoginRefused(f"The FRITZ!Box at {self.address} does not accept the user {self.user} or the password.")
        self._is_signed_in = True

    def _sign_out(self) -> None:
        self._is_signed_in = False
        with suppress(RequestException):
            self.library.logout()

    @contextmanager
    def _explaining(self) -> Generator[None]:
        try:
            yield
        except HTTPError as error:
            if _is_forbidden(error):
                raise PluginError(
                    f"The user {self.user} may not use the smart home devices of the FRITZ!Box at {self.address}. "
                    "Give the user the right Smart Home in the FRITZ!Box under System > FRITZ!Box Users."
                ) from None
            raise PluginError(
                f"The device at {self.address} answers with the error {_status(error)}. "
                "Is it a FRITZ!Box with smart home devices?"
            ) from None
        except SSLError as error:
            if "ingerprint" in str(error):
                raise self._changed() from None
            if "CERTIFICATE_VERIFY_FAILED" not in str(error):
                raise PluginError(f"The FRITZ!Box at {self.address} offers no encrypted connection.") from None
            raise PluginError(
                f"The certificate of the FRITZ!Box at {self.address} was not accepted. A FRITZ!Box makes its "
                "certificate itself, which no check accepts: turn the check off in the configuration to use it anyway."
            ) from None
        except RequestException:
            raise PluginError(f"The FRITZ!Box at {self.address} does not answer.") from None
        except InvalidError:
            raise PluginError(f"The FRITZ!Box at {self.address} cannot do this with the device.") from None
        except (NotLoggedInError, ElementTree.ParseError, AttributeError, LookupError, TypeError, ValueError) as error:
            _log.debug("The answer of %s could not be read: %r", self.address, error)
            raise PluginError(f"The device at {self.address} does not answer like a FRITZ!Box.") from None


def is_pinned(configuration: Mapping[str, Any]) -> bool:
    return configuration["verifyCertificate"] is False and configuration["host"].strip().startswith("https://")


def remembered(configuration: Mapping[str, Any]) -> Certificate | None:
    try:
        return remembered_in(configuration)
    except ValueError:
        raise CertificateUnreadable(
            "The saved fingerprint of the certificate of the FRITZ!Box cannot be read, so the box gets no login."
        ) from None


def certificate_at(address: str) -> Certificate:
    """The certificate that the device at the address has now, whoever signed it."""
    with _reaching(address):
        return look(*_place(address))


async def check(configuration: Mapping[str, Any]) -> dict[str, str]:
    """Fails when the box, the user or the password is not right, and gives the certificate to remember, if any."""
    box = Box(configuration)
    try:
        await box.ask(box.library.get_device_elements)
        return fields_of(box.certificate)
    finally:
        await box.close()


@contextmanager
def _reaching(address: str) -> Generator[None]:
    try:
        yield
    except ssl.SSLError:
        raise PluginError(f"The FRITZ!Box at {address} offers no encrypted connection.") from None
    except OSError, ValueError:
        raise PluginError(f"The FRITZ!Box at {address} does not answer.") from None


def _place(address: str) -> tuple[str, int]:
    parts = urlsplit(address if "://" in address else f"http://{address}")
    return parts.hostname or "", parts.port or 443


def _is_forbidden(error: HTTPError) -> bool:
    """The answer to a session that has expired, and to a user without the right."""
    return _status(error) == FORBIDDEN


def _status(error: HTTPError) -> int | None:
    return None if error.response is None else error.response.status_code


def _look_at(thread: asyncio.Task[Any]) -> None:
    """Asyncio logs a failure that nobody looked at, which is the one of a thread that was given up."""
    if not thread.cancelled():
        thread.exception()
