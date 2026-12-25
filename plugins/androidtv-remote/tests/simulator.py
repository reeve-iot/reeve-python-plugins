import asyncio
import hashlib
import secrets
import ssl
from collections.abc import Awaitable, Callable
from contextlib import suppress

from androidtvremote2.polo_pb2 import Options, OuterMessage
from androidtvremote2.remotemessage_pb2 import RemoteKeyCode, RemoteMessage
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import Encoding

from tls import Connection, asks_for_any, asks_for_known, self_signed

REMOTE, PAIRING = 6466, 6467
PORTS: dict[int, int] = {}
"""Where the ports of the TV are on this computer, on which no test may listen at the real ones."""

MODEL = "SHIELD Android TV"
DEVICE_ID = "aa:bb:cc:00:00:01"
CERTIFICATE = self_signed(f"atvremote/darcy/darcy/{MODEL}/{DEVICE_ID.upper()}")
OTHER_CERTIFICATE = self_signed("atvremote/sabrina/sabrina/Chromecast/AA:BB:CC:00:00:02")

LAUNCHER, NETFLIX, YOUTUBE = "com.google.android.tvlauncher", "com.netflix.ninja", "com.google.android.youtube.tv"
STORE = "market://launch?id="

PING, KEY, IME, POWER, VOLUME, APP_LINK = 1, 2, 4, 32, 64, 512
FEATURES = PING | KEY | IME | POWER | VOLUME | APP_LINK


