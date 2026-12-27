"""Plays a FRITZ!Box: its login with a session and the requests for smart home devices, over HTTP or HTTPS."""

import asyncio
import hashlib
import ssl
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from itertools import chain
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit
from xml.etree.ElementTree import Element, SubElement, tostring

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

NOBODY = "0000000000000000"
TLS = b"\x16"
"""What a connection that is to be encrypted begins with."""
LAMP, ALARM, BUTTON, THERMOSTAT, METER, TEMPERATURE, SWITCH, REPEATER = (1 << bit for bit in (2, 4, 5, 6, 7, 8, 9, 10))
HANFUN, SWITCHABLE, LEVEL, COLOR, BLIND, HUMIDITY = (1 << bit for bit in (13, 15, 16, 17, 18, 20))

COLORS = {"Rot": [(358, 180), (358, 112), (358, 54)], "Blau": [(225, 204), (225, 135), (225, 67)]}
WHITES = [2700, 3400, 4700, 6500]


class Refused(Exception):
    def __init__(self, status: int) -> None:
        self.status = status


@dataclass
class Device:
    ain: str
    name: str
    functions: int
    parts: dict[str, Any] = field(default_factory=dict[str, Any])
    """The elements of the device. The ones that begin with @ are attributes."""
    buttons: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    is_present: bool = True
    is_group: bool = False
    busy_for: int = 0
    """How many more times the box says that the device still works on a command."""

    def xml(self) -> Element:
        attributes = {"identifier": self.ain, "id": "17", "functionbitmask": str(self.functions)}
        made = {"fwversion": "1.0", "manufacturer": "AVM", "productname": self.name}
        element = Element("group" if self.is_group else "device", attributes | made)
        head = {"present": int(self.is_present), "txbusy": int(self.busy_for > 0), "name": self.name}
        _fill(element, head)
        _fill(element, self.parts if self.is_present else _emptied(self.parts))
        for ain, values in self.buttons.items():
            _fill(SubElement(element, "button", {"identifier": ain, "id": "5000"}), values)
        if self.is_group:
            _fill(element, {"groupinfo": {"masterdeviceid": 0, "members": "17"}})
        return element


def _fill(element: Element, values: Mapping[str, Any]) -> None:
    for name, value in values.items():
        if name.startswith("@"):
            element.set(name[1:], str(value))
        elif isinstance(value, Mapping):
            _fill(SubElement(element, name), value)
        else:
            SubElement(element, name).text = str(value)


def _emptied(values: Mapping[str, Any]) -> dict[str, Any]:
    return {name: _emptied(value) if isinstance(value, Mapping) else "" for name, value in values.items()}


def thermostat(ain: str = "11960 0000001", **hkr: Any) -> Device:
    """Temperatures of a thermostat are counted in halves of a degree, and those of a sensor in tenths."""
    valve = {"tist": 43, "tsoll": 42, "absenk": 34, "komfort": 42, "lock": 0, "devicelock": 1, "errorcode": 0}
    more = {"batterylow": 0, "battery": 70, "summeractive": 0}
    timers = {"windowopenactiv": 0, "windowopenactiveendtime": 0, "boostactive": 0, "boostactiveendtime": 0}
    schedule = {"holidayactive": 0, "nextchange": {"endperiod": 1767225600, "tchange": 34}}
    parts = {"battery": 70, "batterylow": 0, "temperature": {"celsius": 215, "offset": 0}}
    return Device(ain, "Büro", THERMOSTAT | TEMPERATURE, parts | {"hkr": valve | timers | more | schedule | hkr})


def plug(ain: str = "08761 0000002", **meter: Any) -> Device:
    parts = {
        "switch": {"state": 1, "mode": "manuell", "lock": 0, "devicelock": 0},
        "simpleonoff": {"state": 1},
        "powermeter": {"voltage": 230000, "power": 115500, "energy": 7070} | meter,
        "temperature": {"celsius": 285, "offset": 0},
    }
    return Device(ain, "Washing machine", SWITCH | SWITCHABLE | METER | TEMPERATURE, parts)


def lamp(ain: str = "12345", *, can_all_colors: bool = True, **control: Any) -> Device:
    shown = {"hue": 358, "saturation": 180, "unmapped_hue": 240, "unmapped_saturation": 255, "temperature": ""}
    modes = {"@supported_modes": 5, "@current_mode": 1} | ({"@fullcolorsupport": 1} if can_all_colors else {})
    parts = {
        "simpleonoff": {"state": 1},
        "levelcontrol": {"level": 128, "levelpercentage": 50},
        "colorcontrol": modes | shown | control,
    }
    return Device(f"{ain}-1", "Desk lamp", LAMP | HANFUN | SWITCHABLE | LEVEL | COLOR, parts)


