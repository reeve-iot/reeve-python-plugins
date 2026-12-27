import asyncio
import json
import logging
import time
import unittest
from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

import reeve
from reeve.testing import Harness, Instance

import connection
import simulator
from main import CERTIFICATE_CHANGED, LOGIN_REFUSED, SIGN_IN, TRUST, FritzBox

ID = "3f2b8f0e-5d0c-4a55-9d53-5a8f2a6c1c11"
PLUG, OTHER_PLUG = "08761 0000002", "08761 0000003"
TURN_OFF = {"outlet.channels[0].isOn": False}
REDACTED = "***REDACTED***"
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
        self.boxes: list[simulator.Box] = []
        self.reeve = await self.enterAsyncContext(Harness(FritzBox, "reeve-plugin.json"))
        root, self.log = logging.getLogger(), Log()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.NOTSET)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, self.log)

    async def asyncTearDown(self) -> None:
        """Whatever a test does, the password, its answers to the box and the sessions are nowhere to be read."""
        said = [self.reeve.asked("issue.raise"), self.reeve.devices, self.reeve.states]
        text = "\n".join([*self.log.lines, json.dumps(said, ensure_ascii=False)])
        for box in self.boxes:
            for secret in box.secrets:
                self.assertNotIn(secret, text)

    async def listen(self, *devices: simulator.Device, **options: Any) -> simulator.Box:
        box = simulator.Box(devices=list(devices or [simulator.plug()]), **options)
        self.boxes.append(box)
        await box.listen()
        self.addAsyncCleanup(box.close)
        return box

    async def start(self, box: simulator.Box, **changes: Any) -> Instance:
        instance = self.reeve.create(**box.configuration | changes)
        await instance.start()
        return instance

    async def assert_does_not_start(self, box: simulator.Box, reason: str, **changes: Any) -> None:
        with self.assertRaisesRegex(reeve.PluginError, reason):
            await self.start(box, **changes)

    async def health(self, instance: Instance) -> Any:
        return await instance.call("health.get")


class SessionTests(MainTests):
    async def test_one_session_is_used_until_the_stop_ends_it(self) -> None:
        for has_old_login in (False, True):
            with self.subTest(has_old_login=has_old_login):
                box = await self.listen(has_old_login=has_old_login)
                instance = await self.start(box)
                [session] = box.sessions

                await self.reeve.advance(60)
                await instance.command(PLUG, TURN_OFF)
                self.assertEqual(box.sessions, [session])

                await instance.stop()
                self.assertEqual(box.sessions, [])
                await self.reeve.advance(60)
                self.assertEqual(box.sessions, [])

    async def test_an_expired_session_is_replaced(self) -> None:
        box = await self.listen()
        instance = await self.start(box)

        box.sessions.clear()
        await self.reeve.advance(30)
        self.assertEqual((len(box.sessions), self.reeve.online[PLUG]), (1, True))
        box.sessions.clear()
        await instance.command(PLUG, TURN_OFF)

        self.assertEqual(len(box.sent("setswitchoff")), 1)
        self.assertFalse(self.reeve.states[PLUG]["channels"][0]["isOn"])
        self.assertEqual((await self.health(instance))["status"], "Healthy")

    async def test_a_user_without_the_right_is_told(self) -> None:
        box = await self.listen(has_right=False)

        await self.assert_does_not_start(box, "Give the user the right Smart Home")

        self.assertEqual((box.sessions, box.wrong_logins), ([], 0))
        self.assertEqual(self.reeve.asked("issue.raise"), [])

    async def test_a_box_that_is_away_comes_back(self) -> None:
        box = await self.listen()
        instance = await self.start(box)

        await box.close()
        await self.reeve.advance(30)
        self.assertFalse(self.reeve.online[PLUG])
        text = f"The FRITZ!Box at {box.address} does not answer."
        self.assertEqual(await self.health(instance), {"status": "Degraded", "message": text})
        with self.assertRaisesRegex(reeve.PluginError, "does not answer"):
            await instance.command(PLUG, TURN_OFF)

        box.sessions.clear()
        await box.listen()
        await self.reeve.advance(30)
        self.assertTrue(self.reeve.online[PLUG])
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_another_device_is_not_taken_for_a_box(self) -> None:
        for page in (b"<html><body>Printer</body>", b"<status>ok</status>", b""):
            with self.subTest(page=page):
                await self.assert_does_not_start(await self.listen(page=page), "does not answer like a FRITZ!Box")


