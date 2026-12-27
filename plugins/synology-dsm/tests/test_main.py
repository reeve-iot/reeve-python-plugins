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
import main
import simulator
from main import CERTIFICATE_CHANGED, LOGIN_REFUSED, SIGN_IN, TRUST, SynologyDsm
from simulator import CODE, SERIAL, STORAGE

ID = "3f2b8f0e-5d0c-4a55-9d53-5a8f2a6c1c11"
POLL = 15 * 60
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
        self.boxes: list[simulator.Nas] = []
        self.said: list[Any] = []
        self.reeve = await self.enterAsyncContext(Harness(SynologyDsm, "reeve-plugin.json"))
        root, self.log = logging.getLogger(), Log()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.NOTSET)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, self.log)

    async def asyncTearDown(self) -> None:
        """Whatever a test does, the password, the code, the device token and the sessions are nowhere to be read."""
        said = [self.said, self.reeve.asked("issue.raise"), self.reeve.devices, self.reeve.states]
        text = "\n".join([*self.log.lines, json.dumps(said, ensure_ascii=False)])
        for nas in self.boxes:
            for secret in nas.secrets:
                self.assertNotIn(secret, text)

    async def listen(self, **options: Any) -> simulator.Nas:
        nas = simulator.Nas(**options)
        self.boxes.append(nas)
        await nas.listen()
        self.addAsyncCleanup(nas.close)
        return nas

    async def start(self, nas: simulator.Nas, **changes: Any) -> Instance:
        instance = self.reeve.create(**nas.configuration | changes)
        await instance.start()
        return instance

    async def assert_does_not_start(self, nas: simulator.Nas, reason: str, **changes: Any) -> None:
        with self.assertRaisesRegex(reeve.PluginError, reason) as failure:
            await self.start(nas, **changes)
        self.said.append(str(failure.exception))

    async def health(self, instance: Instance) -> Any:
        health = await instance.call("health.get")
        self.said.append(health)
        return health


