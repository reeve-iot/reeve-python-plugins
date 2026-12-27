"""The cloud of Roborock over HTTP, a broker that refuses, and a vacuum that listens in the home network.

What the devices answer comes from the simulators of the device library, except for the Q7, for which it has none. Here
they are put behind the real client of the library: the cloud and the vacuum in the home network are asked over a
socket, and only the MQTT of the cloud is not.
"""

import asyncio
import json
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import replace
from struct import Struct
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from zlib import crc32

from aiohttp import web
from Crypto.Util.Padding import unpad
from pyrate_limiter import Limiter
from roborock.data import HomeData, HomeDataDevice, HomeDataProduct, HomeDataRoom, RoborockCategory, UserData
from roborock.data.v1 import RoborockDockTypeCode
from roborock.devices.rpc.v1_channel import V1Channel, create_v1_channel
from roborock.devices.transport.local_channel import create_local_session
from roborock.devices.transport.mqtt_channel import create_mqtt_channel
from roborock.protocol import create_local_decoder, create_local_encoder
from roborock.roborock_message import RoborockMessage, RoborockMessageProtocol
from roborock.testing import DEFAULT_LOCAL_KEY, DEFAULT_STATUS, FakeChannel, RoborockDeviceSimulator, V1VacuumSimulator
from roborock.web_api.auth import AuthApi
from roborock.web_api.homes import HomesApi

import connection

EMAIL = "owner@example.com"
CODE = "123456"
HOME = 4711
ROOMS = {16: ("2362048", "Kitchen"), 17: ("2362044", "Living room"), 18: ("2362041", "Hall")}
LOCAL_KEY = DEFAULT_LOCAL_KEY
Q7_LOCAL_KEY = "the-key-of-seven"
HEADER = Struct(">3sIIIH")
"""The version, the number of the message, a random number, the time and the protocol."""
GREETINGS = {
    RoborockMessageProtocol.HELLO_REQUEST: RoborockMessageProtocol.HELLO_RESPONSE,
    RoborockMessageProtocol.PING_REQUEST: RoborockMessageProtocol.PING_RESPONSE,
}
REFUSED = bytes([0x20, 3, 0, 135, 0])
"""The answer of an MQTT 5 broker that does not accept the user."""


