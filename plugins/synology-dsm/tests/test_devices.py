import unittest
from typing import Any

import reeve
from reeve.testing import Harness, Instance

import simulator
from main import SynologyDsm
from simulator import SERIAL

VOLUME, DISK, OTHER_DISK = f"{SERIAL}-volume_1", f"{SERIAL}-sata1", f"{SERIAL}-sata2"


class NasTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(SynologyDsm, "reeve-plugin.json"))
        self.nas = simulator.Nas()
        await self.nas.listen()
        self.addAsyncCleanup(self.nas.close)

    async def start(self) -> Instance:
        instance = self.reeve.create(**self.nas.configuration)
        await instance.start()
        return instance

    def properties(self, source_id: str) -> dict[str, Any]:
        return {item["key"]: item["currentValue"] for item in self.reeve.states[source_id]["unmappedProperties"]}


class DeviceTests(NasTests):
    async def test_the_nas_its_volumes_and_its_disks_are_devices(self) -> None:
        await self.start()

        names = {source_id: device["friendlyName"] for source_id, device in self.reeve.devices.items()}
        self.assertEqual(
            names,
            {SERIAL: "Archiv", VOLUME: "Archiv Volume 1", DISK: "Archiv Drive 1", OTHER_DISK: "Archiv Drive 2"},
        )
        self.assertEqual({device["deviceKind"] for device in self.reeve.devices.values()}, {"sensor"})
        for source_id, device in self.reeve.devices.items():
            described = [(item["key"], item["valueType"], item["unit"]) for item in device["unmappedProperties"]]
            reported = [
                (item["key"], item["valueType"], item["unit"])
                for item in self.reeve.states[source_id]["unmappedProperties"]
            ]
            self.assertEqual(described, reported)

    async def test_the_nas(self) -> None:
        self.nas.part(simulator.UPGRADE)["update"] = simulator.UPDATE

        await self.start()

        self.assertEqual(self.reeve.states[SERIAL]["temperature"], 41)
        self.assertEqual(
            self.properties(SERIAL),
            {
                "cpuLoad": "9",
                "loadAverage": "0.57",
                "memoryUsage": "24",
                "upload": "45.097",
                "download": "109.549",
                "securityStatus": "safe",
                "version": "DSM 7.2.2-72806 Update 3",
                "updateAvailable": "true",
                "availableVersion": "DSM 7.2.2-72806 Update 4",
            },
        )

    async def test_a_volume(self) -> None:
        await self.start()

        self.assertEqual(self.reeve.states[VOLUME]["temperature"], 32)
        self.assertEqual(
            self.properties(VOLUME), {"status": "normal", "usage": "50.0", "usedSpace": "12.0", "size": "24.0"}
        )

    async def test_a_disk(self) -> None:
        self.nas.part(simulator.STORAGE)["disks"][0] |= {"status": "crashed", "exceed_bad_sector_thr": True}

        await self.start()

        self.assertEqual(self.reeve.states[DISK]["temperature"], 31)
        self.assertEqual(
            self.properties(DISK),
            {"status": "crashed", "smartStatus": "normal", "tooManyBadSectors": "true", "worn": "false"},
        )

    async def test_a_crashed_volume_has_no_size(self) -> None:
        storage = self.nas.part(simulator.STORAGE)
        unknown = simulator.volume(3)
        del unknown["size"]
        storage["volumes"] = [simulator.volume(1, total="0", used="0") | {"status": "crashed"}, unknown]
        storage["storagePools"] = []

        await self.start()

        self.assertEqual(
            self.properties(VOLUME), {"status": "crashed", "usage": None, "usedSpace": "0.0", "size": "0.0"}
        )
        self.assertIsNone(self.reeve.states[VOLUME]["temperature"])
        self.assertEqual(
            self.properties(f"{SERIAL}-volume_3"),
            {"status": "normal", "usage": None, "usedSpace": None, "size": None},
        )

    async def test_what_a_nas_does_not_know_is_left_open(self) -> None:
        del self.nas.part(simulator.INFO)["temperature"]
        self.nas.errors = {
            simulator.LOAD: 1055,
            simulator.SECURITY: 103,
            simulator.UPGRADE: 5200,
            simulator.NETWORK: 100,
        }

        await self.start()

        self.assertNotIn("temperature", self.reeve.devices[SERIAL])
        self.assertEqual(self.reeve.devices[SERIAL]["friendlyName"], "DS923+")
        known = {key: value for key, value in self.properties(SERIAL).items() if value is not None}
        self.assertEqual(known, {"version": "DSM 7.2.2-72806 Update 3"})
        self.assertEqual(self.properties(VOLUME)["status"], "normal")

    async def test_changes_and_disks_that_come_and_go_follow(self) -> None:
        await self.start()
        storage = self.nas.part(simulator.STORAGE)

        storage["volumes"][0]["status"] = "degraded"
        storage["disks"][1:] = [simulator.disk(3)]
        await self.reeve.advance(15 * 60)

        self.assertEqual(self.properties(VOLUME)["status"], "degraded")
        self.assertFalse(self.reeve.online[OTHER_DISK])
        self.assertTrue(self.reeve.online[f"{SERIAL}-sata3"])

    async def test_the_nas_is_asked_every_fifteen_minutes(self) -> None:
        await self.start()

        await self.reeve.advance(14 * 60)
        self.assertEqual(self.nas.count(simulator.STORAGE, "load_info"), 1)
        await self.reeve.advance(60)
        self.assertEqual(self.nas.count(simulator.STORAGE, "load_info"), 2)

    async def test_a_sensor_takes_no_commands(self) -> None:
        instance = await self.start()

        with self.assertRaisesRegex(reeve.PluginError, "takes no commands"):
            await instance.command(DISK, {"sensor.temperature": 20})


class ActionTests(NasTests):
    async def test_the_nas_is_restarted_and_shut_down_only_after_a_question(self) -> None:
        instance = await self.start()

        menu = await instance.call("menu.get")
        self.assertEqual([action["label"] for action in menu["actions"]], ["Restart the NAS", "Shut down the NAS"])
        for action, method in zip(menu["actions"], ("reboot", "shutdown"), strict=True):
            with self.subTest(method=method):
                question = await instance.call("action_flow.start", {"actionId": action["actionId"]})
                self.assertEqual((question["mode"], question["title"]), ("InfoMessage", f"{action['label']}?"))
                self.assertEqual(self.nas.count(simulator.SYSTEM, method), 0)

                done = await self.confirm(instance, action["actionId"])

                self.assertEqual(done["kind"], "Finish")
                self.assertEqual(self.nas.count(simulator.SYSTEM, method), 1)

    async def test_an_action_that_the_nas_refuses_says_so(self) -> None:
        instance = await self.start()
        self.nas.is_administrator = False

        done = await self.confirm(instance, "restart")

        self.assertEqual(done["kind"], "Error")
        self.assertIn("administrators", done["message"])

    async def confirm(self, instance: Instance, action: str) -> Any:
        some_id = "3f2b8f0e-5d0c-4a55-9d53-5a8f2a6c1c11"
        request: dict[str, Any] = {"actionId": action, "flowId": "f1", "userId": some_id, "stepId": "confirm"}
        request |= {"answers": {}, "priorStepAnswers": {}}
        return await instance.call("action_flow.submit", request)