def blind(ain: str = "14276 0000004") -> Device:
    parts = {
        "simpleonoff": {"state": 1},
        "levelcontrol": {"level": 77, "levelpercentage": 30},
        "blind": {"endpositionsset": 1, "mode": "manuell"},
        "alert": {"state": 0, "lastalertchgtimestamp": ""},
    }
    return Device(f"{ain}-1", "Bedroom blind", ALARM | HANFUN | LEVEL | BLIND, parts)


def buttons(ain: str = "09995 0000005") -> Device:
    parts = {
        "battery": 90,
        "batterylow": 0,
        "temperature": {"celsius": 230, "offset": 0},
        "humidity": {"rel_humidity": 44},
    }
    names = ("Top right", "Bottom right")
    pressed = {
        f"{ain}-{number}": {"name": f"Remote: {name}", "lastpressedtimestamp": ""}
        for number, name in enumerate(names, 1)
    }
    return Device(ain, "Remote", BUTTON | TEMPERATURE | HUMIDITY, parts, pressed)


def contact(ain: str = "11324 0000006") -> list[Device]:
    """The entry of the device itself knows the battery, and the one of its unit what it detects."""
    whole = Device(ain, "Window", 1, {"battery": 80, "batterylow": 0})
    unit = Device(f"{ain}-1", "Window", ALARM | HANFUN, {"alert": {"state": 1, "lastalertchgtimestamp": ""}})
    return [whole, unit]


def repeater(ain: str = "11657 0000007") -> Device:
    return Device(ain, "Hallway", REPEATER | TEMPERATURE, {"temperature": {"celsius": 195, "offset": 0}})


