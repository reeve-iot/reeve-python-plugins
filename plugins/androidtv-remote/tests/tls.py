"""The TLS of the simulated TV.

The one of asyncio closes a connection that it refuses without a word, and a TV says why.
"""

import asyncio
import ssl
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from connection import in_memory

CERTIFICATE_MESSAGE = 11
"""The number of the TLS message with a certificate."""


class Connection:
    """A connection to the TV, with a message and its length as a varint before it."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, context: ssl.SSLContext) -> None:
        self._reader, self._writer = reader, writer
        self._received, self._sent = ssl.MemoryBIO(), ssl.MemoryBIO()
        self._tls = context.wrap_bio(self._received, self._sent, server_side=True)

    async def open(self) -> None:
        await self._run(self._tls.do_handshake)

    @property
    def certificate(self) -> x509.Certificate:
        """The one of the other side."""
        return x509.load_der_x509_certificate(self._tls.getpeercert(True) or b"")

    def send(self, message: bytes) -> None:
        length, prefix = len(message), bytearray()
        while length > 127:
            prefix.append(length & 127 | 128)
            length >>= 7
        self._tls.write(bytes([*prefix, length]) + message)
        self._flush()

    async def messages(self) -> AsyncGenerator[bytes]:
        while True:
            length = shift = 0
            while (byte := (await self._read(1))[0]) > 127:
                length |= (byte & 127) << shift
                shift += 7
            yield await self._read(length | byte << shift)

    def close(self) -> None:
        self._writer.close()

    async def _read(self, length: int) -> bytes:
        content = b""
        while len(content) < length:
            content += (part := await self._run(self._tls.read, length - len(content)))
            if not part:
                raise EOFError
        return content

    async def _run[T](self, step: Callable[..., T], *arguments: int) -> T:
        while True:
            try:
                return step(*arguments)
            except ssl.SSLWantReadError:
                self._flush()
                if not (received := await self._reader.read(65536)):
                    raise EOFError from None
                self._received.write(received)
            finally:
                self._flush()

    def _flush(self) -> None:
        if self._sent.pending:
            self._writer.write(self._sent.read())


def self_signed(common_name: str) -> str:
    """What a TV answers with: a certificate that it made itself, with the key."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return (certificate.public_bytes(serialization.Encoding.PEM) + private).decode("ascii")


def asks_for_known(credentials: str, known: list[bytes], version: ssl.TLSVersion) -> ssl.SSLContext:
    """Lets in only who has one of these certificates."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = context.maximum_version = version
    with in_memory(credentials) as path:
        context.load_cert_chain(path)
    context.verify_mode = ssl.CERT_REQUIRED
    for certificate in known:
        context.load_verify_locations(cadata=certificate)
    return context


def asks_for_any(credentials: str) -> ssl.SSLContext:
    """Asks for a certificate and takes each one, as a TV does that is paired.

    Python can only check against certificates that it knows, so it gets to know the one of the connection a moment
    before the check. In TLS 1.3 the certificate can be compressed.
    """
    context = asks_for_known(credentials, [], ssl.TLSVersion.TLSv1_2)

    def seen(connection: Any, direction: str, version: Any, content: Any, message: Any, data: bytes) -> None:
        if direction == "read" and message == CERTIFICATE_MESSAGE:
            length = int.from_bytes(data[7:10])
            context.load_verify_locations(cadata=data[10 : 10 + length])

    vars(ssl.SSLContext)["_msg_callback"].fset(context, seen)
    return context
