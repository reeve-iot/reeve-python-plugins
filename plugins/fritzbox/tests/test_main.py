import asyncio
import errno
import json
import logging
import socket
import ssl
import time
import unittest
from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

import reeve
from reeve.testing import Harness, Instance

import certificates
import connection
import simulator
from authority import Authority, Made, self_signed
from main import CERTIFICATE_CHANGED, LOGIN_REFUSED, SIGN_IN, TRUST, FritzBox

ID = "3f2b8f0e-5d0c-4a55-9d53-5a8f2a6c1c11"
OTHER_ADDRESS = "127.0.0.2"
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


class WithoutIpv6(socket.socket):
    """The sockets of a computer that has no IPv6."""

    def __init__(self, family: int = -1, *rest: Any, **options: Any) -> None:
        if family == socket.AF_INET6:
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")
        super().__init__(family, *rest, **options)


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


class AddressTests(unittest.TestCase):
    def test_the_certificate_is_looked_for_at_the_host_and_port_of_the_address(self) -> None:
        for address, place in (
            ("fritz.box", ("fritz.box", 443)),
            ("fritz.box:8443", ("fritz.box", 8443)),
            ("[fd00::1]", ("fd00::1", 443)),
            ("[fd00::1]:8443", ("fd00::1", 8443)),
            ("https://fritz.box", ("fritz.box", 443)),
            ("https://fritz.box:8443/", ("fritz.box", 8443)),
        ):
            with self.subTest(address), patch.object(connection, "look") as look:
                connection.certificate_at(address)
                look.assert_called_once_with(*place)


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


class CertificateHelpers(MainTests):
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
        self.reeve.answer("host.info", INFO)
        return saved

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

    async def sign_in(self, instance: Instance | None, box: simulator.Box) -> Any:
        request = {"repairFlowId": SIGN_IN, "flowId": "p0Lw_1aa", "userId": ID, "pluginInstanceId": ID, "issueId": ID}
        request |= {"stepId": "login", "answers": {"username": box.user, "password": box.password}}
        return await (instance or self.reeve).call("repair_flow.submit", request | {"priorStepAnswers": {}})

    async def start_unchecked(self, box: simulator.Box, certificate: str | None = None, **changes: Any) -> Instance:
        return await self.start(box, verifyCertificate=False, certificate=certificate, **changes)

    async def refused(self, box: simulator.Box) -> Instance:
        """An instance whose password the box does not accept any more."""
        instance = await self.start_unchecked(box)
        box.password = "Neu-Ö8"
        box.secrets.append(box.password)
        box.sessions.clear()
        await self.reeve.advance(30)
        self.assertEqual(self.reeve.asked("issue.raise")[-1]["code"], LOGIN_REFUSED)
        box.blocked_seconds = 0
        return instance