class SessionTests(MainTests):
    async def test_one_session_is_used_until_the_stop_ends_it(self) -> None:
        nas = await self.listen()
        instance = await self.start(nas)
        [session] = nas.sessions

        await self.reeve.advance(2 * POLL)
        self.assertEqual((nas.sessions, len(nas.logins)), ([session], 1))
        self.assertEqual(await self.health(instance), {"status": "Healthy"})
        self.assertEqual(self.reeve.asked("issue.clear"), [{"code": CERTIFICATE_CHANGED}, {"code": LOGIN_REFUSED}])

        await instance.stop()
        self.assertEqual(nas.sessions, [])

    async def test_a_session_that_ended_is_replaced(self) -> None:
        nas = await self.listen()
        await self.start(nas)

        for logins, error in enumerate((119, 106, 107), 2):
            with self.subTest(error=error):
                nas.ended_with = error
                nas.sessions.clear()
                await self.reeve.advance(POLL)

                self.assertEqual((len(nas.sessions), len(nas.logins)), (1, logins))
                self.assertTrue(self.reeve.online[SERIAL])

    async def test_requests_wait_for_each_other(self) -> None:
        nas = await self.listen()
        instance = await self.start(nas)
        nas.sessions.clear()
        request: dict[str, Any] = {"actionId": "restart", "flowId": "f1", "userId": ID, "stepId": "confirm"}
        request |= {"answers": {}, "priorStepAnswers": {}}

        await asyncio.gather(
            self.reeve.advance(POLL),
            instance.call("action_flow.submit", request),
        )

        self.assertEqual((nas.most_at_once, len(nas.logins)), (1, 2))

    async def test_a_nas_that_is_away_comes_back(self) -> None:
        nas = await self.listen()
        instance = await self.start(nas)

        await nas.close()
        await self.reeve.advance(POLL)
        self.assertEqual(set(self.reeve.online.values()), {False})
        text = f"The NAS at {nas.address} does not answer."
        self.assertEqual(await self.health(instance), {"status": "Degraded", "message": text})

        nas.sessions.clear()
        await nas.listen()
        await self.reeve.advance(POLL)
        self.assertEqual(set(self.reeve.online.values()), {True})
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_a_silent_nas_is_given_up(self) -> None:
        nas = await self.listen()
        instance = await self.start(nas)

        nas.goes_on.clear()
        with patch.object(main, "PATIENT_SECONDS", 0.2):
            await self.reeve.advance(POLL)

        self.assertFalse(self.reeve.online[SERIAL])
        self.assertIn("does not answer in time", (await self.health(instance))["message"])
        nas.goes_on.set()
        await self.reeve.advance(POLL)
        self.assertTrue(self.reeve.online[SERIAL])

    async def test_a_stop_does_not_wait_for_a_silent_nas(self) -> None:
        nas = await self.listen()
        instance = await self.start(nas)
        nas.goes_on.clear()

        before = time.monotonic()
        with patch.object(connection, "SIGN_OUT_SECONDS", 0.2):
            await instance.stop()

        self.assertLess(time.monotonic() - before, 1)

    async def test_a_user_who_is_no_administrator_is_told(self) -> None:
        nas = await self.listen()
        nas.is_administrator = False

        await self.assert_does_not_start(nas, "only members of the group administrators")

        self.assertEqual((nas.sessions, self.reeve.asked("issue.raise")), ([], []))

    async def test_an_unknown_error_names_its_number_only(self) -> None:
        nas = await self.listen()
        nas.errors[STORAGE] = 117

        await self.assert_does_not_start(nas, "answers with the error 117")

    async def test_another_device_is_not_taken_for_a_nas(self) -> None:
        for page in (b"<html><body>Printer</body>", b""):
            with self.subTest(page=page):
                await self.assert_does_not_start(await self.listen(page=page), "does not answer like a Synology NAS")
        busy = await self.listen(page=b"Bad gateway")
        busy.status = 502
        await self.assert_does_not_start(busy, "answers with the HTTP error 502")

    async def test_an_address_that_is_none(self) -> None:
        nas = await self.listen()

        for address in ("ftp://192.0.2.20", "http://", "nas:port", "http://[1"):
            with self.subTest(address=address):
                await self.assert_does_not_start(nas, "The address has to be", host=address)

    async def test_the_port_follows_from_the_address(self) -> None:
        cases = {
            "nas.example": "https://nas.example:5001",
            " 192.0.2.20/ ": "https://192.0.2.20:5001",
            "192.0.2.20:8443": "https://192.0.2.20:8443",
            "http://192.0.2.20": "http://192.0.2.20:5000",
            "https://[2001:db8::1]:443": "https://[2001:db8::1]:443",
            "https://me:secret@nas.example": "https://nas.example:5001",
        }
        login = {"username": "reeve", "password": "x", "verifyCertificate": True}
        with patch.object(connection.Nas, "close"):
            for entered, address in cases.items():
                with self.subTest(entered=entered):
                    async with connection.opened(login | {"host": entered}) as nas:
                        self.assertEqual(nas.address, address)