class RefusedLoginTests(MainTests):
    async def test_a_wrong_password_is_tried_once(self) -> None:
        box = await self.listen()
        instance = await self.start(box)

        box.password = "another one"
        box.sessions.clear()
        await self.reeve.advance(30)
        asked = box.asked
        await self.reeve.advance(300)
        with self.assertRaisesRegex(reeve.PluginError, "does not accept the user reeve or the password"):
            await instance.command(PLUG, TURN_OFF)

        self.assertEqual((box.wrong_logins, box.asked), (1, asked))
        self.assertFalse(self.reeve.online[PLUG])
        [issue] = self.reeve.asked("issue.raise")
        self.assertEqual((issue["code"], issue["repairFlowId"]), (LOGIN_REFUSED, SIGN_IN))

    async def test_a_start_with_a_wrong_password_fails(self) -> None:
        box = await self.listen()

        await self.assert_does_not_start(box, "does not accept the user reeve or the password", password="wrong")

        self.assertEqual(box.wrong_logins, 1)
        self.assertEqual(len(self.reeve.asked("issue.raise")), 1)

    async def test_no_login_is_tried_while_the_box_blocks_them(self) -> None:
        box = await self.listen()
        box.blocked_seconds = 64

        await self.assert_does_not_start(box, "blocks logins for another 64 seconds")
        self.assertEqual(self.reeve.asked("issue.raise"), [])
        box.blocked_seconds = 0
        await self.start(box)

        self.assertTrue(self.reeve.online[PLUG])

    async def repair(self, instance: Instance | None, operation: str, **answers: str) -> Any:
        request: dict[str, Any] = {"repairFlowId": SIGN_IN}
        if operation == "repair_flow.submit":
            request |= {"flowId": "p0Lw_1aa", "userId": ID, "pluginInstanceId": ID, "issueId": ID}
            request |= {"stepId": "login", "answers": answers, "priorStepAnswers": {}}
        return await (self.reeve if instance is None else instance).call(operation, request)

    async def test_the_repair_takes_a_new_login(self) -> None:
        box = await self.listen()
        saved = {"host": box.address, "username": "reeve", "password": box.password, "verifyCertificate": "True"}
        self.reeve.answer("settings.config.get", {"config": saved})
        instance = await self.start(box)
        box.password = "Neu-Ö8"
        box.secrets.append(box.password)
        box.sessions.clear()
        await self.reeve.advance(30)
        self.assertFalse(self.reeve.online[PLUG])

        form = await self.repair(instance, "repair_flow.start")
        blocked = await self.repair(instance, "repair_flow.submit", username="reeve", password="Neu-Ö8")
        box.blocked_seconds = 0
        done = await self.repair(instance, "repair_flow.submit", username="reeve", password="Neu-Ö8")

        self.assertEqual([field["name"] for field in form["fields"]], ["username", "password"])
        self.assertEqual(form["fields"][0]["defaultValue"], "reeve")
        self.assertEqual(blocked["kind"], "Retry")
        self.assertIn("blocks logins", blocked["message"])
        self.assertEqual(done["kind"], "Finish")
        [request] = self.reeve.asked("settings.config.save")
        self.assertEqual(request["config"], saved | {"password": "Neu-Ö8"})
        self.assertEqual(request["sensitiveFieldNames"], ["password"])
        self.assertTrue(self.reeve.online[PLUG])
        self.assertEqual(self.reeve.asked("issue.clear")[-1], {"code": LOGIN_REFUSED})
        self.assertEqual(len(box.sessions), 1)

    async def test_the_repair_works_for_an_instance_that_did_not_start(self) -> None:
        box = await self.listen()
        saved = {"host": box.address, "username": "reeve", "password": "old"}
        self.reeve.answer("settings.config.get", {"config": saved})

        done = await self.repair(None, "repair_flow.submit", username=box.user, password=box.password)

        self.assertEqual(done["kind"], "Finish")
        self.assertEqual(box.sessions, [])
        [request] = self.reeve.asked("settings.config.save")
        self.assertEqual(request["config"], saved | {"password": box.password})


