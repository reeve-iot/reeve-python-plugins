"""What lies between the plugin and the cloud: the proxy of Reeve, which knows the servers, and their certificates."""

import asyncio
import ssl
import tempfile
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

_FILES = tempfile.TemporaryDirectory()
AUTHORITY = Path(_FILES.name, "authority.pem")
"""The authority that signs the certificates of the servers, as a file for `SSL_CERT_FILE`."""

USER, PASSWORD = "the-instance", "the-password-of-the-proxy"
SOCKS, CONNECT, NAME = 5, 1, 3
OK, NOT_ALLOWED, UNREACHABLE = 0, 2, 4


def server_context(name: str = "*.roborock.com") -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = _sign(_name(name), key.public_key(), x509.SubjectAlternativeName([x509.DNSName(name)]))
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as directory:
        chain = Path(directory, "chain.pem")
        chain.write_bytes(private + certificate.public_bytes(serialization.Encoding.PEM))
        context.load_cert_chain(chain)
    return context


def _name(text: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])


def _sign(name: x509.Name, key: Any, *extensions: x509.ExtensionType) -> x509.Certificate:
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(_AUTHORITY_NAME)
        .public_key(key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(_AUTHORITY_KEY.public_key()), critical=False)
    )
    for extension in extensions:
        builder = builder.add_extension(
            extension, critical=isinstance(extension, x509.BasicConstraints | x509.KeyUsage)
        )
    return builder.sign(_AUTHORITY_KEY, hashes.SHA256())


_AUTHORITY_KEY = ec.generate_private_key(ec.SECP256R1())
_AUTHORITY_NAME = _name("The authority of the tests")
AUTHORITY.write_bytes(
    _sign(
        _AUTHORITY_NAME,
        _AUTHORITY_KEY.public_key(),
        x509.BasicConstraints(ca=True, path_length=0),
        x509.KeyUsage(
            digital_signature=False,
            content_commitment=False,
            key_encipherment=False,
            data_encipherment=False,
            key_agreement=False,
            key_cert_sign=True,
            crl_sign=True,
            encipher_only=False,
            decipher_only=False,
        ),
        x509.SubjectKeyIdentifier.from_public_key(_AUTHORITY_KEY.public_key()),
    ).public_bytes(serialization.Encoding.PEM)
)


class Proxy:
    """The SOCKS5 proxy of Reeve. It takes one name and password, and names of servers only."""

    def __init__(self) -> None:
        self.servers: dict[str, int] = {}
        """The port on this computer for each server and port, such as `api-eu.roborock.com:443`."""
        self.asked: list[str] = []
        self.refuses = False
        self.trouble = ""
        """What is wrong with it: `hangs`, `closes`, `login` or `unreachable`."""
        self.unreachable: set[str] = set()
        self.refused: set[str] = set()
        self._clients: set[asyncio.StreamWriter] = set()

    async def listen(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        self._server.close()
        for client in list(self._clients):
            client.close()
        await self._server.wait_closed()

    @property
    def answer(self) -> dict[str, Any]:
        """What Reeve says of it."""
        login = {"username": USER, "password": PASSWORD}
        return {
            "host": "127.0.0.1",
            "port": self.port,
            **login,
            "connectTimeoutMs": 10_000,
            "maxResponseBytes": 4 << 20,
        }

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients.add(writer)
        with suppress(asyncio.IncompleteReadError, ConnectionError):
            if (port := await self._greet(reader, writer)) is not None:
                server_reader, server_writer = await asyncio.open_connection("127.0.0.1", port)
                self._clients.add(server_writer)
                await asyncio.gather(_relay(reader, server_writer), _relay(server_reader, writer))
                self._clients.discard(server_writer)
        self._clients.discard(writer)
        writer.close()

    async def _greet(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> int | None:
        if self.trouble == "hangs":
            await reader.read()
        if self.trouble in ("hangs", "closes"):
            return None
        version, count = await reader.readexactly(2)
        assert version == SOCKS
        assert 2 in await reader.readexactly(count)
        writer.write(bytes([SOCKS, 2]))
        await reader.readexactly(1)
        login = [(await reader.readexactly((await reader.readexactly(1))[0])).decode() for _ in range(2)]
        assert login == [USER, PASSWORD]
        writer.write(bytes([1, self.trouble == "login"]))
        if self.trouble == "login":
            return None
        assert await reader.readexactly(4) == bytes([SOCKS, CONNECT, 0, NAME])
        name = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
        server = f"{name}:{int.from_bytes(await reader.readexactly(2))}"
        self.asked.append(server)
        is_there = server in self.servers.keys() - self.unreachable and self.trouble != "unreachable"
        status = NOT_ALLOWED if self.refuses or server in self.refused else OK if is_there else UNREACHABLE
        writer.write(bytes([SOCKS, status, 0, 1, 0, 0, 0, 0, 0, 0]))
        return self.servers[server] if status == OK else None


async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with suppress(ConnectionError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    writer.close()