class RefusedLoginTests(MainTests):
    async def test_a_wrong_password_is_tried_once(self) -> None:
        nas = await self.listen()
        instance = await self.start(nas)

        nas.password = "another one"
        nas.sessions.clear()
        await self.reeve.advance(4 * POLL)

        self.assertEqual((nas.wrong_logins, len(nas.logins)), (1, 2))
        self.assertEqual(set(self.reeve.online.values()), {False})
        [issue] = self.reeve.asked("issue.raise")
        self.assertEqual((issue["code"], issue["repairFlowId"]), (LOGIN_REFUSED, SIGN_IN))
        health = await self.health(instance)
        self.assertEqual(health["status"], "Degraded")
        self.assertIn("does not accept the user reeve or the password", health["message"])

    async def test_an_instance_starts_with_a_refused_login_so_that_reeve_does_not_try_again(self) -> None:
        for error in (400, 401, 402, 403, 406, 408, 409, 410):
            with self.subTest(error=error):
                nas = await self.listen()
                nas.login_error = error

                instance = await self.start(nas)
                await self.reeve.advance(2 * POLL)

                self.assertEqual(len(nas.logins), 1)
                self.assertEqual((await self.health(instance))["status"], "Degraded")
                self.assertEqual(self.reeve.devices, {})
                self.assertIn("reeve", self.reeve.asked("issue.raise")[-1]["message"])

    async def test_a_block_ends_by_itself(self) -> None:
        nas = await self.listen()
        instance = await self.start(nas)

        for error, text in ((407, "Control Panel"), (411, "locked the user reeve"), (100, "error 100")):
            with self.subTest(error=error):
                nas.login_error = error
                nas.sessions.clear()
                await self.reeve.advance(POLL)
                self.assertIn(text, (await self.health(instance))["message"])
                nas.login_error = None
                await self.reeve.advance(POLL)
                self.assertTrue(self.reeve.online[SERIAL])

        self.assertEqual(self.reeve.asked("issue.raise"), [])

    async def repair(self, instance: Instance | None, step: str, answers: Mapping[str, str], **before: Any) -> Any:
        request: dict[str, Any] = {"repairFlowId": SIGN_IN, "flowId": "p0Lw_1aa", "userId": ID}
        request |= {"pluginInstanceId": ID, "issueId": ID, "stepId": step, "answers": answers}
        asked = self.reeve if instance is None else instance
        answer = await asked.call("repair_flow.submit", request | {"priorStepAnswers": before})
        self.said.append(answer)
        return answer

    async def test_the_repair_takes_a_new_password(self) -> None:
        nas = await self.listen()
        saved = {"host": nas.address, "username": "reeve", "password": nas.password, "verifyCertificate": "True"}
        self.reeve.answer("settings.config.get", {"config": saved})
        instance = await self.start(nas)
        nas.password = "Neu-Ö8"
        nas.secrets.append(nas.password)
        nas.sessions.clear()
        await self.reeve.advance(POLL)

        form = await instance.call("repair_flow.start", {"repairFlowId": SIGN_IN})
        wrong = await self.repair(instance, "login", {"username": "reeve", "password": "wrong"})
        done = await self.repair(instance, "login", {"username": "reeve", "password": nas.password})

        self.assertEqual([field["name"] for field in form["fields"]], ["username", "password"])
        self.assertEqual(form["fields"][0]["defaultValue"], "reeve")
        self.assertEqual(wrong["kind"], "Retry")
        self.assertIn("does not accept the user reeve or the password", wrong["message"])
        self.assertEqual(done["kind"], "Finish")
        [request] = self.reeve.asked("settings.config.save")
        self.assertEqual(request["config"], saved | {"password": nas.password})
        self.assertEqual(request["sensitiveFieldNames"], ["password", "deviceToken"])
        self.assertTrue(self.reeve.online[SERIAL])
        self.assertEqual(self.reeve.asked("issue.clear")[-1], {"code": LOGIN_REFUSED})
        self.assertEqual(await self.health(instance), {"status": "Healthy"})
        self.assertEqual(len(nas.sessions), 1)

    async def test_the_repair_gets_a_new_token_when_the_nas_forgot_the_old_one(self) -> None:
        nas = await self.listen(wants_code=True)
        saved = {"host": nas.address, "username": "reeve", "password": nas.password, "deviceToken": "forgotten"}
        self.reeve.answer("settings.config.get", {"config": saved})
        instance = await self.start(nas, deviceToken="forgotten")
        self.assertIn("wants a one-time code", (await self.health(instance))["message"])

        login = {"username": "reeve", "password": nas.password}
        asked = await self.repair(instance, "login", login)
        wrong = await self.repair(instance, "code", {"code": "000000"}, login=login)
        done = await self.repair(instance, "code", {"code": CODE}, login=login)

        self.assertEqual((asked["kind"], asked["step"]["id"], asked["step"]["allowBack"]), ("Next", "code", False))
        self.assertEqual(wrong, {"kind": "Retry", "message": "The NAS does not accept the code. Enter a new one."})
        self.assertEqual(done["kind"], "Finish")
        [request] = self.reeve.asked("settings.config.save")
        [token] = nas.tokens
        self.assertEqual(request["config"], saved | {"deviceToken": token})
        self.assertTrue(self.reeve.online[SERIAL])

    async def test_the_repair_works_for_an_instance_that_does_not_run(self) -> None:
        nas = await self.listen()
        saved = {"host": nas.address, "username": "reeve", "password": "old", "deviceToken": "old"}
        self.reeve.answer("settings.config.get", {"config": saved})

        done = await self.repair(None, "login", {"username": nas.user, "password": nas.password})

        self.assertEqual((done["kind"], nas.sessions), ("Finish", []))
        [request] = self.reeve.asked("settings.config.save")
        self.assertEqual(request["config"], {"host": nas.address, "username": "reeve", "password": nas.password})


