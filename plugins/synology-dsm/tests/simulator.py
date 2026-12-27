"""Plays a Synology NAS: the login of DSM with sessions, one-time codes and device tokens, and its state."""

import asyncio
import ssl
import tempfile
from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import Any

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

SERIAL = "2140QCR000001"
CODE = "123456"

AUTH, INFO, NETWORK = "SYNO.API.Auth", "SYNO.DSM.Info", "SYNO.DSM.Network"
SYSTEM, LOAD, STORAGE = "SYNO.Core.System", "SYNO.Core.System.Utilization", "SYNO.Storage.CGI.Storage"
SECURITY, UPGRADE = "SYNO.Core.SecurityScan.Status", "SYNO.Core.Upgrade.Server"
VERSIONS = {AUTH: 7, INFO: 2, NETWORK: 2, SYSTEM: 3, LOAD: 1, STORAGE: 1, SECURITY: 1, UPGRADE: 4}
FOR_ADMINISTRATORS = (SYSTEM, LOAD, STORAGE, SECURITY, UPGRADE)

UPDATE = {
    "available": True,
    "version": "DSM 7.2.2-72806 Update 4",
    "version_details": {"buildnumber": 72806, "nano": 4},
    "reboot": "now",
    "restart": "some",
}


def disk(number: int, **changes: Any) -> dict[str, Any]:
    return {
        "id": f"sata{number}",
        "name": f"Drive {number}",
        "device": f"/dev/sata{number}",
        "vendor": "Seagate",
        "model": "ST24000NT002-3N1101",
        "firm": "EN01",
        "diskType": "SATA",
        "size_total": "24000277250048",
        "status": "normal",
        "smart_status": "normal",
        "exceed_bad_sector_thr": False,
        "below_remain_life_thr": False,
        "temp": 30 + number,
    } | changes


def volume(number: int, *, total: str = "24000277250048", used: str = "12000138625024") -> dict[str, Any]:
    size = {"free_inode": "0", "total": total, "total_device": total, "total_inode": "0", "used": used}
    return {
        "id": f"volume_{number}",
        "device_type": "shr_without_disk_protect",
        "status": "normal",
        "fs_type": "btrfs",
        "size": size,
    }


def _state() -> dict[tuple[str, str], Any]:
    return {
        (INFO, "getinfo"): {
            "model": "DS923+",
            "ram": 4096,
            "serial": SERIAL,
            "temperature": 41,
            "temperature_warn": False,
            "uptime": 86400,
            "version": "72806",
            "version_string": "DSM 7.2.2-72806 Update 3",
        },
        (NETWORK, "list"): {
            "dns": ["192.0.2.1"],
            "gateway": "192.0.2.1",
            "hostname": "Archiv",
            "interfaces": [{"id": "eth0", "ip": [], "ipv6": [], "mac": "00-11-32-00-00-01", "type": "lan"}],
            "workgroup": "WORKGROUP",
        },
        (LOAD, "get"): {
            "cpu": {
                "15min_load": 57,
                "1min_load": 37,
                "5min_load": 33,
                "device": "System",
                "other_load": 3,
                "system_load": 2,
                "user_load": 4,
            },
            "memory": {"real_usage": 24, "memory_size": 4194304},
            "network": [
                {"device": "total", "rx": 109549, "tx": 45097},
                {"device": "eth0", "rx": 109549, "tx": 45097},
            ],
        },
        (STORAGE, "load_info"): {
            "disks": [disk(1), disk(2)],
            "env": {},
            "storagePools": [
                {"disks": ["sata1", "sata2"], "pool_child": [{"id": "volume_1", "size": {}}]},
            ],
            "volumes": [volume(1)],
        },
        (SECURITY, "system_get"): {
            "items": {"malware": {"category": "malware", "failSeverity": "safe"}},
            "sysProgress": 100,
            "sysStatus": "safe",
        },
        (UPGRADE, "check"): {"update": {"available": False}},
    }