class Tv:
    """An Android TV: its service for remote controls, version 2, and the pairing of one with a code on its screen."""

    def __init__(self, certificate: str = CERTIFICATE) -> None:
        self.certificate = certificate
        self.version = ssl.TLSVersion.TLSv1_3
        self.known: list[bytes] = []
        self.code: str | None = None
        """What the screen shows."""
        self.codes = 0
        self.asked_by: list[str] = []
        self.is_on = True
        self.app = LAUNCHER
        self.volume, self.volume_max, self.is_muted = 20, 50, False
        self.volume_step = 1
        self.ignores_keys = False
        self.leaves_the_network_when_off = False
        self.says_nothing = False
        self.keys: list[str] = []
        self.links: list[str] = []
        self.features = 0
        """What the remote control said that it wants to know."""
        self.connections = 0
        self._happened = asyncio.Event()
        self._servers: list[asyncio.Server] = []
        self._open: set[Connection] = set()
        self._remotes: list[Connection] = []

    async def plug_in(self) -> None:
        await self._listen(PAIRING, lambda: asks_for_any(self.certificate), self._pair)
        await self._listen(REMOTE, lambda: asks_for_known(self.certificate, self.known, self.version), self._control)

    async def unplug(self) -> None:
        for port in (PAIRING, REMOTE):
            PORTS.pop(port, None)
        for server in self._servers:
            server.close()
        self._servers.clear()
        self.cancel()

    async def until(self, condition: Callable[[], object]) -> None:
        """Waits for something that happens at the TV and that the plugin does not report."""
        async with asyncio.timeout(5):
            while not condition():
                self._happened.clear()
                await self._happened.wait()

    async def reset(self) -> None:
        """Forgets every remote control."""
        await self.unplug()
        self.known.clear()
        await self.plug_in()

    def knows(self, credentials: str) -> None:
        """Remembers a remote control as if it had been paired."""
        self.known.append(_der(x509.load_pem_x509_certificate(credentials.encode("ascii"))))

    def switch(self, is_on: bool) -> None:
        self.is_on = is_on
        self._tell(_started(is_on))

    def open_app(self, app: str) -> None:
        self.app = app
        self._tell_app()

    def set_volume(self, level: int, *, is_muted: bool = False) -> None:
        self.volume, self.is_muted = level, is_muted
        self._tell_volume()

    def cancel(self) -> None:
        """Ends every connection, as the back button does with a pairing."""
        for connection in self._open:
            connection.close()

    async def _listen(
        self, port: int, context: Callable[[], ssl.SSLContext], serve: Callable[[Connection], Awaitable[None]]
    ) -> None:
        async def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            connection = Connection(reader, writer, context())
            self._open.add(connection)
            try:
                with suppress(EOFError, OSError):
                    await connection.open()
                    await serve(connection)
            finally:
                self._open.discard(connection)
                connection.close()

        server = await asyncio.start_server(accepted, "127.0.0.1", 0)
        self._servers.append(server)
        PORTS[port] = server.sockets[0].getsockname()[1]

    async def _pair(self, connection: Connection) -> None:
        certificate = connection.certificate
        try:
            async for content in connection.messages():
                if not self.says_nothing:
                    answer = self._pairing_answer(OuterMessage.FromString(content), certificate)
                    connection.send(answer.SerializeToString())
        finally:
            self.code = None
            self._happened.set()

    def _pairing_answer(self, message: OuterMessage, certificate: x509.Certificate) -> OuterMessage:
        answer = OuterMessage(protocol_version=2, status=OuterMessage.STATUS_OK)
        if message.HasField("pairing_request"):
            self.asked_by.append(message.pairing_request.client_name)
            answer.pairing_request_ack.server_name = MODEL
        elif message.HasField("options"):
            answer.options.preferred_role = Options.ROLE_TYPE_OUTPUT
        elif message.HasField("configuration"):
            nonce = secrets.token_hex(2).upper()
            self.code = f"{self._secret(certificate, nonce)[0]:02X}{nonce}"
            self.codes += 1
            answer.configuration_ack.SetInParent()
        elif message.secret.secret == self._secret(certificate, (self.code or "")[2:]):
            self.known.append(_der(certificate))
            answer.secret_ack.secret = message.secret.secret
        else:
            answer.status = OuterMessage.STATUS_BAD_SECRET
        return answer

    def _secret(self, certificate: x509.Certificate, nonce: str) -> bytes:
        digest = hashlib.sha256()
        for one in (certificate, x509.load_pem_x509_certificate(self.certificate.encode("ascii"))):
            key = one.public_key()
            assert isinstance(key, RSAPublicKey)
            for number in (key.public_numbers().n, key.public_numbers().e):
                digest.update(number.to_bytes((number.bit_length() + 7) // 8))
        digest.update(bytes.fromhex(nonce))
        return digest.digest()

    async def _control(self, connection: Connection) -> None:
        self.connections += 1
        hello = RemoteMessage()
        hello.remote_configure.code1 = FEATURES
        hello.remote_configure.device_info.vendor = "NVIDIA"
        hello.remote_configure.device_info.model = MODEL
        if not self.says_nothing:
            connection.send(hello.SerializeToString())
        try:
            async for content in connection.messages():
                self._answer(connection, RemoteMessage.FromString(content))
                self._happened.set()
        finally:
            if connection in self._remotes:
                self._remotes.remove(connection)

    def _answer(self, connection: Connection, message: RemoteMessage) -> None:
        if message.HasField("remote_configure"):
            self.features = message.remote_configure.code1
            answer = RemoteMessage()
            answer.remote_set_active.SetInParent()
            connection.send(answer.SerializeToString())
        elif message.HasField("remote_set_active"):
            self._remotes.append(connection)
            self._tell(_started(self.is_on))
            self._tell_volume()
            self._tell_app()
        elif message.HasField("remote_key_inject"):
            self._press(RemoteKeyCode.Name(message.remote_key_inject.key_code).removeprefix("KEYCODE_"))
        elif message.HasField("remote_app_link_launch_request"):
            link = message.remote_app_link_launch_request.app_link
            self.links.append(link)
            self.open_app(link.removeprefix(STORE))

    def _press(self, key: str) -> None:
        self.keys.append(key)
        if self.ignores_keys:
            return
        match key:
            case "POWER" if self.is_on and self.leaves_the_network_when_off:
                self.is_on = False
                self.cancel()
            case "POWER":
                self.switch(not self.is_on)
            case "VOLUME_UP":
                self.set_volume(min(self.volume + self.volume_step, self.volume_max))
            case "VOLUME_DOWN":
                self.set_volume(max(self.volume - self.volume_step, 0))
            case "VOLUME_MUTE":
                self.set_volume(self.volume, is_muted=not self.is_muted)
            case _:
                pass

    def _tell_volume(self) -> None:
        message = RemoteMessage()
        message.remote_set_volume_level.volume_max = self.volume_max
        message.remote_set_volume_level.volume_level = self.volume
        message.remote_set_volume_level.volume_muted = self.is_muted
        self._tell(message)

    def _tell_app(self) -> None:
        if self.features & IME:
            message = RemoteMessage()
            message.remote_ime_key_inject.app_info.app_package = self.app
            self._tell(message)

    def _tell(self, message: RemoteMessage) -> None:
        for connection in self._remotes:
            connection.send(message.SerializeToString())


def _started(is_on: bool) -> RemoteMessage:
    message = RemoteMessage()
    message.remote_start.started = is_on
    return message


def _der(certificate: x509.Certificate) -> bytes:
    return certificate.public_bytes(Encoding.DER)