class CertificateTests(CertificateHelpers):
    async def test_the_certificate_of_a_box_is_accepted_only_when_the_check_is_off(self) -> None:
        box = await self.listen(is_secure=True)

        await self.assert_does_not_start(box, "certificate")
        self.assertEqual(box.asked, 0)
        self.saved(box, certificate=box.certificate)
        await self.start(box, verifyCertificate=False, certificate=box.certificate)

        self.assertTrue(self.reeve.online[PLUG])

    async def test_a_device_with_another_certificate_gets_no_answer_to_a_login(self) -> None:
        box = await self.listen(is_secure=True)
        self.saved(box, certificate=box.certificate)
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
        self.keep(saved)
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

    async def test_a_box_that_refuses_the_login_is_remembered(self) -> None:
        box = await self.listen(is_secure=True)
        stored = self.keep(self.saved(box, password="wrong"))

        await self.assert_does_not_start(box, "does not accept", verifyCertificate=False, password="wrong")
        self.assertEqual(stored["certificate"], box.certificate)
        other = await self.replaced(box)
        answer = await self.sign_in(None, box)

        self.assertEqual((answer["kind"], other.asked), ("Retry", 0))

    async def test_a_new_login_goes_only_to_the_box_that_the_instance_knows(self) -> None:
        box = await self.listen(is_secure=True)
        stored = self.keep(self.saved(box))
        self.reeve.answer("settings.config.save", reeve.HostError("The settings are away.", "INTERNAL"))
        instance = await self.refused(box)
        self.keep(stored)
        other = await self.replaced(box)

        answer = await self.sign_in(instance, box)

        self.assertIn("another certificate", answer["message"])
        self.assertEqual((answer["kind"], other.asked), ("Retry", 0))

    async def test_a_refused_login_and_a_new_certificate_are_repaired_one_after_the_other(self) -> None:
        box = await self.listen(is_secure=True)
        stored = self.keep(self.saved(box))
        instance = await self.refused(box)
        await box.renew(self_signed("fritz.box"))
        box.asked = 0
        cleared = self.reeve.asked("issue.clear")

        told = await self.sign_in(instance, box)
        await self.reeve.advance(30)
        self.assertIn("another certificate", told["message"])
        self.assertEqual((box.asked, self.reeve.asked("issue.raise")[-1]["repairFlowId"]), (0, TRUST))
        self.assertEqual(self.reeve.asked("issue.clear"), cleared)
        await self.trust(instance, "certificate", certificate=box.certificate)
        box.blocked_seconds = 0
        done = await self.sign_in(instance, box)

        self.assertEqual((done["kind"], stored["certificate"]), ("Finish", box.certificate))
        self.assertTrue(self.reeve.online[PLUG])

    async def test_nobody_gets_a_login_while_the_known_certificate_cannot_be_read(self) -> None:
        box = await self.listen(is_secure=True)
        self.saved(box)
        self.reeve.answer("settings.config.get", reeve.HostError("The settings are away.", "INTERNAL"))

        await self.assert_does_not_start(box, "which certificate .* cannot be read", verifyCertificate=False)

        self.assertEqual(box.asked, 0)

    async def test_the_certificate_is_named_when_the_other_device_falls_silent(self) -> None:
        box = await self.listen(is_secure=True)
        self.keep(self.saved(box, certificate=box.certificate))
        instance = await self.start_unchecked(box, box.certificate)
        other = await self.replaced(box, instance)

        await other.close()
        await self.reeve.advance(30)

        self.assertRegex((await self.health(instance))["message"], "another certificate.*does not answer")
        await box.listen()
        await self.reeve.advance(60)
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_a_new_certificate_is_no_reason_to_forget_the_known_one(self) -> None:
        box = await self.listen(is_secure=True)
        for is_away in (True, False):
            with self.subTest(is_away=is_away):
                self.saved(box)
                self.reeve.answer("settings.config.save", reeve.HostError("The settings are away.", "INTERNAL"))
                instance = await self.start_unchecked(box)
                if is_away:
                    self.reeve.answer("settings.config.get", reeve.HostError("The settings are away.", "INTERNAL"))
                other = await self.replaced(box, instance)
                await self.reeve.advance(30)
                with self.assertRaisesRegex(reeve.PluginError, "another certificate"):
                    await instance.command(PLUG, TURN_OFF)
                self.assertIn("another certificate", (await self.health(instance))["message"])
                self.assertEqual(other.asked, 0)
                await instance.stop()
                await other.close()
                await box.listen()

    async def test_the_stored_certificate_is_read_before_the_first_connection(self) -> None:
        box = await self.listen(is_secure=True)
        self.keep(self.saved(box, certificate="ab" * 32))

        await self.assert_does_not_start(box, "another certificate", verifyCertificate=False)

        self.assertEqual(box.asked, 0)

    async def test_a_certificate_that_was_confirmed_elsewhere_is_used(self) -> None:
        box = await self.listen(is_secure=True)
        stored = self.keep(self.saved(box, certificate=box.certificate))
        await self.start_unchecked(box, box.certificate)
        await box.renew(self_signed("fritz.box"))
        await self.reeve.advance(30)
        self.assertFalse(self.reeve.online[PLUG])

        stored["certificate"] = box.certificate
        await self.reeve.advance(60)

        self.assertTrue(self.reeve.online[PLUG])

    async def test_a_fingerprint_is_read_as_people_write_it(self) -> None:
        box = await self.listen(is_secure=True)
        written = f" {':'.join(box.certificate[at : at + 2] for at in range(0, 64, 2)).upper()} "
        self.keep(self.saved(box, certificate=written))

        await self.start_unchecked(box, written)

        self.assertTrue(self.reeve.online[PLUG])

    async def test_an_unreadable_fingerprint_is_told_and_repaired(self) -> None:
        box = await self.listen(is_secure=True)
        stored = self.keep(self.saved(box, certificate="zz"))

        await self.assert_does_not_start(
            box, "fingerprint .* cannot be read", verifyCertificate=False, certificate="zz"
        )
        [issue] = self.reeve.asked("issue.raise")
        self.assertEqual((issue["code"], issue["repairFlowId"], box.asked), (CERTIFICATE_CHANGED, TRUST, 0))
        self.assertNotIn("another certificate", issue["message"])
        form = await self.trust(None, "ready")
        await self.trust(None, "certificate", certificate=form["step"]["fields"][0]["defaultValue"])

        self.assertEqual(stored["certificate"], box.certificate)

    async def test_a_fingerprint_that_is_not_used_is_not_read(self) -> None:
        box = await self.listen()

        await self.start_unchecked(box, "zz")

        self.assertTrue(self.reeve.online[PLUG])

    async def test_a_proxy_is_not_between_the_plugin_and_the_box(self) -> None:
        box, proxy = await self.listen(is_secure=True), await self.listen()
        self.keep(self.saved(box, certificate=box.certificate))
        ways = {"HTTPS_PROXY": proxy.address, "https_proxy": proxy.address, "NO_PROXY": "", "no_proxy": ""}

        with patch.dict("os.environ", ways):
            await self.start_unchecked(box, box.certificate)

        self.assertTrue(self.reeve.online[PLUG])
        self.assertEqual(proxy.connections, 0)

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