class Nas:
    def __init__(self, *, wants_code: bool = False, is_secure: bool = False, page: bytes | None = None) -> None:
        self.user, self.password = "reeve", "Grün & sauer=5%"
        self.wants_code = wants_code
        self.is_administrator = True
        self.gives_tokens = True
        self.login_error: int | None = None
        self.page = page
        """What it answers to everything when it is no NAS."""
        self.status = 200
        self.state = _state()
        self.errors: dict[str, int] = {}
        """The error that an API answers with."""
        self.sessions: list[str] = []
        self.ended_with = 119
        """What it answers to a session that is over."""
        self.tokens: dict[str, str] = {}
        """The device tokens with the name of the device that got them."""
        self.secrets = [self.password, CODE]
        self.logins: list[Mapping[str, str]] = []
        self.wrong_logins = 0
        self.asked: list[tuple[str, str]] = []
        self.at_once = self.most_at_once = 0
        self.goes_on = asyncio.Event()
        self.goes_on.set()
        self.is_waiting = asyncio.Event()
        self._tls, self.certificate = _certificate() if is_secure else (None, "")
        self._port = 0

    async def listen(self) -> None:
        application = web.Application()
        application.router.add_route("*", "/{path:.*}", self._answer)
        self._runner = web.AppRunner(application, access_log=None, handler_cancellation=True, shutdown_timeout=0)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", self._port, ssl_context=self._tls)
        await site.start()
        self._port = self._runner.addresses[0][1]

    def take_over(self, other: Nas) -> None:
        """Answers at the address of another one."""
        self._port = other._port

    async def close(self) -> None:
        await self._runner.cleanup()

    @property
    def address(self) -> str:
        return f"{'http' if self._tls is None else 'https'}://127.0.0.1:{self._port}"

    @property
    def configuration(self) -> dict[str, Any]:
        login = {"username": self.user, "password": self.password}
        return {"host": self.address, **login, "verifyCertificate": self._tls is None}

    def part(self, api: str) -> dict[str, Any]:
        return next(data for (name, _), data in self.state.items() if name == api)

    def count(self, api: str, method: str) -> int:
        return self.asked.count((api, method))

    async def _answer(self, request: web.Request) -> web.StreamResponse:
        if self.page is not None:
            return web.Response(body=self.page, content_type="text/html", status=self.status)
        self.at_once += 1
        self.most_at_once = max(self.at_once, self.most_at_once)
        try:
            self.is_waiting.set()
            await self.goes_on.wait()
            fields = dict(request.query) if request.method == "GET" else dict(await request.post())
            answer = self._result({name: str(value) for name, value in fields.items()})
        finally:
            self.at_once -= 1
        response = web.json_response(answer)
        if fields["method"] == "login" and answer["success"]:
            response.set_cookie("id", answer["data"]["sid"])
        return response

    def _result(self, fields: Mapping[str, str]) -> dict[str, Any]:
        api, method = fields["api"], fields["method"]
        self.asked.append((api, method))
        if api == "SYNO.API.Info":
            known = {
                name: {"maxVersion": version, "minVersion": 1, "path": "entry.cgi"}
                for name, version in VERSIONS.items()
            }
            return {"data": known, "success": True}
        if api == AUTH:
            return self._login(fields) if method == "login" else self._logout(fields)
        if fields.get("_sid") not in self.sessions:
            return _error(self.ended_with)
        if api in self.errors:
            return _error(self.errors[api])
        if api in FOR_ADMINISTRATORS and not self.is_administrator:
            return _error(105)
        if api == SYSTEM:
            return {"success": True} if fields["version"] == "1" else _error(103)
        return {"data": deepcopy(self.state[api, method]), "success": True}

    def _login(self, fields: Mapping[str, str]) -> dict[str, Any]:
        self.logins.append(fields)
        if self.login_error is not None:
            return _error(self.login_error)
        if (fields["account"], fields["passwd"]) != (self.user, self.password):
            self.wrong_logins += 1
            return _error(400)
        data = {"is_portal_port": False}
        if self.wants_code and self.tokens.get(fields.get("device_id", "")) != fields["device_name"]:
            if "otp_code" not in fields:
                return _error(403)
            if fields["otp_code"] != CODE:
                self.wrong_logins += 1
                return _error(404)
            if self.gives_tokens:
                token = self._secret("token")
                self.tokens[token] = fields["device_name"]
                data |= {"did": token}
        session = self._secret("session")
        self.sessions.append(session)
        return {"data": data | {"sid": session}, "success": True}

    def _logout(self, fields: Mapping[str, str]) -> dict[str, Any]:
        if fields.get("_sid") in self.sessions:
            self.sessions.remove(fields["_sid"])
        return {"success": True}

    def _secret(self, kind: str) -> str:
        secret = f"{kind}-{len(self.secrets)}-q7Zx_Vb"
        self.secrets.append(secret)
        return secret


def _error(code: int) -> dict[str, Any]:
    return {"error": {"code": code}, "success": False}


def _certificate() -> tuple[ssl.SSLContext, str]:
    """A NAS makes its certificate itself. Its fingerprint comes with it."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synology")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as directory:
        chain = Path(directory, "chain.pem")
        private = key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        chain.write_bytes(private + certificate.public_bytes(pem))
        context.load_cert_chain(chain)
    return context, certificate.fingerprint(hashes.SHA256()).hex()