class CertificateTests(MainTests):
    async def test_the_certificate_of_a_nas_is_accepted_only_when_the_check_is_off(self) -> None:
        nas = await self.listen(is_secure=True)

        await self.assert_does_not_start(nas, "turn the check off", verifyCertificate=True)
        self.assertEqual(nas.asked, [])
        await self.start(nas, verifyCertificate=False, certificate=nas.certificate)

        self.assertTrue(self.reeve.online[SERIAL])

    async def replaced(self, nas: simulator.Nas, instance: Instance | None = None) -> simulator.Nas:
        """Another device with a certificate of its own takes the address of the NAS."""
        await nas.close()
        other = simulator.Nas(is_secure=True)
        other.take_over(nas)
        self.boxes.append(other)
        await other.listen()
        self.addAsyncCleanup(other.close)
        if instance is not None:
            await self.reeve.advance(POLL)
        return other

    async def trust(self, instance: Instance | None, step: str, **answers: str) -> Any:
        request = {"repairFlowId": TRUST, "flowId": "p0Lw_1aa", "userId": ID, "pluginInstanceId": ID, "issueId": ID}
        request |= {"stepId": step, "answers": answers, "priorStepAnswers": {}}
        return await (instance or self.reeve).call("repair_flow.submit", request)

    def saved(self, nas: simulator.Nas, **changes: str) -> dict[str, str]:
        login = {"username": nas.user, "password": nas.password}
        saved = {"host": nas.address, **login, "verifyCertificate": "False", **changes}
        self.reeve.answer("settings.config.get", {"config": saved})
        return saved

    async def test_a_device_with_another_certificate_gets_no_password(self) -> None:
        nas = await self.listen(is_secure=True)
        instance = await self.start(nas, certificate=nas.certificate)

        other = await self.replaced(nas, instance)
        online, health = set(self.reeve.online.values()), await self.health(instance)
        [issue] = self.reeve.asked("issue.raise")
        await other.close()
        await nas.listen()
        await self.reeve.advance(POLL)

        self.assertEqual((other.asked, other.logins, online), ([], [], {False}))
        self.assertIn("another certificate", health["message"])
        self.assertEqual((issue["code"], issue["repairFlowId"]), (CERTIFICATE_CHANGED, TRUST))
        self.assertTrue(self.reeve.online[SERIAL])
        self.assertIn({"code": CERTIFICATE_CHANGED}, self.reeve.asked("issue.clear"))

    async def test_a_new_certificate_is_trusted_once_it_is_confirmed(self) -> None:
        nas = await self.listen(is_secure=True)
        saved = self.saved(nas, certificate=nas.certificate)
        instance = await self.start(nas, certificate=nas.certificate)
        other = await self.replaced(nas, instance)

        ready = await instance.call("repair_flow.start", {"repairFlowId": TRUST})
        form = await self.trust(instance, ready["id"])
        [field] = form["step"]["fields"]
        self.assertEqual((field["defaultValue"], other.asked), (other.certificate, []))
        done = await self.trust(instance, form["step"]["id"], certificate=field["defaultValue"])

        self.assertEqual(done["kind"], "Finish")
        [request] = self.reeve.asked("settings.config.save")
        self.assertEqual(request["config"], saved | {"certificate": other.certificate})
        self.assertEqual(request["sensitiveFieldNames"], ["password", "deviceToken"])
        self.assertTrue(self.reeve.online[SERIAL])

    async def test_a_new_certificate_is_confirmed_without_the_instance(self) -> None:
        nas = await self.listen(is_secure=True)
        self.saved(nas, certificate="ab" * 32)
        await self.assert_does_not_start(nas, "another certificate", certificate="ab" * 32)
        self.assertEqual(nas.asked, [])

        form = await self.trust(None, "ready")
        wrong = await self.trust(None, form["step"]["id"], certificate="no")
        done = await self.trust(None, form["step"]["id"], certificate=form["step"]["fields"][0]["defaultValue"])

        self.assertEqual((wrong["kind"], done["kind"]), ("Retry", "Finish"))
        self.assertEqual(self.reeve.asked("settings.config.save")[-1]["config"]["certificate"], nas.certificate)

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
        nas = await self.listen(is_secure=True)
        saved = self.saved(nas)
        stored = self.keep(saved)
        self.reeve.answer("settings.config.save", reeve.HostError("The settings are away.", "INTERNAL"))
        instance = await self.start(nas)
        await self.reeve.advance(4 * POLL)
        self.assertTrue(self.reeve.online[SERIAL])
        self.assertEqual(len([line for line in self.log.lines if "could not be saved" in line]), 1)
        stored = self.keep(stored)
        await self.reeve.advance(4 * POLL)

        self.assertEqual(stored, saved | {"certificate": nas.certificate})
        saves = len(self.reeve.asked("settings.config.save"))
        await instance.stop()
        instance = self.reeve.create(**stored)
        await instance.start()
        await self.reeve.advance(4 * POLL)
        self.assertEqual(len(self.reeve.asked("settings.config.save")), saves)
        other = await self.replaced(nas, instance)
        self.assertEqual(other.asked, [])

    async def test_the_certificate_that_another_replica_remembered_counts(self) -> None:
        for is_late in (False, True):
            with self.subTest(is_late=is_late):
                nas = await self.listen(is_secure=True)
                stored = self.keep(self.saved(nas))
                if is_late:
                    instance = await self.start(nas)
                    stored["certificate"] = "ab" * 32
                    await self.reeve.advance(POLL)
                    self.assertIn("another certificate", (await self.health(instance))["message"])
                else:
                    stored["certificate"] = "ab" * 32
                    await self.assert_does_not_start(nas, "another certificate")
                logins = len(nas.logins)
                await self.reeve.advance(2 * POLL)
                self.assertEqual((stored["certificate"], len(nas.logins)), ("ab" * 32, logins))

    async def test_a_device_that_refuses_the_login_is_not_remembered(self) -> None:
        nas = await self.listen(is_secure=True)
        nas.login_error = 400
        await self.start(nas)
        self.assertEqual(self.reeve.asked("settings.config.save"), [])

    async def test_a_new_login_goes_only_to_the_nas_that_is_known(self) -> None:
        nas = await self.listen(is_secure=True)
        self.saved(nas, certificate=nas.certificate)
        configured = nas.configuration | {"certificate": nas.certificate, "password": REDACTED}
        other = await self.replaced(nas)

        request = {"flowId": "Kq3x-Zw81", "userId": ID, "stepId": "nas", "answers": nas.configuration}
        prior = {"priorStepAnswers": {"__options_flow_prior__": configured}}
        edited = await self.reeve.call("config_flow.submit", request | prior)
        request = {"repairFlowId": SIGN_IN, "flowId": "p0Lw_1aa", "userId": ID, "pluginInstanceId": ID, "issueId": ID}
        request |= {"stepId": "login", "answers": {"username": nas.user, "password": nas.password}}
        repaired = await self.reeve.call("repair_flow.submit", request | {"priorStepAnswers": {}})

        self.assertEqual((edited["kind"], repaired["kind"], other.asked), ("Retry", "Retry", []))

    async def test_a_nas_without_https_is_told(self) -> None:
        nas = await self.listen()

        await self.assert_does_not_start(
            nas, "offers no encrypted connection", host=nas.address.replace("http:", "https:")
        )


