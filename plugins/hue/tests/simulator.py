import asyncio
import copy
import json
import secrets
from collections.abc import Iterable, Mapping
from typing import Any

from aiohttp import web
from aiohttp.web import Request, Response, StreamResponse, json_response

from certificate import self_signed

type Resource = dict[str, Any]

CHANGED = "2026-12-25T10:00:00.000Z"
CONNECTED, AWAY = "connected", "connectivity_issue"


class Bridge:
    """A Hue Bridge: its API over HTTPS, its event stream, its button and its limit for commands."""

    def __init__(self, resources: Iterable[Resource] = (), *, bridge_id: str = "ECB5FAFFFE000001") -> None:
        self.id = bridge_id
        self.resources = {resource["id"]: resource for resource in [*_itself(bridge_id), *resources]}
        self.has_v2 = True
        self.is_hue = True
        self.is_button_pressed = False
        self.speaks = asyncio.Event()
        self.speaks.set()
        self.was_asked = asyncio.Event()
        self.has_stream = True
        self.stream_ended = asyncio.Event()
        self.refusals = 0
        """How many of the next commands get the answer that the bridge has too much to do."""
        self.warning: str | None = None
        self.failure: str | None = None
        self.keys: dict[str, str] = {}
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.times: list[float] = []
        self.port = 0
        self.renew()
        self._streams: set[asyncio.Queue[bytes | None]] = set()
        self._runner: web.AppRunner | None = None

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.port}"

    @property
    def short_id(self) -> str:
        """The id as the library gives it, without the digits that are the same for all bridges."""
        return (self.id[:6] + self.id[10:]).lower()

    @property
    def streams(self) -> int:
        return len(self._streams)

    def key(self) -> str:
        """Gives a key without the button, for a bridge that was paired before the test."""
        self.keys["before"] = key = secrets.token_urlsafe(30)
        return key

    def renew(self) -> None:
        """Gives the bridge a new certificate, which it uses when it listens again."""
        self.context, self.certificate = self_signed(self.id.lower())

    async def listen(self) -> None:
        application = web.Application()
        application.router.add_get("/api/config", self._config)
        application.router.add_post("/api", self._pair)
        application.router.add_get("/clip/v2/resource", self._state)
        application.router.add_post("/clip/v2/resource/geofence_client", self._add_geofence_client)
        application.router.add_put("/clip/v2/resource/geofence_client/{id}", self._rename_geofence_client)
        application.router.add_put("/clip/v2/resource/{type}/{id:.+}", self._command)
        application.router.add_get("/eventstream/clip/v2", self._events)
        self._runner = web.AppRunner(application, handler_cancellation=True, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", self.port, ssl_context=self.context)
        await site.start()
        self.port = self._runner.addresses[0][1]

    async def close(self) -> None:
        self.speaks.set()
        self.break_stream()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def break_stream(self) -> None:
        for stream in self._streams:
            stream.put_nowait(None)

    def change(self, resource_id: str, **values: Any) -> None:
        _merge(self.resources[resource_id], values)
        self._tell("update", [{"id": resource_id, "type": self.resources[resource_id]["type"], **values}])

    def add(self, *resources: Resource) -> None:
        self.resources |= {resource["id"]: resource for resource in resources}
        self._tell("add", list(resources))

    def remove(self, *resource_ids: str) -> None:
        self._tell("delete", [{"id": key, "type": self.resources.pop(key)["type"]} for key in resource_ids])

    def press(self, button_id: str, *events: str) -> None:
        for event in events:
            self.change(button_id, button={"button_report": {"updated": CHANGED, "event": event}})

    def _tell(self, kind: str, data: list[Resource]) -> None:
        message = json.dumps([{"creationtime": CHANGED, "id": secrets.token_hex(4), "type": kind, "data": data}])
        for stream in self._streams:
            stream.put_nowait(f"id: 1:0\ndata: {message}\n\n".encode())

    async def _config(self, request: Request) -> Response:
        await self.speaks.wait()
        return json_response({"name": "Hue Bridge"} | ({"bridgeid": self.id} if self.is_hue else {}))

    async def _pair(self, request: Request) -> Response:
        if not self.is_button_pressed:
            return json_response([{"error": {"type": 101, "address": "", "description": "link button not pressed"}}])
        self.keys[(await request.json())["devicetype"]] = key = secrets.token_urlsafe(30)
        return json_response([{"success": {"username": key}}])

    def _refuse(self, request: Request) -> Response | None:
        if not self.has_v2:
            return Response(status=404)
        if request.headers.get("hue-application-key") not in self.keys.values():
            return Response(status=403, text="<html>Forbidden</html>", content_type="text/html")
        return None

    async def _state(self, request: Request) -> Response:
        answer = self._refuse(request) or json_response({"errors": [], "data": list(self.resources.values())})
        self.was_asked.set()
        await self.speaks.wait()
        return answer

    async def _command(self, request: Request) -> Response:
        if (refusal := self._refuse(request)) is not None:
            return refusal
        if self.refusals:
            self.refusals -= 1
            return Response(status=429)
        if self.failure is not None:
            return json_response({"errors": [{"description": self.failure}], "data": []}, status=400)
        resource_id, body = request.match_info["id"], await request.json()
        self.commands.append((f"{request.match_info['type']}/{resource_id}", body))
        self.times.append(asyncio.get_running_loop().time())
        self._obey(resource_id, copy.deepcopy(body))
        errors = [] if self.warning is None else [{"description": self.warning}]
        return json_response({"errors": errors, "data": [{"rid": resource_id}]}, status=207 if errors else 200)

    async def _add_geofence_client(self, request: Request) -> Response:
        """The library adds one and renames it every minute: the event of that tells it that the stream still works."""
        if (refusal := self._refuse(request)) is not None:
            return refusal
        client = {"id": secrets.token_hex(4), "type": "geofence_client", "name": (await request.json())["name"]}
        self.add(client)
        return json_response({"errors": [], "data": [{"rid": client["id"], "rtype": client["type"]}]}, status=201)

    async def _rename_geofence_client(self, request: Request) -> Response:
        if (refusal := self._refuse(request)) is not None:
            return refusal
        client_id = request.match_info["id"]
        self.change(client_id, name=(await request.json())["name"])
        return json_response({"errors": [], "data": [{"rid": client_id, "rtype": "geofence_client"}]})

    def _obey(self, resource_id: str, body: dict[str, Any]) -> None:
        body.pop("dynamics", None)
        if "recall" in body:
            is_smart = self.resources[resource_id]["type"] == "smart_scene"
            self.change(resource_id, **({"state": "active"} if is_smart else {"status": {"active": "static"}}))
            return
        for feature in ("effects", "timed_effects"):
            if feature in body:
                body[feature] = {"status": body[feature]["effect"]}
        if "color_temperature" in body:
            body["color_temperature"]["mirek_valid"] = True
        elif "color" in body and "color_temperature" in self.resources[resource_id]:
            body["color_temperature"] = {"mirek": None, "mirek_valid": False}
        self.change(resource_id, **body)

    async def _events(self, request: Request) -> StreamResponse:
        if (refusal := self._refuse(request)) is not None:
            return refusal
        if not self.has_stream:
            return Response(status=503)
        response = StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(b": hi\n\n")
        stream: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._streams.add(stream)
        try:
            while (message := await stream.get()) is not None:
                await response.write(message)
        finally:
            self._streams.discard(stream)
            self.stream_ended.set()
        return response


def device(name: str, *services: Resource, archetype: str = "sultan_bulb", model: str = "LCA001") -> list[Resource]:
    """A device with its services. Its id is its name in small letters, and theirs start with it."""
    key = name.lower().replace(" ", "-")
    for number, service in enumerate(services, 1):
        service |= {"id": f"{key}/{service['type']}/{number}", "owner": {"rid": key, "rtype": "device"}}
    return [
        {
            "id": key,
            "type": "device",
            "metadata": {"name": name, "archetype": archetype},
            "product_data": {
                "model_id": model,
                "manufacturer_name": "Signify Netherlands B.V.",
                "product_name": name,
                "product_archetype": archetype,
                "certified": True,
                "software_version": "1.108.7",
            },
            "services": [{"rid": service["id"], "rtype": service["type"]} for service in services],
        },
        *services,
    ]


def light(**features: Any) -> Resource:
    return {"type": "light", "on": {"on": False}, "mode": "normal", **features}


def dimming(brightness: float = 50) -> dict[str, Any]:
    return {"dimming": {"brightness": brightness, "min_dim_level": 2}}


def white(mirek: int | None = 366) -> dict[str, Any]:
    schema = {"mirek_minimum": 153, "mirek_maximum": 500}
    return {"color_temperature": {"mirek": mirek, "mirek_valid": mirek is not None, "mirek_schema": schema}}


def color(x: float = 0.4573, y: float = 0.41) -> dict[str, Any]:
    return {"color": {"xy": {"x": x, "y": y}, "gamut_type": "C"}}


def button(number: int, *values: str) -> Resource:
    return {
        "type": "button",
        "metadata": {"control_id": number},
        "button": {
            "repeat_interval": 800,
            "event_values": values or ("initial_press", "repeat", "short_release", "long_release", "long_press"),
        },
    }


def connectivity(status: str = CONNECTED) -> Resource:
    return {"type": "zigbee_connectivity", "status": status, "mac_address": "00:17:88:01:00:00:00:01"}


def battery(level: int = 80, state: str = "normal") -> Resource:
    return {"type": "device_power", "power_state": {"battery_level": level, "battery_state": state}}


def group(name: str, kind: str, *children: str) -> list[Resource]:
    """A room of devices or a zone of lights, by their ids. Its own id is its name in small letters."""
    key, child = name.lower(), "device" if kind == "room" else "light"
    return [
        {
            "id": key,
            "type": kind,
            "metadata": {"name": name, "archetype": "living_room"},
            "children": [{"rid": rid, "rtype": child} for rid in children],
            "services": [{"rid": f"{key}/lights", "rtype": "grouped_light"}],
        },
        {
            "id": f"{key}/lights",
            "type": "grouped_light",
            "owner": {"rid": key, "rtype": kind},
            "on": {"on": False},
            "dimming": {"brightness": 0},
        },
    ]


def scene(name: str, room: str, active: str = "inactive") -> Resource:
    return {
        "id": f"{room}/{name.lower()}",
        "type": "scene",
        "metadata": {"name": name},
        "group": {"rid": room, "rtype": "room"},
        "actions": [],
        "speed": 0.5,
        "auto_dynamic": False,
        "status": {"active": active},
    }


def smart_scene(name: str, room: str) -> Resource:
    return {
        "id": f"{room}/{name.lower()}",
        "type": "smart_scene",
        "metadata": {"name": name},
        "group": {"rid": room, "rtype": "room"},
        "week_timeslots": [],
        "state": "inactive",
    }


def _itself(bridge_id: str) -> list[Resource]:
    zone = {"time_zone": "Europe/Amsterdam"}
    service = {"type": "bridge", "bridge_id": bridge_id.lower(), "time_zone": zone}
    [itself, bridge, zigbee] = device("Hue Bridge", service, connectivity(), archetype="bridge_v2", model="BSB002")
    itself["product_data"]["software_version"] = "1.70.1970084010"
    return [itself, bridge, zigbee]


def _merge(old: dict[str, Any], new: Mapping[str, Any]) -> None:
    for key, value in new.items():
        if isinstance(value, dict) and isinstance(old.get(key), dict):
            _merge(old[key], value)
        else:
            old[key] = copy.deepcopy(value)
