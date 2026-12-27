import asyncio
import secrets
from contextlib import suppress
from typing import Any

from aiohttp import WSMsgType, web

from certificate import self_signed

WS, WSS, WAKE_ON_LAN = 3000, 3001, 9
PORTS: dict[int, int] = {}
"""Where the ports of the TV are on this computer, on which no test may listen at the real ones."""
WOKEN: list[str] = []
"""The addresses that packets of Wake-on-LAN were sent to."""

POWER = "com.webos.service.tvpower/power/getPowerState"
APP = "com.webos.applicationManager/getForegroundAppInfo"
APPS = "com.webos.applicationManager/listLaunchPoints"
INPUTS = "tv/getExternalInputList"
VOLUME = "audio/getVolume"
MUTE = "audio/getStatus"
SOUND_OUTPUT = "com.webos.service.apiadapter/audio/getSoundOutput"
MEDIA = "com.webos.media/getForegroundAppInfo"
CHANNELS = "tv/getChannelList"
CHANNEL = "tv/getCurrentChannel"
PROGRAM = "tv/getChannelProgramInfo"

LIVE_TV = "com.webos.app.livetv"
DEVICE_ID = "7d1f8a4e-55f0-4d0c-9c1e-2b1f0c9d3a11"
WIRED_MAC, WIFI_MAC = "AA:BB:CC:00:00:01", "AA:BB:CC:00:00:02"
CERTIFICATE = self_signed()

ID = "3f2b8f0e-5d0c-4a55-9d53-5a8f2a6c1c11"
INFO = {
    "scope": "Instance",
    "replicaId": "one",
    "isMultiReplica": False,
    "grantedPermissions": ["settings"],
    "allDeviceTypes": True,
    "deviceTypes": [],
    "services": [],
    "instanceId": ID,
}

APP_LIST = [
    {"id": "netflix", "title": "Netflix"},
    {"id": "youtube.leanback.v4", "title": "YouTube"},
    {"id": LIVE_TV, "title": "Live TV"},
]
INPUT_LIST = [
    {"id": "HDMI_1", "label": "PlayStation", "appId": "com.webos.app.hdmi1", "connected": True},
    {"id": "HDMI_2", "label": "HDMI 2", "appId": "com.webos.app.hdmi2", "connected": False},
]
CHANNEL_LIST = [
    {"channelId": "1_1", "channelNumber": "1", "channelName": "News"},
    {"channelId": "1_2", "channelNumber": "2", "channelName": "Sport"},
]


