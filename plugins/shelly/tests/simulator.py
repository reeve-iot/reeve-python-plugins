import asyncio
import copy
import hashlib
import json
from typing import Any

from aiohttp import web

MAC = "AABBCCDDEEFF"
NONCE = "1766650000"
METER = {"apower": 12.5, "voltage": 231.4, "current": 0.054, "aenergy": {"total": 1500.0, "minute_ts": 1766650020}}

type Component = tuple[str, dict[str, Any], dict[str, Any]]
"""The key of a component, its status and its configuration."""


def component(key: str, status: dict[str, Any], **config: Any) -> Component:
    channel = {"id": int(key.partition(":")[2])} if ":" in key else {}
    return key, channel | status, channel | {"name": None} | config


def switch(channel: int, *, has_meter: bool = False, **config: Any) -> Component:
    status = {"output": False, "source": "init", "temperature": {"tC": 41.2, "tF": 106.2}}
    return component(f"switch:{channel}", status | (METER if has_meter else {}), **config)


def cover(channel: int = 0, *, is_calibrated: bool = True, has_slats: bool = False, **config: Any) -> Component:
    status: dict[str, Any] = {"state": "stopped", "pos_control": is_calibrated, "last_direction": None, **METER}
    if is_calibrated:
        status |= {"state": "open", "current_pos": 100, "target_pos": None}
    if has_slats:
        status["slat_pos"] = 50
    return component(f"cover:{channel}", status, slat={"enable": has_slats}, **config)


def light(kind: str, channel: int = 0, **status: Any) -> Component:
    values: dict[str, Any] = {"output": True, "brightness": 40}
    if kind in ("rgb", "rgbw", "rgbcct"):
        values["rgb"] = [255, 128, 0]
    if kind == "rgbw":
        values["white"] = 20
    if kind in ("cct", "rgbcct"):
        values["ct"] = 3000
    if kind == "rgbcct":
        values["mode"] = "rgb"
    return component(f"{kind}:{channel}", values | status)


def button(channel: int, name: str | None = None) -> Component:
    return component(f"input:{channel}", {"state": None}, type="button", enable=True, name=name)