class RenewalTests(CertificateHelpers):
    """The box has a certificate of an authority, and its address is not the name in it."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.authority = Authority()
        self.enterContext(self.authority.trusted())

    async def prepare(self, made: Made, **changes: str) -> tuple[simulator.Box, dict[str, str]]:
        box = await self.listen(is_secure=True)
        await box.renew(made)
        return box, self.keep(self.saved(box, **changes))

    async def test_a_renewed_certificate_is_remembered(self) -> None:
        for name, address in (("box.example", "127.0.0.1"), ("localhost", "localhost"), ("*.box.example", "127.0.0.1")):
            for is_running in (True, False):
                with self.subTest(name=name, is_running=is_running):
                    box, stored = await self.prepare(self.authority.signed("other.example", name))
                    stored["host"] = stored["host"].replace("127.0.0.1", address)
                    instance = await self.start_unchecked(box, host=stored["host"])
                    self.assertEqual(
                        (stored["certificate"], stored["certificateNames"]),
                        (box.certificate, f"other.example,{name}"),
                    )

                    if not is_running:
                        await instance.stop()
                    await box.renew(self.authority.signed(name))
                    if is_running:
                        await self.reeve.advance(30)
                    else:
                        instance = self.reeve.create(**stored)
                        await instance.start()

                    self.assertTrue(self.reeve.online[PLUG])
                    self.assertEqual((stored["certificate"], stored["certificateNames"]), (box.certificate, name))
                    self.assertEqual(self.reeve.asked("issue.raise"), [])
                    saves = len(self.reeve.asked("settings.config.save"))
                    await self.reeve.advance(3 * 30)
                    self.assertEqual(len(self.reeve.asked("settings.config.save")), saves)
                    await instance.stop()

    def silent(self, port: int) -> None:
        """An address that answers nothing: its queue is full, so that no connection is made or refused."""
        server = socket.socket()
        self.addCleanup(server.close)
        server.bind((OTHER_ADDRESS, port))
        server.listen(0)
        for _ in range(2):
            waiting = socket.socket()
            self.addCleanup(waiting.close)
            waiting.setblocking(False)
            waiting.connect_ex((OTHER_ADDRESS, port))

    async def test_a_name_with_two_addresses_of_which_one_does_not_answer(self) -> None:
        for order in (("127.0.0.1", OTHER_ADDRESS), (OTHER_ADDRESS, "127.0.0.1")):
            for is_silent in (False, True):
                with self.subTest(order=order, is_silent=is_silent):
                    await self.assert_renewed_and_told(order, is_silent=is_silent)

    async def test_only_a_name_with_several_addresses_hurries_the_box(self) -> None:
        def addresses(host: str, port: int | None, *_: Any, **__: Any) -> list[Any]:
            kind = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "")
            return [(*kind, (address, port or 0)) for address in known]

        box, stored = await self.prepare(self_signed("fritz.box"))
        host = stored["host"] = stored["host"].replace("127.0.0.1", "box.example")
        with patch("socket.getaddrinfo", addresses), patch.object(connection, "CONNECT_SECONDS", 0.0001):
            known = ["127.0.0.1"]
            instance = await self.start_unchecked(box, host=host)
            self.assertTrue(self.reeve.online[PLUG])
            await instance.stop()
            known = ["127.0.0.1", OTHER_ADDRESS]
            await self.assert_does_not_start(box, "does not answer", host=host, verifyCertificate=False)

    async def test_an_address_of_a_kind_that_this_computer_does_not_have_is_left_out(self) -> None:
        def addresses(host: str, port: int, *_: Any, **__: Any) -> list[Any]:
            rest = (socket.SOCK_STREAM, socket.IPPROTO_TCP, "")
            return [(socket.AF_INET6, *rest, ("::1", port, 0, 0)), (socket.AF_INET, *rest, ("127.0.0.1", port))]

        for made in (self.authority.signed("box.example"), self_signed("box.example")):
            box, stored = await self.prepare(made)
            stored["host"] = stored["host"].replace("127.0.0.1", "box.example")
            with (
                self.subTest(names=stored.get("certificateNames")),
                patch("socket.getaddrinfo", addresses),
                patch("socket.socket", WithoutIpv6),
            ):
                instance = await self.start_unchecked(box, host=stored["host"])
                self.assertTrue(self.reeve.online[PLUG])
                self.assertEqual(stored["certificate"], box.certificate)
                await instance.stop()

    async def assert_renewed_and_told(self, order: tuple[str, str], *, is_silent: bool) -> None:
        def addresses(host: str, port: int, *_: Any, **__: Any) -> list[Any]:
            self.assertEqual(host, "box.example")
            kind = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "")
            return [(*kind, (address, port)) for address in order]

        box, stored = await self.prepare(self.authority.signed("box.example"))
        stored["host"] = stored["host"].replace("127.0.0.1", "box.example")
        if is_silent:
            self.silent(int(stored["host"].rpartition(":")[2]))
        with (
            patch("socket.getaddrinfo", addresses),
            patch.object(certificates, "FIRST_SECONDS", 0.1),
            patch.object(certificates, "SECONDS", 3600),
            patch.object(connection, "CONNECT_SECONDS", 0.2),
        ):
            instance = await self.start_unchecked(box, host=stored["host"])
            await box.renew(self.authority.signed("box.example"))
            await self.reeve.advance(30)
            self.assertTrue(self.reeve.online[PLUG])
            self.assertEqual(stored["certificate"], box.certificate)

            await box.renew(self_signed("box.example"))
            await self.reeve.advance(30)
            self.assertIn("another certificate", (await self.health(instance))["message"])
            await instance.stop()

    async def test_no_other_certificate_is_a_renewal(self) -> None:
        stranger = Authority()
        others = {
            "another name": self.authority.signed("other.example"),
            "another authority": stranger.signed("box.example"),
            "its own": self_signed("box.example"),
            "expired": self.authority.signed("box.example", is_expired=True),
        }
        for reason, made in others.items():
            with self.subTest(reason=reason):
                box, stored = await self.prepare(self.authority.signed("box.example"))
                instance = await self.start_unchecked(box)
                known, box.asked = dict(stored), 0

                await box.renew(made)
                await self.reeve.advance(2 * 30)

                self.assertIn("another certificate", (await self.health(instance))["message"])
                self.assertEqual((box.asked, stored), (0, known))
                self.assertEqual(self.reeve.asked("issue.raise")[-1]["code"], CERTIFICATE_CHANGED)
                await instance.stop()

    async def test_a_name_that_the_device_vouched_for_itself_counts_for_nothing(self) -> None:
        box, stored = await self.prepare(self_signed("box.example"))
        instance = await self.start_unchecked(box)
        self.assertNotIn("certificateNames", stored)
        box.asked = 0

        await box.renew(self.authority.signed("box.example"))
        await self.reeve.advance(30)

        self.assertIn("another certificate", (await self.health(instance))["message"])
        self.assertEqual(box.asked, 0)

    async def test_a_certificate_that_is_shown_only_for_the_name_is_no_renewal(self) -> None:
        box, _ = await self.prepare(self.authority.signed("box.example"))
        instance = await self.start_unchecked(box)
        box.asked = 0

        real, _ = self.authority.signed("box.example")
        own, fingerprint = self.authority.signed("other.example")

        def show(connection: ssl.SSLObject, name: str | None, _: ssl.SSLContext) -> None:
            if name is not None:
                connection.context = real

        own.sni_callback = show
        await box.renew((own, fingerprint))
        await self.reeve.advance(30)

        self.assertIn("another certificate", (await self.health(instance))["message"])
        self.assertEqual(box.asked, 0)

    async def test_the_names_are_kept_when_the_certificate_expires(self) -> None:
        expired = self.authority.signed("box.example", is_expired=True)
        box, stored = await self.prepare(expired, certificate=expired[1], certificateNames="box.example")
        await self.start_unchecked(box, **{name: stored[name] for name in ("certificate", "certificateNames")})
        self.assertEqual(self.reeve.asked("settings.config.save"), [])

        await box.renew(self.authority.signed("box.example"))
        await self.reeve.advance(30)

        self.assertTrue(self.reeve.online[PLUG])
        self.assertEqual(stored["certificate"], box.certificate)

    async def test_a_confirmed_certificate_brings_its_own_names(self) -> None:
        box, stored = await self.prepare(self.authority.signed("box.example"))
        instance = await self.start_unchecked(box)
        await box.renew(self.authority.signed("other.example"))
        await self.reeve.advance(30)

        await self.trust(instance, "certificate", certificate=box.certificate)

        self.assertEqual((stored["certificate"], stored["certificateNames"]), (box.certificate, "other.example"))

    async def test_a_new_login_goes_to_a_box_with_a_renewed_certificate(self) -> None:
        box, stored = await self.prepare(self.authority.signed("box.example"))
        instance = await self.refused(box)
        await box.renew(self.authority.signed("box.example"))

        answer = await self.sign_in(instance, box)

        self.assertEqual((answer["kind"], stored["certificate"]), ("Finish", box.certificate))
        self.assertTrue(self.reeve.online[PLUG])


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