class CertificateTests(MainTests):
    async def test_the_certificate_of_a_box_is_accepted_only_when_the_check_is_off(self) -> None:
        box = await self.listen(is_secure=True)

        await self.assert_does_not_start(box, "certificate")
        self.assertEqual(box.asked, 0)
        await self.start(box, verifyCertificate=False, certificate=box.certificate)

        self.assertTrue(self.reeve.online[PLUG])

    async def replaced(self, box: simulator.Box, instance: Instance | None = None) -> simulator.Box:
        """Another device with a certificate of its own takes the address of the box."""
        await box.close()
        other = simulator.Box(devices=[simulator.plug()], is_secure=True)
        other.port = box.port
        self.boxes.append(other)
        await other.listen()
        self.addAsyncCleanup(other.close)
        if instance is not None:
            await self.reeve.advance(30)
        return other

    async def trust(self, instance: Instance | None, step: str, **answers: str) -> Any:
        request = {"repairFlowId": TRUST, "flowId": "p0Lw_1aa", "userId": ID, "pluginInstanceId": ID, "issueId": ID}
        request |= {"stepId": step, "answers": answers, "priorStepAnswers": {}}
        return await (instance or self.reeve).call("repair_flow.submit", request)

    def saved(self, box: simulator.Box, **changes: str) -> dict[str, str]:
        saved = {**box.configuration, "verifyCertificate": "False", **changes}
        self.reeve.answer("settings.config.get", {"config": saved})
        return saved

    async def start_unchecked(self, box: simulator.Box, certificate: str | None) -> Instance:
        return await self.start(box, verifyCertificate=False, certificate=certificate)

    async def test_a_device_with_another_certificate_gets_no_answer_to_a_login(self) -> None:
        box = await self.listen(is_secure=True)
        instance = await self.start_unchecked(box, box.certificate)

        other = await self.replaced(box, instance)
        online, health = self.reeve.online[PLUG], await self.health(instance)
        [issue] = self.reeve.asked("issue.raise")
        await other.close()
        await box.listen()
        await self.reeve.advance(30)

        self.assertEqual((other.asked, online), (0, False))
        self.assertIn("another certificate", health["message"])
        self.assertEqual((issue["code"], issue["repairFlowId"]), (CERTIFICATE_CHANGED, TRUST))
        self.assertTrue(self.reeve.online[PLUG])
        self.assertIn({"code": CERTIFICATE_CHANGED}, self.reeve.asked("issue.clear"))

    async def test_a_new_certificate_is_trusted_once_it_is_confirmed(self) -> None:
        box = await self.listen(is_secure=True)
        saved = self.saved(box, certificate=box.certificate)
        instance = await self.start_unchecked(box, box.certificate)
        other = await self.replaced(box, instance)

        ready = await instance.call("repair_flow.start", {"repairFlowId": TRUST})
        form = await self.trust(instance, ready["id"])
        [field] = form["step"]["fields"]
        self.assertEqual((field["defaultValue"], other.asked), (other.certificate, 0))
        done = await self.trust(instance, form["step"]["id"], certificate=field["defaultValue"])

        self.assertEqual(done["kind"], "Finish")
        [request] = self.reeve.asked("settings.config.save")
        self.assertEqual(request["config"], saved | {"certificate": other.certificate})
        self.assertEqual(request["sensitiveFieldNames"], ["password"])
        self.assertTrue(self.reeve.online[PLUG])

    async def test_a_new_certificate_is_confirmed_without_the_instance(self) -> None:
        box = await self.listen(is_secure=True)
        self.saved(box, certificate="ab" * 32)
        await self.assert_does_not_start(box, "another certificate", verifyCertificate=False, certificate="ab" * 32)
        self.assertEqual(box.asked, 0)

        form = await self.trust(None, "ready")
        wrong = await self.trust(None, form["step"]["id"], certificate="no")
        done = await self.trust(None, form["step"]["id"], certificate=form["step"]["fields"][0]["defaultValue"])

        self.assertEqual((wrong["kind"], done["kind"]), ("Retry", "Finish"))
        self.assertEqual(self.reeve.asked("settings.config.save")[-1]["config"]["certificate"], box.certificate)

    def keep(self, configuration: dict[str, str]) -> dict[str, str]:
        """Settings that remember what is saved."""

        def save(request: Any) -> None:
            stored.clear()
            stored.update(request["config"])

        stored = dict(configuration)
        self.reeve.answer("host.info", INFO)
        self.reeve.answer("settings.config.get", lambda _: {"config": dict(stored)})
        self.reeve.answer("settings.config.save", save)
        return stored

    async def test_an_instance_from_before_the_update_remembers_the_certificate(self) -> None:
        box = await self.listen(is_secure=True)
        saved = self.saved(box)
        stored = self.keep(saved)
        self.reeve.answer("settings.config.save", reeve.HostError("The settings are away.", "INTERNAL"))
        instance = await self.start_unchecked(box, None)
        await self.reeve.advance(120)
        self.assertTrue(self.reeve.online[PLUG])
        self.assertEqual(len([line for line in self.log.lines if "could not be saved" in line]), 1)
        stored = self.keep(stored)
        await self.reeve.advance(120)

        self.assertEqual(stored, saved | {"certificate": box.certificate})
        saves = len(self.reeve.asked("settings.config.save"))
        await instance.stop()
        instance = self.reeve.create(**stored)
        await instance.start()
        await self.reeve.advance(120)
        self.assertEqual(len(self.reeve.asked("settings.config.save")), saves)
        other = await self.replaced(box, instance)
        self.assertEqual(other.asked, 0)

    async def test_the_certificate_that_another_replica_remembered_counts(self) -> None:
        for is_late in (False, True):
            with self.subTest(is_late=is_late):
                box = await self.listen(is_secure=True)
                stored = self.keep(self.saved(box))
                if is_late:
                    instance = await self.start_unchecked(box, None)
                    stored["certificate"] = "ab" * 32
                    await self.reeve.advance(30)
                    self.assertIn("another certificate", (await self.health(instance))["message"])
                else:
                    stored["certificate"] = "ab" * 32
                    await self.assert_does_not_start(box, "another certificate", verifyCertificate=False)
                asked = box.asked
                await self.reeve.advance(60)
                self.assertEqual((stored["certificate"], box.asked), ("ab" * 32, asked))

    async def test_a_device_that_refuses_the_login_is_not_remembered(self) -> None:
        box = await self.listen(is_secure=True)
        await self.assert_does_not_start(box, "does not accept", verifyCertificate=False, password="wrong")
        self.assertEqual(self.reeve.asked("settings.config.save"), [])

    async def test_a_new_login_goes_only_to_the_box_that_is_known(self) -> None:
        box = await self.listen(is_secure=True)
        self.saved(box, certificate=box.certificate)
        answers = box.configuration | {"verifyCertificate": False}
        configured = answers | {"certificate": box.certificate, "password": REDACTED}
        other = await self.replaced(box)

        request = {"flowId": "Kq3x-Zw81", "userId": ID, "stepId": "box", "answers": answers}
        prior = {"priorStepAnswers": {"__options_flow_prior__": configured}}
        edited = await self.reeve.call("config_flow.submit", request | prior)
        request = {"repairFlowId": SIGN_IN, "flowId": "p0Lw_1aa", "userId": ID, "pluginInstanceId": ID, "issueId": ID}
        request |= {"stepId": "login", "answers": {"username": box.user, "password": box.password}}
        repaired = await self.reeve.call("repair_flow.submit", request | {"priorStepAnswers": {}})

        self.assertEqual((edited["kind"], repaired["kind"], other.asked), ("Retry", "Retry", 0))

    async def test_a_box_without_https_is_told(self) -> None:
        box = await self.listen()

        await self.assert_does_not_start(
            box, "offers no encrypted connection", host=box.address.replace("http:", "https:")
        )


