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

    def __init__(self, name, identity, login=None):
        self.name = name
        self.identity = identity
        self.login = login
        self.requests = []
        self.port = None

    async def listen(self, port=0):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", self.port or port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        self.server.close_clients()
        await self.server.wait_closed()

    def answer(self, method, path, body) -> dict[str, Any] | None:
        return None

    def _device(self):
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

    def _reply(self, method, path, body, authorization):
        if self.login is not None and authorization != "Basic " + base64.b64encode(self.login.encode()).decode():
            return "401 Unauthorized", {}
        if (method, path) == ("GET", "/api/device/state"):
            return "200 OK", self._device()
        self.requests.append(f"{method} {path}" + (f" {body}" if body else ""))
        content = self.answer(method, path, body)
        return ("404 Not Found", {}) if content is None else ("200 OK", content)

    async def _serve(self, reader, writer):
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

    def answer(self, method, path, body) -> dict[str, Any] | None:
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

    def _move(self, position):
        if position != self.position:
            self.state = MOVING_UP if position < self.position else MOVING_DOWN
            self.position = position
            asyncio.get_running_loop().call_later(TRAVEL_SECONDS, self._arrive)

    def _arrive(self):
        if self.state != STOPPED:
            self.state = {0: OPEN, 100: CLOSED}.get(self.position, STOPPED)

    def _shutter(self, extended):
        position = {"position": self.position, "tilt": self.tilt}
        shutter = {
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

    def __init__(self, *arguments, **options):
        super().__init__(*arguments, **options)
        self.relays = [0, 1]

    def answer(self, method, path, body) -> dict[str, Any] | None:
        if path == "/state/extended":
            return self._relays() | {
                "powerMeasuring": {"enabled": 1, "powerConsumption": [{"periodS": 3600, "value": 0.137}]},
                "sensors": [{"type": "activePower", "value": 40 * sum(self.relays), "trend": 0, "state": 2}],
            }
        if match := re.fullmatch(r"/s/([01])/([01])", path):
            self.relays[int(match[1])] = int(match[2])
            return self._relays()
        return None

    def _relays(self):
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

    def answer(self, method, path, body) -> dict[str, Any] | None:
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

    def answer(self, method, path, body) -> dict[str, Any] | None:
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


class MultiSensor(Product):
    type = "multiSensor"
    product = "floodSensor"
    api_level = "20220114"

    def __init__(self, *arguments, **options):
        super().__init__(*arguments, **options)
        self.sensors = [
            {"id": 0, "type": "temperature", "value": 2187, "trend": 1, "state": 2, "name": "Air"},
            {"id": 1, "type": "humidity", "value": 4615, "trend": 0, "state": 2, "name": "Air"},
            {"id": 2, "type": "flood", "value": 0, "trend": 0, "state": 2, "name": "Floor"},
            {"id": 3, "type": "temperature", "value": 0, "trend": 0, "state": 3, "name": "Broken probe"},
        ]

    def answer(self, method, path, body) -> dict[str, Any] | None:
        return {"multiSensor": {"sensors": self.sensors}} if path in ("/state", "/state/extended") else None
