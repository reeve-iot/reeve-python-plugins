import asyncio
import copy
import time
from typing import Any

from aiohttp import WSMsgType, web

EFFECTS = ["Solid", "Blink", "RSVD", "Breathe", "Rainbow"]
RELAY, RGB, WHITE, RGBW, RGB_CCT, RGBW_CCT, WHITE_CCT = 0, 1, 2, 3, 5, 7, 6
WIFI = {"bssid": "AA:AA:AA:AA:AA:BB", "rssi": -44, "signal": 100, "channel": 11}


def segment(number: int, name: str = "", color: list[int] | None = None) -> dict[str, Any]:
    off = [0] * len(color or [0, 0, 0])
    return {
        "id": number,
        "start": number * 30,
        "stop": number * 30 + 30,
        "len": 30,
        "grp": 1,
        "spc": 0,
        "of": 0,
        "on": True,
        "frz": False,
        "bri": 255,
        "cct": 127,
        "set": 0,
        "n": name,
        "col": [color or [255, 160, 0], off, off],
        "fx": 0,
        "sx": 128,
        "ix": 128,
        "pal": 0,
        "sel": number == 0,
        "rev": False,
        "mi": False,
    }


class Controller:
    """A WLED device: its JSON interface over HTTP and its WebSocket, at a free port of this computer."""

    def __init__(self, *segments: dict[str, Any], capabilities: int = RGB, version: str = "0.15.0") -> None:
        self.capabilities = capabilities
        self.version = version
        self.has_websocket = True
        self.refuses_websocket = False
        self.sensors: dict[str, Any] = {}
        self.requests: list[str] = []
        self.commands: list[dict[str, Any]] = []
        self.sockets: set[web.WebSocketResponse] = set()
        self.connected = asyncio.Event()
        self.port = 0
        self.started = time.time() - 1000
        self.state: dict[str, Any] = {
            "on": True,
            "bri": 255,
            "transition": 7,
            "ps": -1,
            "pl": -1,
            "nl": {"on": False, "dur": 60, "mode": 1, "tbri": 0, "rem": -1},
            "udpn": {"send": False, "recv": True, "sgrp": 1, "rgrp": 1},
            "lor": 0,
            "mainseg": 0,
            "seg": list(segments or [segment(0)]),
        }

    @property
    def info(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "ver": self.version,
            "vid": 2412100,
            "leds": {
                "count": 30 * len(self.state["seg"]),
                "pwr": 536,
                "fps": 5,
                "maxpwr": 850,
                "maxseg": 32,
                "seglc": [self.capabilities] * len(self.state["seg"]),
                "lc": self.capabilities,
            },
            "name": "Desk",
            "udpport": 21324,
            "live": False,
            "ws": len(self.sockets) if self.has_websocket else -1,
            "fxcount": len(EFFECTS),
            "palcount": 2,
            "cpalcount": 0,
            "wifi": WIFI,
            "fs": {"u": 12, "t": 983, "pmt": 0},
            "arch": "esp32",
            "uptime": int(time.time() - self.started),
            "brand": "WLED",
            "product": "FOSS",
            "mac": "aabbccddeeff",
            "ip": "127.0.0.1",
        }
        return info | ({"sensor": self.sensors} if self.sensors else {})

    async def listen(self) -> None:
        """Answers at a free port, and after `close` at the same one again."""
        app = web.Application()
        app.router.add_get("/ws", self._websocket)
        app.router.add_post("/json/state", self._command)
        app.router.add_get("/{path:.*}", self._read)
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", self.port)
        await site.start()
        self.port = self.runner.addresses[0][1]

    async def close(self) -> None:
        await self.drop()
        await self.runner.cleanup()

    async def drop(self) -> None:
        """Closes the WebSockets and still answers over HTTP."""
        self.connected.clear()
        for socket in list(self.sockets):
            await socket.close()

    async def change(self, **state: Any) -> None:
        """Somebody uses the button of the device or its own page: every WebSocket gets the new state."""
        self._apply(state)
        await self._push()

    async def send_text(self, text: str) -> None:
        """Sends the text over every WebSocket and waits until they are closed."""
        self.connected.clear()
        for socket in list(self.sockets):
            await socket.send_str(text)

    async def _push(self) -> None:
        for socket in list(self.sockets):
            await socket.send_json({"state": self.state, "info": self.info})

    def _apply(self, change: dict[str, Any]) -> None:
        changes = copy.deepcopy(change)
        if "enabled" in changes.get("AudioReactive", {}):
            self.state["AudioReactive"] = {"on": changes.pop("AudioReactive")["enabled"]}
        for wanted in changes.pop("seg", []):
            known = next((known for known in self.state["seg"] if known["id"] == wanted["id"]), None)
            if known is None:
                self.state["seg"].append(segment(wanted["id"]) | wanted)
            elif wanted.get("stop") == 0:
                self.state["seg"].remove(known)
            else:
                colors = wanted.pop("col", [])
                known |= wanted
                known["col"][: len(colors)] = colors
        self.state |= {key: value for key, value in changes.items() if key not in ("v", "tt")}

    async def _command(self, request: web.Request) -> web.Response:
        command = await request.json()
        self.commands.append({key: value for key, value in command.items() if key != "v"})
        self._apply(command)
        response = web.json_response(self.state if command.get("v") else {"success": True})
        await self._push()
        return response

    async def _read(self, request: web.Request) -> web.Response:
        self.requests.append(request.path)
        match request.path:
            case "/json":
                content: Any = {
                    "state": self.state,
                    "info": self.info,
                    "effects": EFFECTS,
                    "palettes": ["Default", "Party"],
                }
            case "/json/si":
                content = {"state": self.state, "info": self.info}
            case "/json/effects":
                content = EFFECTS
            case "/json/palettes":
                content = ["Default", "Party"]
            case "/json/fxdata":
                content = ["", "!,Duty cycle;!,!;!;01", "", "!;!,!;!;01", "!,Size;;!"]
            case "/json/cfg":
                output = {"start": 0, "len": 30, "type": 22}
                content = {"hw": {"led": {"total": 30, "cct": False, "cr": False, "cb": 0, "ins": [output]}}}
            case "/presets.json":
                content = {"0": {}}
            case _:
                raise web.HTTPNotFound
        return web.json_response(content)

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        self.requests.append(request.path)
        if self.refuses_websocket or not self.has_websocket:
            raise web.HTTPNotFound
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        self.sockets.add(socket)
        try:
            await socket.send_json({"state": self.state, "info": self.info})
            self.connected.set()
            async for message in socket:
                if message.type == WSMsgType.TEXT and message.json().get("v"):
                    await socket.send_json({"state": self.state, "info": self.info})
        finally:
            self.sockets.discard(socket)
        return socket


class Toaster(Controller):
    """A device of another maker, with one answer at every address, or the page of its error 404 for `None`."""

    def __init__(self, answer: Any) -> None:
        super().__init__()
        self.answer = answer

    async def _read(self, request: web.Request) -> web.Response:
        if self.answer is None:
            raise web.HTTPNotFound
        return web.Response(text=self.answer) if isinstance(self.answer, str) else web.json_response(self.answer)