class ConfigFlowTests(MainTests):
    async def submit(self, step: str, answers: Mapping[str, Any], **before: Any) -> Any:
        request = {"flowId": "Kq3x-Zw81", "userId": ID, "stepId": step, "answers": answers}
        answer = await self.reeve.call("config_flow.submit", request | {"priorStepAnswers": before})
        self.said.append({name: value for name, value in answer.items() if name != "finalConfig"})
        return answer

    async def test_a_login_without_a_code_is_saved(self) -> None:
        nas = await self.listen()

        form = await self.reeve.call("config_flow.start")
        wrong = await self.submit("nas", nas.configuration | {"password": "wrong"})
        done = await self.submit("nas", nas.configuration)

        fields = [(field["name"], field["type"], field["required"], field["defaultValue"]) for field in form["fields"]]
        self.assertEqual(
            fields,
            [
                ("host", "Text", True, None),
                ("username", "Text", True, None),
                ("password", "Password", False, None),
                ("verifyCertificate", "Boolean", False, "true"),
            ],
        )
        self.assertEqual((wrong["kind"], nas.wrong_logins), ("Retry", 1))
        self.assertIn("does not accept the user reeve or the password", wrong["message"])
        self.assertEqual(done, {"kind": "Finish", "finalConfig": nas.configuration})
        self.assertEqual(nas.sessions, [])

    async def test_the_code_is_asked_once_and_never_again(self) -> None:
        nas = await self.listen(wants_code=True)

        asked = await self.submit("nas", nas.configuration)
        wrong = await self.submit("code", {"code": "000000"}, nas=nas.configuration)
        done = await self.submit("code", {"code": "123 456"}, nas=nas.configuration)

        self.assertEqual((asked["kind"], asked["step"]["id"], asked["step"]["allowBack"]), ("Next", "code", True))
        self.assertEqual([(field["name"], field["sensitive"]) for field in asked["step"]["fields"]], [("code", True)])
        self.assertEqual(wrong["kind"], "Retry")
        [token] = nas.tokens
        self.assertEqual(done, {"kind": "Finish", "finalConfig": nas.configuration | {"deviceToken": token}})

        for computer in ("pool-1", "pool-2"):
            with patch("socket.gethostname", return_value=computer):
                instance = await self.start(nas, deviceToken=token)
                nas.sessions.clear()
                await self.reeve.advance(POLL)
                self.assertTrue(self.reeve.online[SERIAL])
                await instance.stop()
        self.assertEqual(self.reeve.asked("issue.raise"), [])

    async def test_a_nas_that_gives_no_token_is_not_set_up(self) -> None:
        nas = await self.listen(wants_code=True)
        nas.gives_tokens = False

        done = await self.submit("code", {"code": CODE}, nas=nas.configuration)

        self.assertEqual(done["kind"], "Retry")
        self.assertIn("gave Reeve no token", done["message"])

    async def test_a_password_is_needed_for_a_new_nas_only(self) -> None:
        nas = await self.listen()
        answers = nas.configuration | {"password": ""}
        secrets = {"password": REDACTED, "deviceToken": REDACTED}

        new = await self.submit("nas", answers)
        known = await self.submit("nas", answers, __options_flow_prior__=nas.configuration | secrets)

        self.assertEqual(new, {"kind": "Retry", "message": "Enter the password of the user."})
        self.assertEqual(known, {"kind": "Finish", "finalConfig": answers | secrets})
        configured = nas.configuration | secrets | {"certificate": "ab" * 32}
        kept = await self.submit("nas", answers, __options_flow_prior__=configured)
        self.assertEqual(kept["finalConfig"]["certificate"], "ab" * 32)
        self.assertEqual(nas.asked, [])

    async def test_the_check_of_the_certificate_can_be_turned_off(self) -> None:
        nas = await self.listen(is_secure=True)

        checked = await self.submit("nas", nas.configuration | {"verifyCertificate": True})
        unchecked = await self.submit("nas", nas.configuration)

        self.assertEqual(checked["kind"], "Retry")
        self.assertIn("turn the check off", checked["message"])
        self.assertEqual(unchecked["kind"], "Finish")
        self.assertEqual(unchecked["finalConfig"]["certificate"], nas.certificate)
