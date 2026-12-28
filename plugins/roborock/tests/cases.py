import base64
import gzip
import json
import logging
import unittest
from typing import Any

from reeve.testing import Harness, Instance

from main import Roborock
from simulator import Cloud, ListeningVacuum


class Log(logging.Handler):
    """Everything that the plugin and its libraries write at any level."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


class RoborockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.clouds: list[Cloud] = []
        self.said: list[Any] = []
        self.storage: dict[str, Any] = {}
        root, self.log = logging.getLogger(), Log()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.NOTSET)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, self.log)
        self.reeve = await self.enterAsyncContext(Harness(Roborock, "reeve-plugin.json"))
        self.reeve.answer("connection.acquire", {"held": True})
        self.reeve.answer("storage.put", self._put)
        self.reeve.answer("storage.read.open", self._read)
        self.reeve.answer("storage.delete", self._delete)

    async def asyncTearDown(self) -> None:
        """Whatever a test does, nothing of the sign-in and no key of a device is to be read anywhere."""
        said = [self.said, self.reeve.asked("issue.raise"), self.reeve.devices, self.reeve.states]
        text = "\n".join([*self.log.lines, json.dumps(said, ensure_ascii=False)])
        for cloud in self.clouds:
            for secret in cloud.secrets:
                self.assertNotIn(secret, text)

    def _put(self, request: Any) -> None:
        self.assertTrue(request["sensitive"])
        self.assertLessEqual(len(base64.b64decode(request["data"])), 256 * 1024)
        self.storage[request["key"]] = request["data"]

    def _read(self, request: Any) -> dict[str, Any]:
        data = self.storage.get(request["key"])
        return {"found": data is not None, "data": data or "", "end": True}

    def _delete(self, request: Any) -> dict[str, Any]:
        return {"deleted": self.storage.pop(request["key"], None) is not None}

    def stored(self) -> Any:
        """What the plugin keeps about the devices."""
        return json.loads(gzip.decompress(base64.b64decode(self.storage["devices"])))

    def store(self, **changes: Any) -> None:
        text = json.dumps(self.stored() | changes)
        self.storage["devices"] = base64.b64encode(gzip.compress(text.encode())).decode()

    async def listen(self, *robots: Any) -> Cloud:
        cloud = Cloud(*robots)
        self.clouds.append(cloud)
        for robot in robots:
            if isinstance(robot, ListeningVacuum):
                await robot.listen()
        await cloud.listen()
        self.addAsyncCleanup(cloud.close)
        self.reeve.answer("egress.proxy", cloud.proxy.answer)
        self.enterContext(cloud.reached())
        return cloud

    async def start(self, *robots: Any) -> tuple[Cloud, Instance]:
        cloud = await self.listen(*robots)
        return cloud, await self.start_instance(cloud)

    async def start_instance(self, cloud: Cloud) -> Instance:
        instance = self.reeve.create(**cloud.configuration)
        await instance.start()
        return instance

    async def health(self, instance: Instance) -> Any:
        health = await instance.call("health.get")
        self.said.append(health)
        return health

    async def write(self, instance: Instance, source_id: str, **values: Any) -> None:
        name = next(iter(values)) if len(values) == 1 else "composite"
        request = {"sourceId": source_id, "commandName": name, "payloadJson": json.dumps(values)}
        await instance.call("input.command_raw", request)
