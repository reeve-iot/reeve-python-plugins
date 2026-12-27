"""Which certificate a device has, and whether a new one is the renewal of the one that is remembered.

A certificate that a device made itself is known by its fingerprint alone. One that an authority signed is replaced
every few weeks. The names in it are remembered too, and a new certificate that passes the normal check for one of them
belongs to the same owner, whatever the address of the device is. The names in a certificate that the device made itself
say nothing, as everybody can write them.
"""

import hashlib
import re
import socket
import ssl
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from typing import Any, NamedTuple

SECONDS = 15
FIRST_SECONDS = 1
FINGERPRINT, NAMES = "certificate", "certificateNames"


class Certificate(NamedTuple):
    fingerprint: str
    """The SHA-256 digest in lower case."""
    names: tuple[str, ...] = ()
    """The DNS names that an authority vouched for."""


def look(host: str, port: int) -> Certificate:
    """The certificate that the device at the address has now, whoever signed it."""
    context = ssl.create_default_context()
    context.check_hostname = False
    try:
        with _connected(host, port, context, host) as connection:
            alternatives: Any = (connection.getpeercert() or {}).get("subjectAltName", ())
            return Certificate(_fingerprint(connection), tuple(name for kind, name in alternatives if kind == "DNS"))
    except ssl.SSLCertVerificationError:
        context.verify_mode = ssl.CERT_NONE
        with _connected(host, port, context, host) as connection:
            return Certificate(_fingerprint(connection))


def accept(host: str, port: int, remembered: Certificate | None) -> Certificate | None:
    """The certificate to accept from now on, or `None` when the device has neither the remembered one nor its renewal.

    Without a remembered one it is the one that the device has now. Nothing but the certificate is asked for.
    """
    now = look(host, port)
    if remembered is None:
        return now
    if now.fingerprint == remembered.fingerprint:
        return now if now.names else remembered
    if now.names and any(_passes(host, port, name, now.fingerprint) for name in remembered.names):
        return now
    return None


def readable(text: str) -> str | None:
    """A fingerprint as people and browsers write it, or `None` when it is none."""
    fingerprint = text.replace(":", "").strip().lower()
    return fingerprint if re.fullmatch("[0-9a-f]{64}", fingerprint) else None


def remembered_in(configuration: Mapping[str, Any]) -> Certificate | None:
    """Fails with a `ValueError` when there is one that cannot be read."""
    if not (text := configuration.get(FINGERPRINT)):
        return None
    if (fingerprint := readable(text)) is None:
        raise ValueError
    names = (configuration.get(NAMES) or "").split(",")
    return Certificate(fingerprint, tuple(name.strip() for name in names if name.strip()))


def fields_of(certificate: Certificate | None) -> dict[str, str]:
    if certificate is None:
        return {}
    names = {NAMES: ",".join(certificate.names)} if certificate.names else {}
    return {FINGERPRINT: certificate.fingerprint} | names


def with_certificate[T](configuration: Mapping[str, T], certificate: Certificate | None) -> dict[str, T | str]:
    others = {name: value for name, value in configuration.items() if name not in (FINGERPRINT, NAMES)}
    return others | fields_of(certificate)


def is_older(stored: Certificate, known: Certificate, before: Certificate | None) -> bool:
    """Whether the known one, which replaced the one before, belongs in the place of the stored one."""
    if stored.fingerprint == known.fingerprint:
        return bool(known.names and not stored.names)
    return stored == before


def _passes(host: str, port: int, name: str, fingerprint: str) -> bool:
    """Whether the device has this certificate also when it is asked for the name, and the normal check accepts it."""
    try:
        with _connected(host, port, ssl.create_default_context(), name) as connection:
            return _fingerprint(connection) == fingerprint
    except ssl.SSLError, ValueError:
        return False


@contextmanager
def _connected(host: str, port: int, context: ssl.SSLContext, name: str) -> Generator[ssl.SSLSocket]:
    with (
        _reached(host, port) as plain,
        context.wrap_socket(plain, server_hostname=name) as connection,
    ):
        yield connection


def _reached(host: str, port: int) -> socket.socket:
    """Gives no address of a name much time before all were tried, as one of them can be silent."""
    for seconds in (FIRST_SECONDS, SECONDS):
        for family, kind, protocol, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            with suppress(OSError):
                return _reached_at(socket.socket(family, kind, protocol), address, seconds)
    raise TimeoutError


def _reached_at(connection: socket.socket, address: Any, seconds: float) -> socket.socket:
    try:
        connection.settimeout(seconds)
        connection.connect(address)
        connection.settimeout(SECONDS)
    except OSError:
        connection.close()
        raise
    return connection


def _fingerprint(connection: ssl.SSLSocket) -> str:
    certificate = connection.getpeercert(binary_form=True)
    assert certificate is not None
    return hashlib.sha256(certificate).hexdigest()
