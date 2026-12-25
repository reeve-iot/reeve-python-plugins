import asyncio
import base64
import json
import re
from typing import Any

TRAVEL_SECONDS = 2
MOVING_DOWN, MOVING_UP, STOPPED, CLOSED, OPEN = range(5)


class Product:
    type = ""
    product = ""
    api_level = ""
    server: asyncio.Server

    def __init__(self, name: str, identity: str, login: str | None = None) -> None:
        self.name = name
        self.identity = identity
        self.login = login
        self.commands: list[str] = []
        self.port = 0

    async def listen(self) -> None:
        """Answers at a free port, and after `close` at the same one again."""
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        self.server.close()
        self.server.close_clients()
        await self.server.wait_closed()

    def answer(self, method: str, path: str, body: str) -> dict[str, Any] | None:
        return None

    def _device(self) -> dict[str, Any]:
        return {
            "device": {
                "deviceName": self.name,
                "type": self.type,
                "product": self.product or self.type,
                "apiLevel": self.api_level,
                "hv": "0.1",
                "fv": "0.1022",
                "id": self.identity,
                "ip": "127.0.0.1",
            }
        }

    def _reply(self, method: str, path: str, body: str, authorization: str | None) -> tuple[str, dict[str, Any]]:
        if self.login is not None and authorization != "Basic " + base64.b64encode(self.login.encode()).decode():
            return "401 Unauthorized", {}
        if (method, path) == ("GET", "/api/device/state"):
            return "200 OK", self._device()
        if "state" not in path:
            self.commands.append(f"{method} {path}" + (f" {body}" if body else ""))
        content = self.answer(method, path, body)
        return ("404 Not Found", {}) if content is None else ("200 OK", content)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode()
                method, path, _ = head.split(" ", 2)
                headers = {
                    name.lower(): value.strip()
                    for name, value in (line.split(":", 1) for line in head.split("\r\n")[1:] if line)
                }
                body = (await reader.readexactly(int(headers.get("content-length", 0)))).decode()
                status, content = self._reply(method, path, body, headers.get("authorization"))
                payload = json.dumps(content).encode()
                head = f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
                writer.write(head.encode() + payload)
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            writer.close()


class ShutterBox(Product):
    type = "shutterBox"
    api_level = "20180604"
    position = 100
    tilt = 100
    state = CLOSED

    def answer(self, method: str, path: str, body: str) -> dict[str, Any] | None:
        if path in ("/api/shutter/state", "/api/shutter/extended/state"):
            return self._shutter(path.endswith("extended/state"))
        if path == "/s/u":
            self._move(0)
        elif path == "/s/d":
            self._move(100)
        elif path == "/s/s":
            self.state = STOPPED
        elif match := re.fullmatch(r"/s/p/(\d+)", path):
            self._move(int(match[1]))
        elif match := re.fullmatch(r"/s/t/(\d+)", path):
            self.tilt = int(match[1])
        else:
            return None
        return self._shutter(False)

    def _move(self, position: int) -> None:
        if position != self.position:
            self.state = MOVING_UP if position < self.position else MOVING_DOWN
            self.position = position
            asyncio.get_running_loop().call_later(TRAVEL_SECONDS, self._arrive)

    def _arrive(self) -> None:
        if self.state != STOPPED:
            self.state = {0: OPEN, 100: CLOSED}.get(self.position, STOPPED)

    def _shutter(self, extended: bool) -> dict[str, Any]:
        position = {"position": self.position, "tilt": self.tilt}
        shutter: dict[str, Any] = {
            "state": self.state,
            "currentPos": position,
            "desiredPos": position,
            "favPos": {"position": 50, "tilt": 0},
        }
        if extended:
            shutter |= {"controlType": 3, "calibrationParameters": {"isCalibrated": 1, "maxTiltTimeMs": 1500}}
        return {"shutter": shutter}


class SwitchBoxD(Product):
    type = "switchBoxD"
    api_level = "20200831"

    def __init__(self, name: str, identity: str) -> None:
        super().__init__(name, identity)
        self.relays = [0, 1]

    def answer(self, method: str, path: str, body: str) -> dict[str, Any] | None:
        if path == "/state/extended":
            return self._relays() | {
                "powerMeasuring": {"enabled": 1, "powerConsumption": [{"periodS": 3600, "value": 0.137}]},
                "sensors": [{"type": "activePower", "value": 40 * sum(self.relays), "trend": 0, "state": 2}],
            }
        if match := re.fullmatch(r"/s/([01])/([01])", path):
            self.relays[int(match[1])] = int(match[2])
            return self._relays()
        return None

    def _relays(self) -> dict[str, Any]:
        return {
            "relays": [
                {"relay": relay, "state": state, "stateAfterRestart": 0, "name": name}
                for relay, (state, name) in enumerate(zip(self.relays, ("Kitchen", "Hall"), strict=True))
            ]
        }


class DimmerBox(Product):
    type = "dimmerBox"
    api_level = "20170829"
    brightness = 0

    def answer(self, method: str, path: str, body: str) -> dict[str, Any] | None:
        if (method, path) == ("POST", "/api/dimmer/set"):
            self.brightness = json.loads(body)["dimmer"]["desiredBrightness"]
        elif path != "/api/dimmer/state":
            return None
        return {
            "dimmer": {
                "loadType": 7,
                "currentBrightness": self.brightness,
                "desiredBrightness": self.brightness,
                "temperature": 31,
                "overloaded": False,
                "overheated": False,
            }
        }


class LightBox(Product):
    type = "wLightBox"
    api_level = "20200229"
    color = "00ff8000"

    def answer(self, method: str, path: str, body: str) -> dict[str, Any] | None:
        if (method, path) == ("POST", "/api/rgbw/set"):
            self.color = json.loads(body)["rgbw"]["desiredColor"]
        elif path not in ("/api/rgbw/state", "/api/rgbw/extended/state"):
            return None
        return {
            "rgbw": {
                "colorMode": 1,
                "effectID": 0,
                "desiredColor": self.color,
                "currentColor": self.color,
                "lastOnColor": "00ff8000",
                "durationsMs": {"colorFade": 1000, "effectFade": 1500, "effectStep": 2000},
                "effectsNames": {"0": "NONE", "1": "FADE"},
            }
        }


class GateBox(Product):
    type = "gateBox"
    api_level = "20200831"
    position = 0

    def answer(self, method: str, path: str, body: str) -> dict[str, Any] | None:
        if path == "/s/p":
            self.position = 0 if self.position == 100 else 100
        elif path == "/s/s":
            self.position = 50
        elif path != "/state/extended":
            return None
        return {"gate": {"currentPos": self.position, "openCloseMode": 0, "gateType": 1, "extraButtonType": 1}}


class MultiSensor(Product):
    type = "multiSensor"
    api_level = "20230606"
    broken = 3

    def __init__(self, name: str, identity: str, *readings: tuple[str, int]) -> None:
        super().__init__(name, identity)
        self.sensors: list[dict[str, Any]] = [
            {"id": number, "type": kind, "value": value, "trend": 0, "state": 2, "name": ""}
            for number, (kind, value) in enumerate(readings)
        ]

    def answer(self, method: str, path: str, body: str) -> dict[str, Any] | None:
        return {"multiSensor": {"sensors": self.sensors}} if path in ("/state", "/state/extended") else None
