import asyncio
import base64
import hashlib
import hmac
import json
from collections.abc import Mapping
from functools import partial
from typing import Any

PORT = 38899
PUSH_PORT = 38900

NOT_FOUND = {"code": -32601, "message": "Method not found"}
INVALID_PARAMS = {"code": -32602, "message": "Invalid params"}
SECURITY = {"code": -32605, "message": "Security error"}

COLORS = ("r", "g", "b", "c", "w")
MODES = {"r": COLORS, "temp": ("temp",), "sceneId": ("sceneId", "speed")}


class Device(asyncio.DatagramProtocol):
    """A WiZ device that answers JSON over UDP and pushes its state to the one that registered."""

    module = "ESP01_SHRGB_03"
    firmware = "1.25.0"
    model: Mapping[str, Any] | None = None
    user: Mapping[str, Any] | None = None
    first_pilot: Mapping[str, Any] = {}
    milliwatts: int | None = None

    def __init__(self, mac: str = "a8bb5006033d", key: str | None = None) -> None:
        self.mac = mac
        self.key = None if key is None else bytes.fromhex(key)
        self.pilot = {"state": False, "sceneId": 0, "temp": 2700, "dimming": 100, **self.first_pilot}
        self.commands: list[dict[str, Any]] = []
        self.is_silent = False
        self.lag: float = 0
        self.phone: str | None = None

    async def listen(self, address: str = "127.0.0.1", port: int = 0) -> int:
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: self, local_addr=(address, port)
        )
        self.transport = transport
        return self.transport.get_extra_info("sockname")[1]

    def close(self) -> None:
        self.transport.close()

    def change(self, **values: Any) -> None:
        """Something else than the plugin changed the device: the app, a remote control or a motion sensor."""
        self._set(values)
        self._push()

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        if self.is_silent:
            return
        request = json.loads(data)
        method, params = request["method"], request.get("params", {})
        content = self._refusal(request, params) if method == "setPilot" else None
        answer = {"error": content} if content else self._answer(method, params)
        self.transport.sendto(json.dumps({"method": method, "env": "pro", **answer}).encode(), addr)

    def _refusal(self, request: dict[str, Any], params: dict[str, Any]) -> dict[str, Any] | None:
        if self.key is None:
            return None
        if "sigTs" not in params:
            return INVALID_PARAMS
        signed = json.dumps(params, separators=(",", ":")).encode()
        signature = base64.b64encode(hmac.digest(self.key, signed, hashlib.sha256)).decode()
        return None if request.get("hmac") == signature else SECURITY

    def _answer(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        match method:
            case "getSystemConfig":
                return {"result": {"mac": self.mac, "moduleName": self.module, "fwVersion": self.firmware}}
            case "getModelConfig" if self.model is not None:
                return {"result": self.model}
            case "getUserConfig" if self.user is not None:
                return {"result": self.user}
            case "getPilot":
                return {"result": self._pilot()}
            case "getPower" if self.milliwatts is not None:
                return {"result": {"power": self.milliwatts}}
            case "registration":
                self.phone = params["phoneIp"] if params["register"] else None
                return {"result": {"mac": self.mac, "success": True}}
            case "setPilot":
                wanted = {name: value for name, value in params.items() if name != "sigTs"}
                self.commands.append(wanted)
                asyncio.get_running_loop().call_later(self.lag, partial(self.change, **{"src": "udp"} | wanted))
                return {"result": {"success": True}}
            case _:
                return {"error": NOT_FOUND}

    def _set(self, values: dict[str, Any]) -> None:
        for mode in MODES:
            if mode in values:
                for name in {name for names in MODES.values() for name in names}:
                    self.pilot.pop(name, None)
        self.pilot = {"sceneId": 0} | self.pilot | values

    def _pilot(self) -> dict[str, Any]:
        return {"mac": self.mac, "rssi": -62, **self.pilot}

    def _push(self) -> None:
        if self.phone is None or self.is_silent:
            return
        meter = {} if self.milliwatts is None else {"pc": self.milliwatts}
        message = {"method": "syncPilot", "env": "pro", "params": self._pilot() | meter}
        self.transport.sendto(json.dumps(message).encode(), (self.phone, PUSH_PORT))


class ColorLight(Device):
    model: Mapping[str, Any] | None = {"wcr": 30, "nowc": 1, "cctRange": [2200, 2700, 4800, 6500], "minDimLevel": 10}
    first_pilot: Mapping[str, Any] = {"r": 255, "g": 127, "b": 0, "c": 0, "w": 0, "temp": 0, "dimming": 13}


class WhiteLight(Device):
    """Firmware from before 1.22, which has no model configuration."""

    module = "ESP14_SHTW1C_01"
    firmware = "1.18.0"
    user: Mapping[str, Any] | None = {"dftDim": 100, "whiteRange": [2700, 6500], "extRange": [2700, 6500]}


class DimmableLight(Device):
    module = "ESP05_SHDW_21"
    model: Mapping[str, Any] | None = {"wcr": 20, "nowc": 1, "cctRange": [2700, 2700, 2700, 2700]}


class Plug(Device):
    module = "ESP25_SOCKET_01"
    firmware = "1.26.2"
    model: Mapping[str, Any] | None = {"wcr": 20, "nowc": 2, "cctRange": [2700, 2700, 2700, 2700]}


class CeilingFan(Device):
    module = "ESP03_FANDIMS_31"
    firmware = "1.31.32"
    model: Mapping[str, Any] | None = {"wcr": 20, "nowc": 1, "cctRange": [2700, 2700, 2700, 2700], "fanSpeed": 6}
    first_pilot: Mapping[str, Any] = {"fanState": 0, "fanMode": 1, "fanSpeed": 3, "fanRevrs": 0}
