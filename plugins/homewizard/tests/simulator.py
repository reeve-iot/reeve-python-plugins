import asyncio
import json
import secrets
from typing import Any

from authority import Authority

HTTP, HTTPS = 80, 443
MAKER = Authority()
PORTS: dict[int, int] = {}
"""Where the ports of the device are on this computer, on which no test may listen at the real ones."""

V1_NAMES = {
    "energy_": "total_power_",
    "power_": "active_power_",
    "voltage_": "active_voltage_",
    "current_": "active_current_",
}

type Reply = tuple[int, dict[str, Any]]


class Device:
    """A HomeWizard device. It has API v1, unless that is turned off in the app, and API v2 when `has_v2` says so."""

    product_type = ""
    product_name = ""
    certificate_id = ""

    def __init__(
        self,
        measurement: dict[str, Any],
        *,
        serial: str = "5c2faf000001",
        has_v2: bool = False,
        authority: Authority = MAKER,
    ) -> None:
        self.measurement = measurement
        self.serial = serial
        self.has_v2 = has_v2
        self.authority = authority
        self.is_v1_on = True
        self.is_button_pressed = False
        self.tokens: dict[str, str] = {}
        self.system: dict[str, Any] = {"wifi_ssid": "Home", "wifi_rssi_db": -60, "cloud_enabled": True}
        self.commands: list[dict[str, Any]] = []
        self.servers: list[asyncio.Server] = []

    def token(self) -> str:
        """Gives a token without the button, for a device that was paired before the test."""
        self.tokens["local/before"] = token = secrets.token_hex(16).upper()
        return token

    async def listen(self) -> None:
        await self._listen(HTTP)
        if self.has_v2:
            await self._listen(HTTPS)

    async def close(self) -> None:
        for server in self.servers:
            server.close()
            server.close_clients()
            await server.wait_closed()
        self.servers.clear()
        PORTS.clear()

    async def _listen(self, port: int) -> None:
        is_v2 = port == HTTPS
        context = self.authority.server(f"appliance/{self.certificate_id}/{self.serial}") if is_v2 else None

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await self._serve(reader, writer, is_v2)

        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
        self.servers.append(server)
        PORTS[port] = server.sockets[0].getsockname()[1]

    def _about(self, api_version: str) -> dict[str, Any]:
        return {
            "product_type": self.product_type,
            "product_name": self.product_name,
            "serial": self.serial,
            "firmware_version": "6.00",
            "api_version": api_version,
        }

    def _v1(self, method: str, path: str, body: dict[str, Any]) -> Reply:
        if not self.is_v1_on:
            return 403, {"error": {"id": 202, "description": "API not enabled"}}
        match method, path:
            case "GET", "/api":
                return 200, self._about("v1")
            case "GET", "/api/v1/data":
                return 200, {"wifi_ssid": "Home", "wifi_strength": 80} | {
                    _v1_name(name): value for name, value in self.measurement.items()
                }
            case "GET", "/api/v1/state" if "power_on" in self.system:
                return 200, {name: self.system[name] for name in ("power_on", "switch_lock")}
            case "PUT", "/api/v1/state" if "power_on" in self.system:
                return 200, self._set(body)
            case _:
                return 404, {}

    def _v2(self, method: str, path: str, body: dict[str, Any], authorization: str | None) -> Reply:
        if (method, path) == ("POST", "/api/user"):
            if not self.is_button_pressed:
                return 403, {"error": {"code": "user:creation-not-enabled"}}
            self.tokens[body["name"]] = token = secrets.token_hex(16).upper()
            return 200, {"token": token, "name": body["name"]}
        if authorization not in [f"Bearer {token}" for token in self.tokens.values()]:
            return 401, {"error": {"code": "user:unauthorized"}}
        match method, path:
            case "GET", "/api":
                return 200, self._about("2.3.0")
            case "GET", "/api/measurement":
                return 200, self.measurement
            case "GET", "/api/system":
                return 200, self.system
            case "PUT", "/api/system":
                return 200, self._set(body)
            case _:
                return 404, {"error": {"code": "request:not-found"}}

    def _set(self, values: dict[str, Any]) -> dict[str, Any]:
        self.commands.append(values)
        self.system |= values
        return values

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, is_v2: bool) -> None:
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode()
                method, path, _ = head.split(" ", 2)
                headers = {
                    name.lower(): value.strip()
                    for name, value in (line.split(":", 1) for line in head.split("\r\n")[1:] if line)
                }
                content = await reader.readexactly(int(headers.get("content-length", 0)))
                body: dict[str, Any] = json.loads(content or b"{}")
                if is_v2:
                    status, answer = self._v2(method, path, body, headers.get("authorization"))
                else:
                    status, answer = self._v1(method, path, body)
                payload = json.dumps(answer).encode()
                head = (
                    f"HTTP/1.1 {status} -\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
                )
                writer.write(head.encode() + payload)
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            writer.close()


class P1Meter(Device):
    product_type = "HWE-P1"
    product_name = "P1 meter"
    certificate_id = "p1dongle"


class EnergySocket(Device):
    product_type = "HWE-SKT"
    product_name = "Energy Socket"
    certificate_id = "energysocket"

    def __init__(self, measurement: dict[str, Any], **options: Any) -> None:
        super().__init__(measurement, **options)
        self.system |= {"power_on": False, "switch_lock": False}


class ThreePhaseMeter(Device):
    product_type = "HWE-KWH3"
    product_name = "kWh meter"
    certificate_id = "energymeter"


class WaterMeter(Device):
    product_type = "HWE-WTR"
    product_name = "Watermeter"
    certificate_id = "watermeter"


class Battery(Device):
    product_type = "HWE-BAT"
    product_name = "Plug-In Battery"
    certificate_id = "battery"


def _v1_name(name: str) -> str:
    return next((new + name.removeprefix(old) for old, new in V1_NAMES.items() if name.startswith(old)), name)