class Tv:
    """A webOS TV: its protocol SSAP over a WebSocket, the question on its screen and its Wake-on-LAN."""

    def __init__(self, *, has_wss: bool = True) -> None:
        self.has_wss = has_wss
        self.has_ws = not has_wss
        """Whether it also answers without encryption, as many TVs do beside the encrypted port."""
        self.certificate = CERTIFICATE
        self.given: list[str | None] = []
        """The keys that were sent to it."""
        self.keys: set[str] = set()
        self.answer: asyncio.Future[bool] | None = None
        """What somebody says to the question on the screen, `None` for nobody there."""
        self.questions = 0
        self.asks = asyncio.Event()
        self.takes_back = asyncio.Event()
        """Set when the connection was closed before somebody answered, which removes the question from the screen."""
        self.is_booting = False
        self.redirects = False
        """Whether the encrypted port sends everybody to the one without encryption."""
        self.refuses: dict[str, str] = {}
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.packets: list[bytes] = []
        self.sockets: dict[web.WebSocketResponse, dict[str, Any]] = {}
        self.runner: web.AppRunner | None = None
        self.interfaces: dict[str, Any] = {
            "wiredInfo": {"macAddress": WIRED_MAC},
            "wifiInfo": {"macAddress": WIFI_MAC},
        }
        self.states: dict[str, dict[str, Any]] = {
            POWER: {"state": "Active"},
            APP: {"appId": "netflix"},
            APPS: {"launchPoints": APP_LIST},
            INPUTS: {"devices": INPUT_LIST},
            VOLUME: {"volumeStatus": {"volume": 12, "muteStatus": False, "soundOutput": "tv_speaker"}},
            MUTE: {"mute": False},
            SOUND_OUTPUT: {"soundOutput": "tv_speaker"},
            MEDIA: {"foregroundAppInfo": []},
            CHANNELS: {"channelList": CHANNEL_LIST},
            CHANNEL: CHANNEL_LIST[0],
            PROGRAM: {"channel": CHANNEL_LIST[0]},
        }

    def key(self) -> str:
        """Gives a key without the question, for a TV that was paired before the test."""
        self.keys.add(key := secrets.token_hex(16))
        return key

    def accept(self, answer: bool = True) -> None:
        """Somebody answers each question from now on."""
        self.answer = asyncio.get_running_loop().create_future()
        self.answer.set_result(answer)

    async def switch_on(self) -> None:
        self.states[POWER] = {"state": "Active"}
        app = web.Application()
        app.router.add_get("/", self._ssap)
        app.router.add_get("/resources/{path:.*}", self._pointer)
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        for port, is_there, context in (
            (WSS, self.has_wss, self.certificate.context),
            (WS, self.has_ws or not self.has_wss, None),
        ):
            if is_there:
                await web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=context).start()
                PORTS[port] = self.runner.addresses[-1][1]

    async def switch_off(self) -> None:
        """The TV leaves the network, as most do a moment after they were switched off."""
        PORTS.pop(WSS, None)
        PORTS.pop(WS, None)
        for socket in list(self.sockets):
            await socket.close()
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    async def change(self, uri: str, **state: Any) -> None:
        """Somebody uses the remote control: whoever subscribed gets the new state."""
        self.states[uri] = state
        for socket, subscriptions in list(self.sockets.items()):
            if uri in subscriptions:
                await socket.send_json(_response(subscriptions[uri], state))

    async def _ssap(self, request: web.Request) -> web.WebSocketResponse:
        if self.redirects and request.secure:
            raise web.HTTPFound(f"http://127.0.0.1:{WS}/")
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        self.sockets[socket] = {}
        registration: asyncio.Task[bool] | None = None
        with suppress(ConnectionError):
            async for message in socket:
                if message.type != WSMsgType.TEXT:
                    break
                content = message.json()
                match content["type"]:
                    case "hello":
                        about = {"protocolVersion": 1, "deviceType": "tv", "deviceOSReleaseVersion": "6.3.0"}
                        payload = about | {"deviceUUID": DEVICE_ID, "pairingTypes": ["PIN", "PROMPT", "COMBINED"]}
                        await socket.send_json({"type": "hello", "id": "hello", "payload": payload})
                    case "register":
                        registration = asyncio.create_task(self._register(socket, content))
                    case "unsubscribe":
                        self.sockets[socket].pop(content["uri"].removeprefix("ssap://"), None)
                    case _:
                        uri = content["uri"].removeprefix("ssap://")
                        is_registered = registration is not None and registration.done() and registration.result()
                        if is_registered or uri == "system/getSystemInfo":
                            await self._answer(socket, content, uri)
                        else:
                            await socket.send_json(_error(content["id"], "401 insufficient permissions"))
        if registration is not None and not registration.done():
            registration.cancel()
            self.takes_back.set()
        self.sockets.pop(socket, None)
        return socket

    async def _register(self, socket: web.WebSocketResponse, content: dict[str, Any]) -> bool:
        if self.is_booting:
            await socket.send_json(_error(content["id"], "409 register already in progress"))
            return False
        key = content["payload"]["client-key"]
        self.given.append(key)
        if key not in self.keys:
            self.questions += 1
            self.asks.set()
            await socket.send_json(_response(content["id"], {"pairingType": "PROMPT", "returnValue": True}))
            if self.answer is None:
                return False
            if not await asyncio.shield(self.answer):
                await socket.send_json(_error(content["id"], "403 User denied access"))
                return False
            key = self.key()
        await socket.send_json({"type": "registered", "id": content["id"], "payload": {"client-key": key}})
        return True

    async def _answer(self, socket: web.WebSocketResponse, content: dict[str, Any], uri: str) -> None:
        number, payload = content["id"], content["payload"]
        if uri in self.refuses:
            await socket.send_json(_error(number, self.refuses[uri]))
        elif uri in self.states:
            if content["type"] == "subscribe":
                self.sockets[socket][uri] = number
            await socket.send_json(_response(number, self.states[uri]))
        elif uri == "system/getSystemInfo":
            await socket.send_json(_response(number, {"modelName": "OLED55C16LA", "receiverType": "dvb"}))
        elif uri == "com.webos.service.update/getCurrentSWInformation":
            await socket.send_json(_response(number, {"product_name": "webOSTV 6.0", "major_ver": "03"}))
        elif uri == "com.webos.service.connectionmanager/getinfo":
            await socket.send_json(_response(number, self.interfaces))
        elif uri == "com.webos.service.networkinput/getPointerInputSocket":
            scheme, port = ("wss", WSS) if self.has_wss else ("ws", WS)
            path = f"{scheme}://127.0.0.1:{port}/resources/{secrets.token_hex(20)}/netinput.pointer.sock"
            await socket.send_json(_response(number, {"socketPath": path}))
        else:
            self.commands.append((uri, payload))
            await socket.send_json(_response(number, {}))
            await self._carry_out(uri, payload)

    async def _carry_out(self, uri: str, payload: dict[str, Any]) -> None:
        match uri:
            case "audio/setVolume":
                await self.change(VOLUME, volumeStatus=self.states[VOLUME]["volumeStatus"] | payload)
            case "audio/setMute":
                await self.change(MUTE, **payload)
            case "system.launcher/launch":
                await self.change(APP, appId=payload["id"])
            case "tv/switchInput":
                [app] = [source["appId"] for source in INPUT_LIST if source["id"] == payload["inputId"]]
                await self.change(APP, appId=app)
            case "tv/channelUp" | "tv/channelDown":
                await self.change(CHANNEL, **CHANNEL_LIST[uri == "tv/channelUp"])
            case "media.controls/play":
                await self.change(MEDIA, foregroundAppInfo=[{"appId": "netflix", "playState": "playing"}])
            case "media.controls/pause":
                await self.change(MEDIA, foregroundAppInfo=[{"appId": "netflix", "playState": "paused"}])
            case "media.controls/stop":
                await self.change(MEDIA, foregroundAppInfo=[{"appId": "netflix", "playState": "unloaded"}])
            case "system/turnOff":
                await self.change(POWER, state="Active", processing="Request Power Off")
            case _:
                pass

    async def _pointer(self, request: web.Request) -> web.WebSocketResponse:
        raise AssertionError("The plugin presses no buttons")


class Network(asyncio.DatagramProtocol):
    """The network card of a TV that is off: it hears the packets of Wake-on-LAN and nothing else."""

    def __init__(self, tv: Tv) -> None:
        self.tv = tv

    async def listen(self) -> asyncio.DatagramTransport:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=("127.0.0.1", 0))
        PORTS[WAKE_ON_LAN] = transport.get_extra_info("sockname")[1]
        return transport

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        self.tv.packets.append(data)


def magic_packet(mac: str) -> bytes:
    return b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16


def _response(number: Any, payload: dict[str, Any]) -> dict[str, Any]:
    return {"type": "response", "id": number, "payload": {"returnValue": True, "subscribed": True, **payload}}


def _error(number: Any, text: str) -> dict[str, Any]:
    return {"type": "error", "id": number, "error": text, "payload": {}}
