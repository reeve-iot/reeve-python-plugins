import json
import logging
import unittest
from collections.abc import Mapping
from typing import Any
from unittest import mock

import reeve
from reeve.testing import Harness, Instance

import connection
import simulator
from main import CONFIGURED, LOGIN_REFUSED, SIGN_IN, Shelly
from simulator import MAC, switch

ID = "3f2b8f0e-5d0c-4a55-9d53-5a8f2a6c1c11"
REDACTED = "***REDACTED***"
RELAY = f"{MAC}-switch:0"
TURN_ON = {"switch.channels[0].isOn": True}
PASSWORD, OTHER_PASSWORD = "Hallway-Ö7", "Garden-Ł9"


class Log(logging.Handler):
    """Everything that the plugin and its libraries write at any level."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


class MainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(Shelly, "reeve-plugin.json"))
        root, self.log = logging.getLogger(), Log()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.NOTSET)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, self.log)

    async def asyncTearDown(self) -> None:
        """Whatever a test does, neither the passwords nor the answers made with them are anywhere to be read."""
        said = [self.reeve.asked("issue.raise"), self.reeve.devices, self.reeve.states]
        text = "\n".join([*self.log.lines, json.dumps(said, ensure_ascii=False)])
        for secret in (PASSWORD, OTHER_PASSWORD, "cnonce"):
            self.assertNotIn(secret, text)

    async def listen(self, device: simulator.Device | None = None, **options: Any) -> simulator.Device:
        device = device or simulator.Device(switch(0), **options)
        await device.listen()
        self.addAsyncCleanup(device.close)
        return device

    async def start(self, device: simulator.Device, password: str | None = None) -> Instance:
        instance = self.reeve.create(host=device.address, password=password)
        await instance.start()
        return instance

    async def assert_does_not_start(self, device: simulator.Device, reason: str) -> None:
        with self.assertRaisesRegex(reeve.PluginError, reason):
            await self.start(device)

    async def health(self, instance: Instance) -> Any:
        return await instance.call("health.get")


class ConnectionTests(MainTests):
    async def test_a_change_at_the_device_shows_without_a_question(self) -> None:
        device = await self.listen()
        await self.start(device)

        await device.change("switch:0", output=True)
        await self.reeve.until(lambda: self.reeve.states[RELAY]["channels"][0]["isOn"])
        await self.reeve.advance(120)

        self.assertEqual(device.connections, 1)

    async def test_a_lost_connection_is_opened_again_at_once(self) -> None:
        device = await self.listen()
        await self.start(device)
        device.status["switch:0"]["output"] = True

        await device.drop()
        await self.reeve.until(lambda: self.reeve.states[RELAY]["channels"][0]["isOn"])

        self.assertEqual(device.connections, 2)

    async def test_a_device_that_is_away_comes_back(self) -> None:
        device = await self.listen()
        instance = await self.start(device)

        await device.close()
        await self.reeve.until(lambda: not self.reeve.online[RELAY])
        health = await self.health(instance)
        self.assertEqual(health["status"], "Degraded")
        self.assertIn(f"No Shelly device answers at {device.address}", health["message"])
        with self.assertRaisesRegex(reeve.PluginError, "cannot be reached"):
            await instance.command(RELAY, TURN_ON)

        await device.listen()
        await self.reeve.advance(15)
        self.assertTrue(self.reeve.online[RELAY])
        self.assertEqual(await self.health(instance), {"status": "Healthy"})
        await instance.command(RELAY, TURN_ON)
        self.assertEqual(len(device.calls), 1)

    async def test_a_new_name_at_the_device_shows(self) -> None:
        device = await self.listen()
        await self.start(device)

        device.config["sys"]["device"]["name"] = "Porch"
        await device.happen("sys", "config_changed", cfg_rev=12)

        await self.reeve.until(lambda: self.reeve.devices[RELAY]["friendlyName"] == "Porch")
        self.assertTrue(self.reeve.online[RELAY])

    async def test_a_command_that_the_device_refuses(self) -> None:
        device = await self.listen()
        instance = await self.start(device)
        device.failure = {"code": -109, "message": "Overtemperature condition present!"}

        with self.assertRaisesRegex(reeve.PluginError, "Hall did not take the command: Overtemperature"):
            await instance.command(RELAY, TURN_ON)

    async def test_a_silent_device_is_given_up(self) -> None:
        device = await self.listen()
        device.goes_on.clear()

        with mock.patch.object(connection, "OPEN_SECONDS", 0.2):
            await self.assert_does_not_start(device, "No Shelly device answers")

        self.assertEqual(len(self.reeve.devices), 0)

    async def test_a_stop_closes_the_connection(self) -> None:
        device = await self.listen()
        instance = await self.start(device)

        await instance.stop()

        await self.reeve.until(lambda: not device.sockets)

    async def test_devices_that_do_not_work_with_the_plugin(self) -> None:
        first = {"type": "SHSW-25", "mac": MAC, "auth": False, "fw": "20230913-112234/v1.14.0-gcb84623"}
        for device, reason in (
            (simulator.Stranger(first), "is of generation 1. This plugin works with the generations 2, 3 and 4"),
            (simulator.Stranger({"name": "Toaster"}), "does not answer like a Shelly"),
            (simulator.Stranger([1, 2]), "does not answer like a Shelly"),
            (simulator.Stranger("<html>Printer</html>"), "does not answer like a Shelly"),
            (simulator.Device(firmware="20220101-000000/0.9.0-g0000000"), "Update the firmware"),
            (simulator.Device(wakeup_period=7200), "Hall runs on a battery and sleeps"),
        ):
            with self.subTest(reason=reason):
                await self.assert_does_not_start(await self.listen(device), reason)
        with self.assertRaisesRegex(reeve.PluginError, "does not answer like a Shelly"):
            await self.reeve.create(host="192.0.2.20:port").start()


class PasswordTests(MainTests):
    async def test_a_protected_device_works_with_its_password(self) -> None:
        device = await self.listen(password=PASSWORD)
        instance = await self.start(device, PASSWORD)

        await instance.command(RELAY, TURN_ON)

        self.assertEqual((device.calls, device.refusals), ([("Switch.Set", {"id": 0, "on": True})], 0))
        self.assertEqual(self.reeve.asked("issue.raise"), [])

    async def test_a_refused_password_is_tried_once_and_does_not_fail_the_start(self) -> None:
        device = await self.listen(password=PASSWORD)
        instance = await self.start(device, OTHER_PASSWORD)
        await self.reeve.advance(300)

        self.assertEqual((device.refusals, device.connections), (1, 1))
        self.assertEqual(self.reeve.devices, {})
        text = f"The Shelly device at {device.address} does not accept the password."
        self.assertEqual(await self.health(instance), {"status": "Degraded", "message": text})
        [issue] = self.reeve.asked("issue.raise")
        self.assertEqual((issue["code"], issue["message"], issue["repairFlowId"]), (LOGIN_REFUSED, text, SIGN_IN))

    async def test_a_device_that_got_a_password_later_asks_for_it(self) -> None:
        device = await self.listen()
        await self.start(device)

        device.password = PASSWORD
        await device.drop()
        await self.reeve.until(lambda: self.reeve.asked("issue.raise"))
        await self.reeve.advance(300)

        self.assertEqual(device.connections, 2)
        self.assertFalse(self.reeve.online[RELAY])
        self.assertIn("wants a password", self.reeve.asked("issue.raise")[0]["message"])

    async def test_a_password_that_a_command_finds_changed(self) -> None:
        device = await self.listen(password=PASSWORD)
        instance = await self.start(device, PASSWORD)
        device.password = OTHER_PASSWORD

        with self.assertRaisesRegex(reeve.PluginError, "Hall does not accept the password"):
            await instance.command(RELAY, TURN_ON)
        await self.reeve.advance(300)

        self.assertEqual((device.calls, device.connections), ([], 2))
        self.assertEqual(len(self.reeve.asked("issue.raise")), 1)

    async def repair(self, instance: Instance | None, password: str) -> Any:
        form = await (instance or self.reeve).call("repair_flow.start", {"repairFlowId": SIGN_IN})
        self.assertEqual([field["name"] for field in form["fields"]], ["password"])
        request = {"repairFlowId": SIGN_IN, "flowId": "p0Lw_1aa", "userId": ID, "pluginInstanceId": ID, "issueId": ID}
        request |= {"stepId": form["id"], "answers": {"password": password}, "priorStepAnswers": {}}
        return await (instance or self.reeve).call("repair_flow.submit", request)

    async def test_the_repair_takes_a_new_password(self) -> None:
        for is_running in (True, False):
            with self.subTest(is_running=is_running):
                device = await self.listen(password=PASSWORD)
                saved = {"host": device.address, "password": OTHER_PASSWORD}
                self.reeve.answer("settings.config.get", {"config": saved})
                instance = await self.start(device, OTHER_PASSWORD) if is_running else None

                wrong = await self.repair(instance, OTHER_PASSWORD)
                done = await self.repair(instance, PASSWORD)

                self.assertEqual((wrong["kind"], done["kind"]), ("Retry", "Finish"))
                request = self.reeve.asked("settings.config.save")[-1]
                self.assertEqual(request["config"], saved | {"password": PASSWORD})
                self.assertEqual(request["sensitiveFieldNames"], ["password"])
                if instance is not None:
                    self.assertTrue(self.reeve.online[RELAY])
                    self.assertEqual(await self.health(instance), {"status": "Healthy"})
                    self.assertEqual(self.reeve.asked("issue.clear")[-1], {"code": LOGIN_REFUSED})


class ConfigFlowTests(MainTests):
    async def submit(self, step: str, answers: Mapping[str, Any], **before: Any) -> Any:
        request = {"flowId": "Kq3x-Zw81", "userId": ID, "stepId": step, "answers": answers, "priorStepAnswers": before}
        return await self.reeve.call("config_flow.submit", request)

    async def test_an_open_device_is_not_asked_for_a_password(self) -> None:
        device = await self.listen()

        form = await self.reeve.call("config_flow.start")
        done = await self.submit(form["id"], {"host": f" {device.address} "})

        self.assertEqual([field["name"] for field in form["fields"]], ["host"])
        self.assertEqual(done, {"kind": "Finish", "finalConfig": {"host": device.address}})
        await self.reeve.until(lambda: not device.sockets)

    async def test_a_protected_device_is_asked_for_its_password(self) -> None:
        device = await self.listen(password=PASSWORD)
        address = {"host": device.address}

        asked = await self.submit("device", address)
        self.assertEqual(device.connections, 0)
        empty = await self.submit("password", {"password": ""}, device=address)
        wrong = await self.submit("password", {"password": OTHER_PASSWORD}, device=address)
        done = await self.submit("password", {"password": PASSWORD}, device=address)

        self.assertTrue(asked["step"]["allowBack"])
        [field] = asked["step"]["fields"]
        self.assertEqual((field["name"], field["type"], field["required"]), ("password", "Password", True))
        self.assertEqual([answer["kind"] for answer in (empty, wrong)], ["Retry", "Retry"])
        self.assertIn("does not accept the password", wrong["message"])
        self.assertEqual(done, {"kind": "Finish", "finalConfig": address | {"password": PASSWORD}})

    async def test_a_saved_password_can_be_kept(self) -> None:
        device = await self.listen(password=PASSWORD)
        address = {"host": device.address}
        before = {"device": address, CONFIGURED: {"host": "192.0.2.20", "password": REDACTED}}

        asked = await self.submit("device", address, **{CONFIGURED: before[CONFIGURED]})
        done = await self.submit("password", {"password": ""}, **before)

        self.assertFalse(asked["step"]["fields"][0]["required"])
        self.assertEqual(done, {"kind": "Finish", "finalConfig": address | {"password": REDACTED}})

    async def test_devices_that_do_not_work_are_refused(self) -> None:
        first = {"type": "SHSW-25", "mac": MAC, "auth": True, "fw": "20230913-112234/v1.14.0-gcb84623"}
        for device, reason in (
            (simulator.Stranger(first), "generation 1"),
            (simulator.Device(switch(0), wakeup_period=7200), "runs on a battery and sleeps"),
            (simulator.Device(simulator.component("boolean:200", {"value": True})), "Hall has nothing that this"),
        ):
            with self.subTest(reason=reason):
                await self.listen(device)
                refused = await self.submit("device", {"host": device.address})
                self.assertEqual(refused["kind"], "Retry")
                self.assertIn(reason, refused["message"])