@dataclass
class Box:
    user: str = "reeve"
    password: str = "Geheim-Ä7"
    devices: list[Device] = field(default_factory=list[Device])
    routines: dict[str, dict[str, Any]] | None = field(default_factory=dict[str, dict[str, Any]])
    """`None` for a version of FRITZ!OS that does not know them."""
    has_old_login: bool = False
    has_right: bool = True
    is_secure: bool = False
    page: bytes | None = None
    """What a device that is no FRITZ!Box answers to everything."""

    def __post_init__(self) -> None:
        self.sessions: list[str] = []
        self.secrets: list[str] = [self.password]
        self.commands: list[tuple[str, dict[str, str]]] = []
        self.wrong_logins = 0
        self.blocked_seconds = 0
        self.at_once = self.most_at_once = 0
        self.asked = 0
        self.goes_on = asyncio.Event()
        self.goes_on.set()
        self.is_waiting = asyncio.Event()
        self.port = 0
        self._tls, self.certificate = _certificate() if self.is_secure else (None, "")
        self._count = 0
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.StreamWriter] = set()

    @property
    def address(self) -> str:
        return f"{'https' if self.is_secure else 'http'}://127.0.0.1:{self.port}"

    @property
    def configuration(self) -> dict[str, Any]:
        return {"host": self.address, "username": self.user, "password": self.password}

    async def listen(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port, ssl=self._tls)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        self.goes_on.set()
        if self._server is not None:
            self._server.close()
            for connection in list(self._connections):
                connection.transport.abort()
            await self._server.wait_closed()
            self._server = None

    def device(self, ain: str) -> Device:
        return next(device for device in self.devices if device.ain == ain)

    def sent(self, command: str) -> list[dict[str, str]]:
        return [parameters for name, parameters in self.commands if name == command]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._connections.add(writer)
        try:
            while first := await reader.read(1):
                if first == TLS and not self.is_secure:
                    writer.write(b"HTTP/1.1 400 X\r\nContent-Length: 0\r\n\r\n")
                    break
                head = await reader.readuntil(b"\r\n\r\n")
                target = head.split()[1].decode()
                self.asked += 1
                self.at_once += 1
                self.most_at_once = max(self.most_at_once, self.at_once)
                if not self.goes_on.is_set():
                    self.is_waiting.set()
                    await self.goes_on.wait()
                self.at_once -= 1
                try:
                    status, body = 200, self._answer(target)
                except Refused as refused:
                    status, body = refused.status, b"<html>refused</html>"
                kind = "Content-Type: text/xml; charset=utf-8"
                writer.write(f"HTTP/1.1 {status} X\r\n{kind}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            self._connections.discard(writer)
            writer.close()
            with suppress(ConnectionError, ssl.SSLError):
                await writer.wait_closed()

    def _answer(self, target: str) -> bytes:
        if self.page is not None:
            return self.page
        parts = urlsplit(target)
        parameters = dict(parse_qsl(parts.query))
        if parts.path == "/login_sid.lua":
            return self._sign_in(parameters)
        if parts.path != "/webservices/homeautoswitch.lua":
            raise Refused(404)
        if parameters.pop("sid", None) not in self.sessions or not self.has_right:
            raise Refused(403)
        command = parameters.pop("switchcmd")
        self.commands.append((command, parameters))
        return self._do(command, parameters)

    def _sign_in(self, parameters: Mapping[str, str]) -> bytes:
        session = NOBODY
        if "security:command/logout" in parameters:
            self.sessions.remove(parameters["sid"])
        elif "response" in parameters:
            self.secrets.append(parameters["response"])
            if self.blocked_seconds:
                raise AssertionError("A login came while the box blocks them.")
            if parameters["username"] == self.user and parameters["response"] == self._expected():
                self._count += 1
                session = f"5e551011{self._count:08x}"
                self.sessions.append(session)
                self.secrets.append(session)
                self.wrong_logins = 0
            else:
                self.wrong_logins += 1
                self.blocked_seconds = 2**self.wrong_logins
        info = Element("SessionInfo")
        _fill(info, {"SID": session, "Challenge": self._challenge, "BlockTime": self.blocked_seconds, "Rights": ""})
        return tostring(info)

    @property
    def _challenge(self) -> str:
        return "1234567z" if self.has_old_login else "2$1000$5a1721ab$600$5a1722cd"

    def _expected(self) -> str:
        if self.has_old_login:
            text = f"{self._challenge}-{self.password}".encode("utf-16le")
            return f"{self._challenge}-{hashlib.md5(text).hexdigest()}"
        _, first_rounds, first_salt, rounds, salt = self._challenge.split("$")
        first = hashlib.pbkdf2_hmac("sha256", self.password.encode(), bytes.fromhex(first_salt), int(first_rounds))
        return f"{salt}${hashlib.pbkdf2_hmac('sha256', first, bytes.fromhex(salt), int(rounds)).hex()}"

    def _do(self, command: str, parameters: Mapping[str, str]) -> bytes:
        match command:
            case "getdevicelistinfos":
                devices = Element("devicelist", {"version": "1", "fwversion": "8.20"})
                devices.extend(device.xml() for device in self.devices)
                return tostring(devices)
            case "gettriggerlistinfos" if self.routines is not None:
                routines = Element("triggerlist", {"version": "1"})
                for ain, values in self.routines.items():
                    _fill(SubElement(routines, "trigger", {"identifier": ain}), values)
                return tostring(routines)
            case "settriggeractive" if self.routines is not None:
                self.routines[parameters["ain"]]["@active"] = parameters["active"]
                return b"1"
            case _:
                device = next((device for device in self.devices if device.ain == parameters.get("ain")), None)
                if device is None:
                    raise Refused(400)
                return self._do_with(device, command, parameters)

    def _do_with(self, device: Device, command: str, parameters: Mapping[str, str]) -> bytes:
        if command == "getdeviceinfos":
            answer = tostring(device.xml())
            device.busy_for = max(0, device.busy_for - 1)
            return answer
        if command == "getcolordefaults":
            return _color_defaults()
        if not device.is_present:
            return b"inval"
        device.busy_for = 1
        parts = device.parts
        match command, parameters:
            case "setswitchon" | "setswitchoff", _:
                parts["switch"]["state"] = int(command == "setswitchon")
            case "sethkrtsoll", {"param": halves}:
                parts["hkr"]["tsoll"] = halves
            case "setsimpleonoff", {"onoff": state}:
                parts["simpleonoff"]["state"] = state
            case "setlevelpercentage", {"level": percent}:
                parts["levelcontrol"] = {"level": round(int(percent) * 2.55), "levelpercentage": percent}
            case "setblind", {"target": target}:
                if target != "stop":
                    percent = 100 if target == "close" else 0
                    parts["levelcontrol"] = {"level": round(percent * 2.55), "levelpercentage": percent}
            case "setcolor" | "setunmappedcolor", {"hue": hue, "saturation": saturation}:
                if command == "setcolor" and (int(hue), int(saturation)) not in chain(*COLORS.values()):
                    raise Refused(400)
                shown = {"hue": hue, "saturation": saturation, "unmapped_hue": hue, "unmapped_saturation": saturation}
                parts["colorcontrol"] |= {"@current_mode": 1, "temperature": ""} | shown
            case "setcolortemperature", {"temperature": kelvin}:
                shown = dict.fromkeys(("hue", "saturation", "unmapped_hue", "unmapped_saturation"), "")
                parts["colorcontrol"] |= {"@current_mode": 4, "temperature": kelvin} | shown
            case _:
                raise Refused(400)
        return b"1"


def _color_defaults() -> bytes:
    defaults = Element("colordefaults")
    colors = SubElement(defaults, "hsdefaults")
    for name, tones in COLORS.items():
        color = SubElement(colors, "hs")
        _fill(color, {"name": name})
        for hue, saturation in tones:
            SubElement(color, "color", {"hue": str(hue), "sat": str(saturation), "val": "230"})
    whites = SubElement(defaults, "temperaturedefaults")
    for kelvin in WHITES:
        SubElement(whites, "temp", {"value": str(kelvin)})
    return tostring(defaults)


def _certificate() -> tuple[ssl.SSLContext, str]:
    """A box makes its certificate itself. Its fingerprint comes with it."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fritz.box")])
    names: Sequence[x509.GeneralName] = [x509.IPAddress(ip_address("127.0.0.1"))]
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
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