class SlowBoxTests(MainTests):
    async def test_requests_wait_for_each_other(self) -> None:
        box = await self.listen(simulator.plug(), simulator.plug(OTHER_PLUG))
        instance = await self.start(box)

        await asyncio.gather(
            instance.command(PLUG, TURN_OFF), instance.command(OTHER_PLUG, TURN_OFF), self.reeve.advance(30)
        )

        self.assertEqual((len(box.sent("setswitchoff")), box.most_at_once), (2, 1))

    async def test_a_slow_box_does_not_hold_up_another_one(self) -> None:
        slow, quick = await self.listen(), await self.listen(simulator.plug(OTHER_PLUG))
        slow_instance, quick_instance = await self.start(slow), await self.start(quick)

        slow.goes_on.clear()
        waiting = asyncio.create_task(slow_instance.command(PLUG, TURN_OFF))
        await slow.is_waiting.wait()
        await quick_instance.command(OTHER_PLUG, TURN_OFF)

        self.assertFalse(waiting.done())
        self.assertFalse(self.reeve.states[OTHER_PLUG]["channels"][0]["isOn"])
        slow.goes_on.set()
        await waiting
        self.assertFalse(self.reeve.states[PLUG]["channels"][0]["isOn"])

    async def test_a_stop_does_not_wait_for_a_request(self) -> None:
        box = await self.listen()
        instance = await self.start(box)
        box.goes_on.clear()
        waiting = asyncio.create_task(instance.command(PLUG, TURN_OFF))
        await box.is_waiting.wait()

        before = time.monotonic()
        await instance.stop()

        self.assertLess(time.monotonic() - before, 1)
        waiting.cancel()
        await asyncio.wait([waiting])

    async def test_a_request_that_takes_too_long_is_given_up(self) -> None:
        box = await self.listen()
        instance = await self.start(box)

        with patch.object(connection, "TIMEOUT_SECONDS", 0.2):
            box.goes_on.clear()
            for _ in range(2):
                with self.assertRaisesRegex(reeve.PluginError, "does not answer"):
                    await instance.command(PLUG, TURN_OFF)
        self.assertEqual(box.at_once, 1)
        box.goes_on.set()
        await self.reeve.advance(30)

        self.assertTrue(self.reeve.online[PLUG])
        self.assertEqual(box.most_at_once, 1)