class Device:
    """A Shelly device: its page `/shelly` and its RPC over a WebSocket, at a free port of this computer."""

    def __init__(
        self,
        *components: Component,
        name: str | None = "Hall",
        mac: str = MAC,
        password: str | None = None,
        firmware: str = "20250508-110823/1.6.1-g8dbd358",
        wakeup_period: int = 0,
        consumption_types: list[str] | None = None,
    ) -> None:
        self.mac = mac
        self.password = password
        self.about: dict[str, Any] = {
            "name": name,
            "id": f"shelly2pmg3-{mac.lower()}",
            "mac": mac,
            "slot": 0,
            "model": "S3SW-002P16EU",
            "gen": 3,
            "fw_id": firmware,
            "ver": "1.6.1",
            "app": "S2PMG3",
        }
        system = {"device": {"name": name, "mac": mac}, "ui_data": {"consumption_types": consumption_types}}
        self.config: dict[str, Any] = {"sys": system}
        self.status: dict[str, Any] = {"sys": {"mac": mac, "uptime": 381}}
        if wakeup_period:
            self.status["sys"]["wakeup_period"] = wakeup_period
        self.fit(*components)
        self.port = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.refusals = 0
        self.connections = 0
        self.failure: dict[str, Any] | None = None
        self.goes_on = asyncio.Event()
        self.goes_on.set()
        self.sockets: set[web.WebSocketResponse] = set()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    @property
    def identity(self) -> dict[str, Any]:
        return self.about | {"auth_en": bool(self.password), "auth_domain": self.about["id"] if self.password else None}

    def fit(self, *components: Component) -> None:
        """Gives the device these components instead of the ones it has, as another profile does."""
        self.config = {"sys": self.config["sys"]}
        self.status = {"sys": self.status["sys"]}
        for key, status, config in copy.deepcopy(components):
            self.status[key], self.config[key] = status, config

    async def listen(self) -> None:
        """Answers at a free port, and after `close` at the same one again."""
        app = web.Application()
        app.router.add_get("/shelly", self._about)
        app.router.add_get("/rpc", self._websocket)
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", self.port)
        await site.start()
        self.port = self.runner.addresses[0][1]

    async def close(self) -> None:
        self.goes_on.set()
        await self.drop()
        await self.runner.cleanup()

    async def drop(self) -> None:
        for socket in list(self.sockets):
            await socket.close()

    async def change(self, key: str, **values: Any) -> None:
        """Tells what changed, for example because somebody used the button at the device."""
        self.status[key] |= values
        await self._notify("NotifyStatus", {key: {"id": self.status[key].get("id")} | values})

    async def happen(self, component: str, event: str, **details: Any) -> None:
        channel = {"id": int(component.partition(":")[2])} if ":" in component else {}
        await self._notify("NotifyEvent", {"events": [{"component": component, "event": event} | channel | details]})

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        message = {"src": self.about["id"], "dst": "client", "method": method, "params": {"ts": 1766650001.5} | params}
        for socket in list(self.sockets):
            await socket.send_json(message)

    async def _about(self, request: web.Request) -> web.StreamResponse:
        return web.json_response(self.identity)

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        self.connections += 1
        self.sockets.add(socket)
        try:
            async for message in socket:
                await self._answer(socket, json.loads(message.data))
        finally:
            self.sockets.discard(socket)
        return socket

    async def _answer(self, socket: web.WebSocketResponse, frame: dict[str, Any]) -> None:
        await self.goes_on.wait()
        method: str = frame["method"]
        params: dict[str, Any] = frame.get("params") or {}
        reply: dict[str, Any] = {"id": frame["id"], "src": self.about["id"], "dst": frame["src"]}
        if method != "Shelly.GetDeviceInfo" and not self._is_admitted(frame.get("auth")):
            challenge = {"auth_type": "digest", "nonce": NONCE, "nc": 1, "realm": self.about["id"]}
            error = {"code": 401, "message": json.dumps(challenge | {"algorithm": "SHA-256"})}
            await socket.send_json(reply | {"error": error})
            return
        if (error := self._problem(method, params)) is not None:
            await socket.send_json(reply | {"error": error})
            return
        changes = self._carry_out(method, params)
        await socket.send_json(reply | {"result": self._result(method, params)})
        if changes:
            await self.change(f"{method.partition('.')[0].lower()}:{params['id']}", **changes)

    def _is_admitted(self, login: dict[str, Any] | None) -> bool:
        if not self.password:
            return True
        if login is None:
            return False
        secret = _hash(f"admin:{self.about['id']}:{self.password}")
        uri = _hash("dummy_method:dummy_uri")
        wanted = _hash(f"{secret}:{NONCE}:{login['nc']}:{login['cnonce']}:auth:{uri}")
        self.refusals += login["response"] != wanted
        return login["response"] == wanted

    def _problem(self, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        kind, _, action = method.partition(".")
        if kind == "Shelly" or action == "GetStatus":
            return None
        if self.failure is not None:
            return self.failure
        if f"{kind.lower()}:{params['id']}" not in self.status:
            return {"code": 404, "message": f"No handler for {method}"}
        return None

    def _carry_out(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        kind, _, action = method.partition(".")
        if kind == "Shelly" or action == "GetStatus":
            return {}
        self.calls.append((method, params))
        changes = {key: value for key, value in params.items() if key not in ("id", "transition_duration")}
        match kind, action:
            case "Cover", "GoToPosition":
                return {
                    name: changes[key] for key, name in (("pos", "current_pos"), ("slat_pos",) * 2) if key in changes
                }
            case "Cover", "Open":
                return {"state": "opening"}
            case "Cover", "Close":
                return {"state": "closing"}
            case "Cover", _:
                return {"state": "stopped"}
            case _:
                return {"output" if key == "on" else key: value for key, value in changes.items()}

    def _result(self, method: str, params: dict[str, Any]) -> Any:
        match method:
            case "Shelly.GetDeviceInfo":
                return self.identity
            case "Shelly.GetConfig":
                return self.config
            case "Shelly.GetStatus":
                return self.status
            case "Shelly.GetComponents":
                return {"components": [], "cfg_rev": 1, "offset": 0, "total": 0}
            case "Cover.GetStatus":
                return self.status[f"cover:{params['id']}"]
            case _:
                return None if method.startswith("Cover") else {"was_on": False}


class Stranger(Device):
    """Something else that answers over HTTP, with the same at every address."""

    def __init__(self, answer: Any) -> None:
        super().__init__()
        self.answer = answer

    async def _about(self, request: web.Request) -> web.StreamResponse:
        return web.Response(text=self.answer) if isinstance(self.answer, str) else web.json_response(self.answer)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()
