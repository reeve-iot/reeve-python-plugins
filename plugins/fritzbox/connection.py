"""The session on a FRITZ!Box, with failures that people understand.

The library waits for the box in the thread that calls it, so everything it does runs in a thread of its own.

The id of the session is a secret like the password. The library logs it at the level Debug, and urllib3 logs it there
with the addresses it asks, so the logs of both start above that. The texts of their errors can hold it too and are in
no message.
"""

import asyncio
import logging
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from typing import Any
from xml.etree import ElementTree

import urllib3
from pyfritzhome import Fritzhome, InvalidError, LoginError, NotLoggedInError
from reeve import PluginError
from requests import HTTPError, RequestException
from requests.exceptions import SSLError
from urllib3.exceptions import InsecureRequestWarning

REQUEST_SECONDS = 20
TIMEOUT_SECONDS = 25
SIGN_OUT_SECONDS = 2

FORBIDDEN = 403

_log = logging.getLogger(__name__)

logging.getLogger("pyfritzhome").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.INFO)


class LoginRefused(PluginError):
    """The box does not accept the user name or the password."""


class _Library(Fritzhome):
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

    def close(self) -> None:
        if self._session is not None:
            self._session.close()


class Box:
    """Asks a FRITZ!Box one thing at a time and signs in when it has to, but never twice with a refused password."""

    def __init__(self, configuration: Mapping[str, Any]) -> None:
        self.address: str = configuration["host"].strip().rstrip("/")
        self.user: str = configuration["username"]
        is_certificate_checked = configuration["verifyCertificate"] is not False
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

    def _do[T](self, work: Callable[[], T]) -> T:
        with self._explaining():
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


async def check(configuration: Mapping[str, Any]) -> None:
    """Fails when the box, the user or the password is not right."""
    box = Box(configuration)
    try:
        await box.ask(box.library.get_device_elements)
    finally:
        await box.close()


def _is_forbidden(error: HTTPError) -> bool:
    """The answer to a session that has expired, and to a user without the right."""
    return _status(error) == FORBIDDEN


def _status(error: HTTPError) -> int | None:
    return None if error.response is None else error.response.status_code


def _look_at(thread: asyncio.Task[Any]) -> None:
    """Asyncio logs a failure that nobody looked at, which is the one of a thread that was given up."""
    if not thread.cancelled():
        thread.exception()