class ConfigFlowTests(MainTests):
    async def submit(self, answers: Mapping[str, Any], *, configured: Mapping[str, Any] | None = None) -> Any:
        return await self.reeve.call(
            "config_flow.submit",
            {
                "flowId": "Kq3x-Zw81",
                "userId": ID,
                "stepId": "box",
                "answers": answers,
                "priorStepAnswers": {} if configured is None else {"__options_flow_prior__": configured},
            },
        )

    async def test_a_login_that_works_is_saved(self) -> None:
        box = await self.listen()
        answers = box.configuration | {"verifyCertificate": True}

        form = await self.reeve.call("config_flow.start")
        wrong = await self.submit(answers | {"password": "wrong"})
        box.blocked_seconds = 0
        done = await self.submit(answers)

        fields = [(field["name"], field["type"], field["required"]) for field in form["fields"]]
        self.assertEqual(
            fields,
            [
                ("host", "Text", True),
                ("username", "Text", True),
                ("password", "Password", False),
                ("verifyCertificate", "Boolean", False),
            ],
        )
        self.assertEqual(wrong["kind"], "Retry")
        self.assertIn("does not accept the user reeve or the password", wrong["message"])
        self.assertEqual(done, {"kind": "Finish", "finalConfig": answers})
        self.assertEqual(box.sessions, [])

    async def test_a_password_is_needed_for_a_new_box_only(self) -> None:
        box = await self.listen()
        answers = {"host": box.address, "username": "reeve", "password": "", "verifyCertificate": False}

        new = await self.submit(answers)
        known = await self.submit(answers, configured=box.configuration | {"password": REDACTED})

        self.assertEqual(new, {"kind": "Retry", "message": "Enter the password of the user."})
        self.assertEqual(known, {"kind": "Finish", "finalConfig": answers | {"password": REDACTED}})
        configured = box.configuration | {"password": REDACTED, "certificate": "ab" * 32}
        self.assertEqual((await self.submit(answers, configured=configured))["finalConfig"]["certificate"], "ab" * 32)
        self.assertEqual(box.asked, 0)

    async def test_the_check_of_the_certificate_can_be_turned_off(self) -> None:
        box = await self.listen(is_secure=True)

        checked = await self.submit(box.configuration | {"verifyCertificate": True})
        unchecked = await self.submit(box.configuration | {"verifyCertificate": False})

        self.assertEqual(checked["kind"], "Retry")
        self.assertIn("turn the check off", checked["message"])
        self.assertEqual(unchecked["kind"], "Finish")
        self.assertEqual(unchecked["finalConfig"]["certificate"], box.certificate)
