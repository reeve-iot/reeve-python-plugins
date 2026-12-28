"""The cloud of Roborock over HTTP and MQTT, and a vacuum that listens in the home network.

What the devices answer comes from the simulators of the device library, except for the Q7, for which it has none. Here
they are put behind the real client of the library, and the HTTP of the cloud and a `ListeningVacuum` are asked over a
socket. The other devices are too when the cloud is `is_wired`. Otherwise their messages do not go through the broker.
"""

import asyncio
import json
import os
import ssl
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import replace
from functools import partial
from struct import Struct
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
from zlib import crc32

import aiohttp.connector
from aiohttp import web
from Crypto.Util.Padding import unpad
from pyrate_limiter import Limiter
from roborock.data import HomeData, HomeDataDevice, HomeDataProduct, HomeDataRoom, RoborockCategory, UserData
from roborock.data.v1 import RoborockDockTypeCode
from roborock.devices.transport.local_channel import create_local_session
from roborock.devices.transport.mqtt_channel import create_mqtt_channel
from roborock.protocol import create_local_decoder, create_local_encoder, create_mqtt_decoder, create_mqtt_encoder
from roborock.roborock_message import RoborockMessage, RoborockMessageProtocol
from roborock.testing import DEFAULT_LOCAL_KEY, DEFAULT_STATUS, FakeChannel, RoborockDeviceSimulator, V1VacuumSimulator
from roborock.web_api.auth import AuthApi
from roborock.web_api.homes import HomesApi

import connection
from household import HomeChannel, Household
from internet import AUTHORITY, PASSWORD, Proxy, server_context

CERTIFICATE = server_context()
API, BROKER = "https://api-eu.roborock.com", "ssl://mqtt-eu-2.roborock.com:8883"
EMAIL = "owner@example.com"
CODE = "123456"
HOME = 4711
ROOMS = {16: ("2362048", "Kitchen"), 17: ("2362044", "Living room"), 18: ("2362041", "Hall")}
LOCAL_KEY = DEFAULT_LOCAL_KEY
CLOUD_KEY = "the-key-of-seven"
"""A key as it is needed for the protocols A01 and B01, which take one of 16 bytes only."""
HEADER = Struct(">3sIIIH")
"""The version, the number of the message, a random number, the time and the protocol."""
GREETINGS = {
    RoborockMessageProtocol.HELLO_REQUEST: RoborockMessageProtocol.HELLO_RESPONSE,
    RoborockMessageProtocol.PING_REQUEST: RoborockMessageProtocol.PING_RESPONSE,
}


class Broker:
    """The MQTT 5 broker of the cloud, which hands the messages for a device to its robot and brings the answers."""

    def __init__(self, robots: dict[str, Any]) -> None:
        self.robots = robots
        self.does_accept = False
        self.sign_ins = 0
        self.topics: set[str] = set()
        self._clients: set[asyncio.StreamWriter] = set()

    async def listen(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=CERTIFICATE)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        self._server.close()
        self.hang_up()
        await self._server.wait_closed()

    def hang_up(self) -> None:
        for client in self._clients:
            client.close()
        self._clients.clear()

    @property
    def connections(self) -> int:
        return len(self._clients)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients.add(writer)
        with suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                kind = (await reader.readexactly(1))[0]
                if not await self._handle(kind, await reader.readexactly(await _size(reader)), writer):
                    break
        self._clients.discard(writer)
        await _close(writer)

    async def _handle(self, kind: int, body: bytes, writer: asyncio.StreamWriter) -> bool:
        match kind >> 4:
            case 1:
                self.sign_ins += 1
                writer.write(_packet(0x20, bytes([0, 0 if self.does_accept else 135, 0])))
                return self.does_accept
            case 3:
                assert kind & 0b110 == 0
                size = int.from_bytes(body[:2])
                assert body[2 + size] == 0
                await self._hand_over(body[2 : 2 + size].decode(), body[3 + size :])
            case 8:
                assert body[2] == 0
                self.topics.add(body[5 : 5 + int.from_bytes(body[3:5])].decode())
                writer.write(_packet(0x90, body[:2] + bytes(2)))
            case 10:
                writer.write(_packet(0xB0, body[:2] + bytes(2)))
            case 12:
                writer.write(_packet(0xD0, b""))
            case other:
                assert other == 14
                return False
        return True

    async def _hand_over(self, topic: str, data: bytes) -> None:
        robot = self.robots[topic.rsplit("/", 1)[1]]
        if getattr(robot, "is_off", False):
            return
        channel: Any = robot.mqtt_channel
        for message in create_mqtt_decoder(robot.device_info.local_key)(data):
            await robot._handle_publish(message, channel)

    def publish(self, robot: Any, message: RoborockMessage) -> None:
        topic = next((topic for topic in self.topics if topic.endswith("/" + robot.duid)), None)
        if topic is None:
            return
        assert topic.startswith("rr/m/o/the-user/")
        name = topic.encode()
        data = create_mqtt_encoder(robot.device_info.local_key)(message)
        for client in self._clients:
            client.write(_packet(0x30, len(name).to_bytes(2) + name + bytes(1) + data))


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with suppress(ConnectionError):
        await writer.wait_closed()