class Cloud:
    """Has one account with the devices in `robots`. Tests change what it answers through its members."""

    def __init__(self, *robots: RoborockDeviceSimulator) -> None:
        self.robots = {robot.duid: robot for robot in robots}
        self.now = 1_800_000_000.0
        self.home_requests = 0
        self.sent: list[tuple[str, str]] = []
        """The e-mail address and the id of the client for each code that was asked for."""
        self.is_down = False
        self.does_garble = False
        self.does_mislabel = False
        self.has_odd_device = False
        self.token = "the-token"
        self.accepted = self.token
        self.send_code_answer = 200
        self.login_answer = 200
        self.broker_requests = 0
        self._runner: web.AppRunner | None = None
        self._broker: asyncio.Server | None = None

    async def listen(self) -> None:
        app = web.Application(middlewares=[self._answer])
        app.router.add_post("/api/v1/getUrlByEmail", self._find)
        app.router.add_post("/api/v4/email/code/send", self._send_code)
        app.router.add_post("/api/v3/key/sign", self._sign)
        app.router.add_get("/api/v3/app/agreement/latest", self._agreement)
        app.router.add_post("/api/v4/auth/email/login/code", self._login)
        app.router.add_get("/api/v1/getHomeDetail", self._home_id)
        app.router.add_get(f"/v3/user/homes/{HOME}", self._home)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{self._runner.addresses[0][1]}"
        self._broker = await asyncio.start_server(self._refuse, "127.0.0.1", 0)

    async def close(self) -> None:
        assert self._runner is not None and self._broker is not None
        await self._runner.cleanup()
        self._broker.close()
        await self._broker.wait_closed()

    @property
    def user_data(self) -> dict[str, Any]:
        assert self._broker is not None
        broker = f"tcp://127.0.0.1:{self._broker.sockets[0].getsockname()[1]}"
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
                "r": {"r": "EU", "a": self.url, "m": broker, "l": self.url},
            },
        }

    @property
    def configuration(self) -> dict[str, str]:
        data = json.dumps(UserData.from_dict(self.user_data).as_dict())
        return {"username": EMAIL, "baseUrl": self.url, "userData": data}

    @property
    def secrets(self) -> list[str]:
        return [self.token, "the-token", "the-session", "the-hmac", "the-key", LOCAL_KEY, Q7_LOCAL_KEY, CODE]

    def home(self) -> dict[str, Any]:
        products = {robot.product.id: robot.product for robot in self.robots.values()}
        rooms = [HomeDataRoom(int(room), name) for room, name in ROOMS.values()]
        devices = [robot.device_info for robot in self.robots.values()]
        home = HomeData(HOME, "Home", list(products.values()), devices, rooms=rooms).as_dict()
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
        if request.headers["Authorization"] != self.accepted:
            return _said(None, 2010)
        return _said({"rrHomeId": HOME})

    async def _home(self, request: web.Request) -> web.Response:
        assert request.headers["Authorization"].startswith('Hawk id="the-user",s="the-session"')
        return web.json_response({"success": True, "result": self.home()})

    async def _refuse(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(1024)
        self.broker_requests += 1
        writer.write(REFUSED)
        await writer.drain()
        writer.close()

    @contextmanager
    def reached(self) -> Generator[None]:
        """Leads the library here: to this cloud, and past the MQTT of the cloud to the simulators."""

        def v1(user_data: Any, params: Any, session: Any, device: HomeDataDevice, cache: Any) -> Any:
            robot = self.robots[device.duid]
            if isinstance(robot, V1VacuumSimulator):
                return robot.v1_channel
            return create_v1_channel(user_data, params, session, device, cache)

        def mqtt(user_data: Any, params: Any, session: Any, device: HomeDataDevice) -> Any:
            robot = self.robots[device.duid]
            if isinstance(robot, Unreached):
                return create_mqtt_channel(user_data, params, session, device)
            robot.connect()
            return robot.mqtt_channel

        manager = "roborock.devices.device_manager"
        with (
            patch(f"{manager}.create_v1_channel", v1),
            patch(f"{manager}.create_mqtt_channel", mqtt),
            patch("roborock.web_api._base.BASE_URLS", [self.url]),
            patch.object(AuthApi, "_login_limiter", Limiter(AuthApi._LOGIN_RATES)),  # pyright: ignore[reportPrivateUsage]
            patch.object(HomesApi, "_home_data_limiter", Limiter(HomesApi._HOME_DATA_RATES)),  # pyright: ignore[reportPrivateUsage]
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
        info = HomeDataDevice("q7", "Seven", Q7_LOCAL_KEY, "q7", fv="03.01.71", pv="B01", sn="q7_sn")
        super().__init__("q7", info, product, has_local_channel=False)
        self.values: dict[str, Any] = {
            "status": 5,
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

    async def _handle_publish(self, message: RoborockMessage, channel: FakeChannel) -> None:
        assert (message.version, message.protocol) == (b"B01", RoborockMessageProtocol.RPC_REQUEST)
        assert message.payload is not None
        request = json.loads(unpad(message.payload, 16))["dps"]["10000"]
        method, params = request["method"], request["params"]
        data: Any = {"result": "ok"}
        if method == "prop.get":
            data = {key: self.values[key] for key in params["property"] if key in self.values}
        else:
            self.commands.append((method, params))
            if self.code == 0:
                self._obey(method, params)
        answer = {"msgId": request["msgId"], "code": self.code, "method": method, "data": data}
        payload = json.dumps({"t": 1765660648, "dps": {"10001": json.dumps(answer)}}).encode()
        channel.notify_subscribers(
            RoborockMessage(RoborockMessageProtocol.RPC_RESPONSE, payload=payload, version=b"B01")
        )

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
        self.commands: list[tuple[str, Any]] = []
        self.questions = 0
        self.resumes: tuple[int, int] | None = None
        """What the status says of a cleaning that was interrupted, as `in_cleaning` and `in_returning`."""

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
        self._v1_channel = V1Channel(
            device_uid=self.duid,
            security_data=self.security_data,
            mqtt_channel=self.mqtt_channel,  # pyright: ignore[reportArgumentType]
            local_session=create_local_session(LOCAL_KEY, self.duid),
            device_cache=self.device_cache,
        )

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
        encode = create_local_encoder(LOCAL_KEY)

        def answer(message: RoborockMessage) -> None:
            writer.write(encode(message))

        wire: Any = SimpleNamespace(notify_subscribers=answer)
        with suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                size = await reader.readexactly(4)
                frame = await reader.readexactly(int.from_bytes(size, "big"))
                version, seq, _, _, protocol = HEADER.unpack_from(frame)
                if protocol in GREETINGS:
                    writer.write(_greeting(version, seq, GREETINGS[protocol]))
                    continue
                for message in create_local_decoder(LOCAL_KEY)(size + frame):
                    await self._handle_publish(message, wire)
        if writer in self._writers:
            self._writers.remove(writer)


def _greeting(version: bytes, seq: int, protocol: RoborockMessageProtocol) -> bytes:
    """A message without content, which the vacuum sends with a length of zero and the client without one."""
    body = HEADER.pack(version, seq, 4711, 0, protocol) + bytes(2)
    body += crc32(body).to_bytes(4, "big")
    return len(body).to_bytes(4, "big") + body


def properties(record: Mapping[str, Any]) -> dict[str, str | None]:
    return {entry["key"]: entry.get("currentValue") for entry in record["unmappedProperties"]}