def _packet(kind: int, body: bytes) -> bytes:
    size, sizes = len(body), bytearray()
    while size > 127:
        sizes.append(size & 127 | 128)
        size >>= 7
    return bytes([kind, *sizes, size]) + body


async def _size(reader: asyncio.StreamReader) -> int:
    size = shift = 0
    while (part := (await reader.readexactly(1))[0]) > 127:
        size |= (part & 127) << shift
        shift += 7
    return size | part << shift


class Cloud:
    """Has one account with the devices in `robots`. Tests change what it answers through its members."""

    def __init__(self, *robots: RoborockDeviceSimulator) -> None:
        self.robots = {robot.duid: robot for robot in robots}
        self.broker = Broker(self.robots)
        self.proxy = Proxy()
        self.url = "https://euiot.roborock.com"
        self.is_wired = False
        self.now = 1_800_000_000.0
        self.home_requests = 0
        self.sent: list[tuple[str, str]] = []
        """The e-mail address and the id of the client for each code that was asked for."""
        self.is_down = False
        self.does_hang = False
        """Whether the question for the devices stays without an answer."""
        self.does_garble = False
        self.does_mislabel = False
        self.has_odd_device = False
        self.token = "the-token"
        self.accepted = self.token
        self.send_code_answer = 200
        self.login_answer = 200
        self.room_requests = 0
        self.shared_requests = 0
        self.nameless: set[int] = set()
        self.shared: set[str] = set()
        """The devices of other accounts."""
        """The segments whose rooms have no name in the account."""
        self._runner: web.AppRunner | None = None
        self._is_closing = asyncio.Event()

    async def listen(self) -> None:
        app = web.Application(middlewares=[self._answer])
        app.router.add_post("/api/v1/getUrlByEmail", self._find)
        app.router.add_post("/api/v4/email/code/send", self._send_code)
        app.router.add_post("/api/v3/key/sign", self._sign)
        app.router.add_get("/api/v3/app/agreement/latest", self._agreement)
        app.router.add_post("/api/v4/auth/email/login/code", self._login)
        app.router.add_get("/api/v1/getHomeDetail", self._home_id)
        app.router.add_get(f"/v3/user/homes/{HOME}", self._home)
        app.router.add_get(f"/user/homes/{HOME}/rooms", self._rooms)
        app.router.add_get("/user/deviceshare/query/{device}/rooms", self._shared_rooms)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0, ssl_context=CERTIFICATE)
        await site.start()
        await self.broker.listen()
        await self.proxy.listen()
        port = self._runner.addresses[0][1]
        self.proxy.servers = {f"{name}:443": port for name in ("euiot.roborock.com", "api-eu.roborock.com")}
        self.proxy.servers["mqtt-eu-2.roborock.com:8883"] = self.broker.port

    def wire(self) -> None:
        """Has all devices use the broker, which accepts the sign-in from now on."""
        self.is_wired = self.broker.does_accept = True
        for robot in self.robots.values():
            if robot.device_info.pv != "1.0":
                robot.device_info.local_key = CLOUD_KEY
            wire: Any = SimpleNamespace(notify_subscribers=partial(self.broker.publish, robot))
            robot.mqtt_channel = wire

    async def close(self) -> None:
        assert self._runner is not None
        self._is_closing.set()
        await self._runner.cleanup()
        await self.broker.close()
        await self.proxy.close()

    @property
    def user_data(self) -> dict[str, Any]:
        return {
            "uid": 1,
            "tokentype": "",
            "token": self.token,
            "rruid": "the-rruid",
            "region": "eu",
            "countrycode": "48",
            "country": "PL",
            "nickname": "Owner",
            "rriot": {
                "u": "the-user",
                "s": "the-session",
                "h": "the-hmac",
                "k": "the-key",
                "r": {"r": "EU", "a": API, "m": BROKER, "l": "https://wood-eu.roborock.com"},
            },
        }

    @property
    def configuration(self) -> dict[str, str]:
        data = json.dumps(UserData.from_dict(self.user_data).as_dict())
        return {"username": EMAIL, "baseUrl": self.url, "userData": data}

    @property
    def secrets(self) -> list[str]:
        return [self.token, "the-token", "the-session", "the-hmac", "the-key", LOCAL_KEY, CLOUD_KEY, CODE, PASSWORD]

    def home(self) -> dict[str, Any]:
        products = {robot.product.id: robot.product for robot in self.robots.values()}
        received = [robot.device_info for duid, robot in self.robots.items() if duid in self.shared]
        rooms = [HomeDataRoom(int(room), name) for key, (room, name) in ROOMS.items() if key not in self.nameless]
        devices = [robot.device_info for duid, robot in self.robots.items() if duid not in self.shared]
        home = HomeData(HOME, "Home", list(products.values()), devices, received, rooms=rooms).as_dict()
        if self.has_odd_device:
            home["devices"].append({"duid": "odd"})
        return home

    @web.middleware
    async def _answer(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if self.is_down:
            assert request.transport is not None
            request.transport.abort()
        if self.does_garble:
            return web.Response(text=f"<html>{request.path_qs}</html>", content_type="text/html")
        answer = await handler(request)
        if self.does_mislabel and request.path.startswith("/v3/"):
            answer.content_type = "text/plain"
        return answer

    async def _find(self, request: web.Request) -> web.Response:
        if request.query["email"] != EMAIL:
            return _said({"country": None, "countrycode": None, "url": self.url})
        return _said({"country": "PL", "countrycode": "48", "url": self.url})

    async def _send_code(self, request: web.Request) -> web.Response:
        form = await request.post()
        self.sent.append((str(form["email"]), request.headers["header_clientid"]))
        return _said(None, self.send_code_answer)

    async def _sign(self, request: web.Request) -> web.Response:
        return _said({"k": "signed " + request.query["s"]})

    async def _agreement(self, request: web.Request) -> web.Response:
        return _said({"majorVersion": 15, "minorVersion": 2})

    async def _login(self, request: web.Request) -> web.Response:
        form = await request.post()
        if self.login_answer != 200:
            return _said(None, self.login_answer)
        is_asked = (str(form["email"]), request.headers["header_clientid"]) in self.sent
        is_signed = request.headers["x-mercy-k"] == "signed " + request.headers["x-mercy-ks"]
        if form["code"] != CODE or not is_asked or not is_signed or form["majorVersion"] != "15":
            return _said(None, 2018)
        self.accepted = self.token
        return _said(self.user_data)

    async def _home_id(self, request: web.Request) -> web.Response:
        self.home_requests += 1
        if self.does_hang:
            await self._is_closing.wait()
        if request.headers["Authorization"] != self.accepted:
            return _said(None, 2010)
        return _said({"rrHomeId": HOME})

    async def _home(self, request: web.Request) -> web.Response:
        assert request.headers["Authorization"].startswith('Hawk id="the-user",s="the-session"')
        return web.json_response({"success": True, "result": self.home()})

    async def _rooms(self, request: web.Request) -> web.Response:
        self.room_requests += 1
        return web.json_response({"success": True, "result": self.home()["rooms"]})

    async def _shared_rooms(self, request: web.Request) -> web.Response:
        self.shared_requests += 1
        return web.json_response({"success": True, "result": self.home()["rooms"]})

    @contextmanager
    def reached(self) -> Generator[None]:
        """Leads the library here: to this cloud, and past the MQTT of the cloud to the simulators."""

        def vacuum(household: Household, home: Any, info: HomeDataDevice, product: Any, mqtt: Any) -> Any:
            robot = self.robots[info.duid]
            if self.is_wired or not isinstance(robot, V1VacuumSimulator):
                return real(household, home, info, product, mqtt)
            with patch("household.HomeChannel", Mock(return_value=robot.v1_channel)):
                return real(household, home, info, product, mqtt)

        def mqtt(user_data: Any, params: Any, session: Any, info: HomeDataDevice) -> Any:
            robot = self.robots[info.duid]
            if self.is_wired or isinstance(robot, Unreached):
                return create_mqtt_channel(user_data, params, session, info)
            robot.connect()
            return robot.mqtt_channel

        real: Any = Household._vacuum  # pyright: ignore[reportPrivateUsage]
        with (
            patch.object(Household, "_vacuum", vacuum),
            patch("household.create_mqtt_channel", mqtt),
            patch("roborock.web_api._base.BASE_URLS", [self.url]),
            patch.object(AuthApi, "_login_limiter", Limiter(AuthApi._LOGIN_RATES)),  # pyright: ignore[reportPrivateUsage]
            patch.object(HomesApi, "_home_data_limiter", Limiter(HomesApi._HOME_DATA_RATES)),  # pyright: ignore[reportPrivateUsage]
            patch.object(aiohttp.connector, "_SSL_CONTEXT_VERIFIED", ssl.create_default_context(cafile=AUTHORITY)),
            patch.dict(os.environ, SSL_CERT_FILE=str(AUTHORITY)),
            patch.object(connection, "time", SimpleNamespace(time=lambda: self.now)),
        ):
            yield

    def forget_requests(self) -> Any:
        """The limits of the library as they are in a new process."""
        return patch.object(HomesApi, "_home_data_limiter", Limiter(HomesApi._HOME_DATA_RATES))  # pyright: ignore[reportPrivateUsage]


def _said(data: Any, code: int = 200) -> web.Response:
    return web.json_response({"code": code, "msg": "said", "data": data})


class Unreached(RoborockDeviceSimulator):
    """A device for which the library uses the broker of the cloud."""

    async def _handle_publish(self, message: RoborockMessage, channel: FakeChannel) -> None:
        raise AssertionError("Nothing reaches this device")


class Q7(RoborockDeviceSimulator):
    """A Q7 as the messages show it that go through the cloud.

    The tests of the device library at `tests/protocols/testdata/b01_q7_protocol/get_prop.json` and
    `tests/testdata/home_data_product_sc01.json` have the form of an answer, which has other numbers than the request,
    and the model. The tests of Home Assistant have the values and say which status a command leads to. That a setting
    is told under the name with which it is set, and that a device leaves out what it does not know, is assumed.
    """

    def __init__(self, model: str = "roborock.vacuum.sc01") -> None:
        product = HomeDataProduct("q7", "Roborock Q7 Series", model, RoborockCategory.VACUUM)
        info = HomeDataDevice("q7", "Seven", CLOUD_KEY, "q7", fv="03.01.71", pv="B01", sn="q7_sn")
        super().__init__("q7", info, product, has_local_channel=False)
        self.values: dict[str, Any] = {
            "status": 5,
            "fault": 0,
            "quantity": 100,
            "wind": 2,
            "water": 2,
            "mode": 1,
            "clean_path_preference": 0,
            "repeat_state": 0,
            "main_brush": 5000,
            "side_brush": 3000,
            "hypa": 1500,
            "main_sensor": 500,
            "mop_life": 1200,
        }
        self.commands: list[tuple[str, Any]] = []
        self.code = 0
        """What the answers say of the success. Anything but zero is a failure."""
        self.result: Any = "ok"
        self.unknown: set[str] = set()
        """Values for which the device refuses the whole question."""
        self.questions: list[list[str]] = []
        self.noise: bytes | None = None
        """What it sends before each answer."""

    async def _handle_publish(self, message: RoborockMessage, channel: FakeChannel) -> None:
        assert (message.version, message.protocol) == (b"B01", RoborockMessageProtocol.RPC_REQUEST)
        assert message.payload is not None
        request = json.loads(unpad(message.payload, 16))["dps"]["10000"]
        method, params = request["method"], request["params"]
        data: Any = {"result": self.result}
        code = self.code
        if method == "prop.get":
            self.questions.append(params["property"])
            data = {key: self.values[key] for key in params["property"] if key in self.values}
            code = 1 if self.unknown.intersection(params["property"]) else code
        else:
            self.commands.append((method, params))
            if self.code == 0:
                self._obey(method, params)
        answer = {"msgId": request["msgId"], "code": code, "method": method, "data": data}
        payload = json.dumps({"t": 1765660648, "dps": {"10001": json.dumps(answer)}}).encode()
        for content in (self.noise, payload):
            if content is not None:
                protocol = RoborockMessageProtocol.RPC_RESPONSE
                channel.notify_subscribers(RoborockMessage(protocol, payload=content, version=b"B01"))

    def _obey(self, method: str, params: Any) -> None:
        match method:
            case "prop.set":
                self.values |= params
            case "service.set_room_clean":
                self.values["status"] = {0: 1, 1: 5, 2: 2}[params["ctrl_value"]]
            case "service.start_recharge":
                self.values["status"] = 3
            case _:
                assert method == "service.find_device"


class Vacuum(V1VacuumSimulator):
    """A Roborock S7 MaxV Ultra on its dock. It notes the commands that are no questions."""

    def __init__(self, duid: str = "vacuum", name: str = "Robbie", **status: Any) -> None:
        product = HomeDataProduct("s7", "Roborock S7 MaxV", "roborock.vacuum.a27", RoborockCategory.VACUUM)
        info = HomeDataDevice(duid, name, LOCAL_KEY, "s7", fv="02.16.12", pv="1.0", sn="serial")
        super().__init__(
            duid,
            status=replace(
                DEFAULT_STATUS,
                **{"dock_type": RoborockDockTypeCode.shell_e_dock, "water_box_mode": 203, "dss": 20} | status,
            ),
            custom_handlers={"get_room_mapping": lambda _: [[segment, room] for segment, (room, _) in ROOMS.items()]},
            device_info=info,
            product=product,
        )
        self._v1_channel = self._channel(Mock(return_value=self.local_channel))
        self.commands: list[tuple[str, Any]] = []
        self.questions = 0
        self.resumes: tuple[int, int] | None = None
        """What the status says of a cleaning that was interrupted, as `in_cleaning` and `in_returning`."""

    def _channel(self, local_session: Any) -> HomeChannel:
        mqtt: Any = self.mqtt_channel
        return HomeChannel(self.duid, self.security_data, mqtt, local_session, device_cache=self.device_cache)

    def get_status_dict(self) -> dict[str, Any]:
        status = super().get_status_dict()
        if self.resumes is not None:
            status["in_cleaning"], status["in_returning"] = self.resumes
        return status

    async def _handle_publish(self, message: RoborockMessage, channel: FakeChannel) -> None:
        assert message.payload is not None
        request = json.loads(json.loads(message.payload)["dps"]["101"])
        if request["method"].startswith(("get_", "app_get_")):
            self.questions += request["method"] == "get_status"
        else:
            self.commands.append((request["method"], request["params"]))
        await super()._handle_publish(message, channel)

    def fail(self, error: Exception) -> None:
        for channel in (self.local_channel, self.mqtt_channel):
            assert channel is not None
            channel.inject_error(error)

    def recover(self) -> None:
        for channel in (self.local_channel, self.mqtt_channel):
            assert channel is not None
            channel.clear_error()

    def leave_home_network(self) -> None:
        assert self.local_channel is not None
        self.local_channel.inject_error(connection.RoborockException("There is no way to the vacuum"))
        self.local_channel.close()


class ListeningVacuum(Vacuum):
    """The same vacuum with its real port in the home network."""

    def __init__(self) -> None:
        super().__init__()
        self.network_info = replace(self.network_info, ip="127.0.0.1")
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self.port = 0
        self._v1_channel = self._channel(create_local_session(LOCAL_KEY, self.duid))
        self.is_mute = self.is_off = False
        """Whether it greets in the home network and answers nothing else, and whether it is away from the cloud."""
        self.does_greet = True
        self.was_asked = asyncio.Event()
        self.connects = 0

    async def listen(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def hang_up(self) -> None:
        assert self._server is not None
        self._server.close()
        for writer in self._writers:
            writer.close()
        self._writers.clear()
        await self._server.wait_closed()

    @property
    def is_connected(self) -> bool:
        return bool(self._writers)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        self.connects += 1
        encode = create_local_encoder(LOCAL_KEY)

        def answer(message: RoborockMessage) -> None:
            writer.write(encode(message))

        wire: Any = SimpleNamespace(notify_subscribers=answer)
        with suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                size = await reader.readexactly(4)
                frame = await reader.readexactly(int.from_bytes(size, "big"))
                version, seq, _, _, protocol = HEADER.unpack_from(frame)
                if not self.does_greet:
                    self.was_asked.set()
                    continue
                if protocol in GREETINGS:
                    writer.write(_greeting(version, seq, GREETINGS[protocol]))
                    continue
                self.was_asked.set()
                if self.is_mute:
                    continue
                for message in create_local_decoder(LOCAL_KEY)(size + frame):
                    await self._handle_publish(message, wire)
        if writer in self._writers:
            self._writers.remove(writer)
        await _close(writer)


def _greeting(version: bytes, seq: int, protocol: RoborockMessageProtocol) -> bytes:
    """A message without content, which the vacuum sends with a length of zero and the client without one."""
    body = HEADER.pack(version, seq, 4711, 0, protocol) + bytes(2)
    body += crc32(body).to_bytes(4, "big")
    return len(body).to_bytes(4, "big") + body


def properties(record: Mapping[str, Any]) -> dict[str, str | None]:
    return {entry["key"]: entry.get("currentValue") for entry in record["unmappedProperties"]}
