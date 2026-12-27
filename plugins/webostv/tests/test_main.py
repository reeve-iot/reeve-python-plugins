import asyncio
import json
import logging
import socket
import unittest
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from unittest.mock import patch

from reeve import HostError
from reeve.testing import Harness, Instance

import main
import simulator
from certificate import self_signed
from main import KEY_REFUSED, PAIR_AGAIN, WebOsTv
from simulator import CERTIFICATE, DEVICE_ID, ID, INFO, Tv

REDACTED = "***REDACTED***"
HOST = {"host": "127.0.0.1"}
FLOW = "Kq3x-Zw81"


async def answered(submit: Callable[[], Awaitable[Any]]) -> Any:
    async with asyncio.timeout(10):
        while True:
            answer = await submit()
            if answer["kind"] != "Poll":
                return answer
            await asyncio.sleep(0)


class Log(logging.Handler):
    """Everything that the plugin and its libraries write at any level."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(name)s %(levelname)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


class MainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(WebOsTv, "reeve-plugin.json"))
        root, self.log = logging.getLogger(), Log()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.NOTSET)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, self.log)
        self.tv = Tv()
        self.addAsyncCleanup(self.tv.switch_off)

    async def start(self, key: str, certificate: str | None = CERTIFICATE.fingerprint) -> Instance:
        configuration = {**HOST, "clientKey": key, "deviceId": DEVICE_ID, "certificate": certificate}
        instance = self.reeve.create(**configuration, name="LG webOS TV OLED")
        await instance.start()
        return instance

    async def submit(self, step: str, answers: Mapping[str, Any], before: Mapping[str, Any], flow: str = FLOW) -> Any:
        return await self.reeve.call(
            "config_flow.submit",
            {"flowId": flow, "userId": ID, "stepId": step, "answers": answers, "priorStepAnswers": before},
        )

    async def paired(self, before: Mapping[str, Any]) -> Any:
        """Asks for the step again, as the panel does, until it leads on."""
        return await answered(lambda: self.submit("screen", {}, before))

    async def repaired(self, instance: Instance | None, step: str) -> Any:
        return await answered(lambda: self.repair(instance, step))

    async def repair(self, instance: Instance | None, step: str) -> Any:
        request: dict[str, Any] = {
            "repairFlowId": PAIR_AGAIN,
            "flowId": "p0Lw_1aa",
            "userId": ID,
            "pluginInstanceId": ID,
            "issueId": ID,
            "stepId": step,
            "answers": {},
            "priorStepAnswers": {},
        }
        return await (self.reeve if instance is None else instance).call("repair_flow.submit", request)

    def configured(self, key: str, certificate: str | None = None) -> dict[str, str]:
        configuration = {**HOST, "clientKey": key, "deviceId": DEVICE_ID, "wakeAddress": "192.0.2.255"}
        if certificate is not None:
            configuration["certificate"] = certificate
        self.reeve.answer("settings.config.get", {"config": configuration})
        return configuration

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

    def assert_is_secret(self, *keys: str) -> None:
        reported = json.dumps([self.reeve.asked("issue.raise"), self.reeve.devices, self.reeve.states])
        for key in keys:
            self.assertNotIn(key, "\n".join(self.log.lines))
            self.assertNotIn(key, reported)


class ConfigFlowTests(MainTests):
    async def test_accepting_on_the_screen_gives_what_the_plugin_starts_with(self) -> None:
        await self.tv.switch_on()

        form = await self.reeve.call("config_flow.start")
        screen = await self.submit(form["id"], HOST | {"wakeAddress": ""}, {})
        self.tv.answer = asyncio.get_running_loop().create_future()
        before = {form["id"]: HOST | {"wakeAddress": ""}}
        waiting = await self.submit("screen", {}, before)
        await self.tv.asks.wait()
        still_waiting = await self.submit("screen", {}, before)
        self.tv.answer.set_result(True)
        done = await self.paired(before)

        self.assertEqual([field["name"] for field in form["fields"]], ["host", "wakeAddress", "allowUnencrypted"])
        self.assertEqual((screen["kind"], screen["step"]["mode"]), ("Next", "Polling"))
        self.assertTrue(screen["step"]["allowBack"])
        self.assertEqual((waiting["kind"], still_waiting["kind"]), ("Poll", "Poll"))
        [key] = self.tv.keys
        self.assertEqual(
            done,
            {
                "kind": "Finish",
                "finalConfig": {
                    **HOST,
                    "clientKey": key,
                    "deviceId": DEVICE_ID,
                    "name": "LG webOS TV OLED55C16LA",
                    "mac": "aa:bb:cc:00:00:01,aa:bb:cc:00:00:02",
                    "certificate": CERTIFICATE.fingerprint,
                    "allowUnencrypted": False,
                },
            },
        )
        instance = self.reeve.create(**done["finalConfig"])
        await instance.start()
        self.assertEqual(self.reeve.devices[DEVICE_ID]["friendlyName"], "LG webOS TV OLED55C16LA")
        self.assertTrue(self.reeve.states[DEVICE_ID]["isOn"])
        self.assertEqual(self.tv.questions, 1)
        self.assert_is_secret(key)

    async def test_a_setup_that_is_cancelled_takes_the_question_back(self) -> None:
        await self.tv.switch_on()
        self.tv.answer = asyncio.get_running_loop().create_future()
        await self.submit("screen", {}, {"device": HOST})
        await self.tv.asks.wait()

        await self.reeve.call("config_flow.ended", {"flowId": "another", "reason": "Aborted"})
        waiting = await self.submit("screen", {}, {"device": HOST})
        await self.reeve.call("config_flow.ended", {"flowId": FLOW, "reason": "Aborted"})
        await self.tv.takes_back.wait()

        self.assertEqual(waiting["kind"], "Poll")
        self.assertEqual((self.tv.questions, self.tv.keys), (1, set()))

    async def test_going_back_takes_the_question_back_and_the_next_address_is_asked(self) -> None:
        await self.tv.switch_on()
        self.tv.answer = asyncio.get_running_loop().create_future()
        await self.submit("screen", {}, {"device": HOST})
        await self.tv.asks.wait()

        await self.submit("device", HOST, {})
        await self.tv.takes_back.wait()
        self.tv.accept()
        done = await self.paired({"device": HOST})

        self.assertEqual((done["kind"], self.tv.questions), ("Finish", 2))
        [key] = self.tv.keys
        self.assertEqual(done["finalConfig"]["clientKey"], key)

    async def test_declining_on_the_screen_leads_back_to_the_address(self) -> None:
        await self.tv.switch_on()
        self.tv.accept(False)

        answer = await self.paired({"device": HOST | {"wakeAddress": "192.0.2.255"}})

        self.assertEqual((answer["kind"], answer["step"]["id"]), ("Next", "device"))
        self.assertIn("was not told to accept Reeve", answer["step"]["description"])
        self.assertEqual(
            [field["defaultValue"] for field in answer["step"]["fields"]], ["127.0.0.1", "192.0.2.255", "false"]
        )

    async def test_a_tv_that_is_off_cannot_be_paired(self) -> None:
        answer = await self.paired({"device": HOST})

        self.assertEqual(answer["step"]["id"], "device")
        self.assertEqual(answer["step"]["description"], "The TV at 127.0.0.1 does not answer. It has to be on.")

    async def test_a_device_of_another_maker_is_not_paired(self) -> None:
        async def toaster(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\ntoast")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(toaster, "127.0.0.1", 0)
        self.addCleanup(server.close)
        simulator.PORTS[simulator.WS] = server.sockets[0].getsockname()[1]

        answer = await self.paired({"device": HOST | {"allowUnencrypted": True}})

        self.assertEqual(answer["step"]["id"], "device")
        self.assertIn("does not answer like an LG webOS TV", answer["step"]["description"])

    async def test_the_address_for_switching_on_is_checked(self) -> None:
        answer = await self.submit("device", HOST | {"wakeAddress": "tv.home"}, {})

        self.assertEqual(
            answer, {"kind": "Retry", "message": "The address for switching on has to be an IPv4 address."}
        )

    async def test_a_new_address_keeps_the_key(self) -> None:
        configured = {"host": "192.0.2.1", "wakeAddress": "192.0.2.255", "clientKey": REDACTED, "deviceId": DEVICE_ID}
        configured["certificate"] = CERTIFICATE.fingerprint

        done = await self.submit("device", HOST | {"wakeAddress": ""}, {"__options_flow_prior__": configured})

        self.assertEqual(done, {"kind": "Finish", "finalConfig": configured | HOST | {"allowUnencrypted": False}})


class KeyTests(MainTests):
    async def test_a_key_that_the_tv_forgot_is_replaced_by_the_repair(self) -> None:
        await self.tv.switch_on()
        old = self.tv.key()
        instance = await self.start(old)
        configuration = self.configured(old)
        self.tv.keys.clear()
        self.tv.accept(False)

        await self.tv.switch_off()
        await self.tv.switch_on()
        await self.reeve.advance(30)
        questions, away, health = self.tv.questions, self.reeve.online[DEVICE_ID], await instance.call("health.get")
        ready = await instance.call("repair_flow.start", {"repairFlowId": PAIR_AGAIN})
        screen = await self.repair(instance, ready["id"])
        declined = await self.repaired(instance, screen["step"]["id"])
        self.tv.accept()
        done = await self.repaired(instance, screen["step"]["id"])

        self.assertEqual((questions, away), (1, False))
        self.assertEqual(
            health,
            {"status": "Degraded", "message": "The TV at 127.0.0.1 does not accept the key of Reeve any more."},
        )
        [issue] = self.reeve.asked("issue.raise")
        self.assertEqual((issue["code"], issue["severity"], issue["repairFlowId"]), (KEY_REFUSED, "Error", PAIR_AGAIN))
        self.assertEqual((ready["mode"], screen["step"]["mode"]), ("InfoMessage", "Polling"))
        self.assertEqual(declined["step"]["id"], ready["id"])
        self.assertIn("was not told to accept Reeve", declined["step"]["description"])
        self.assertEqual(done["kind"], "Finish")
        [new] = self.tv.keys
        [saved] = self.reeve.asked("settings.config.save")
        self.assertEqual(
            saved,
            {
                "instanceId": ID,
                "config": configuration | {"clientKey": new, "certificate": CERTIFICATE.fingerprint},
                "sensitiveFieldNames": ["clientKey"],
            },
        )
        self.assertTrue(self.reeve.online[DEVICE_ID] and self.reeve.states[DEVICE_ID]["isOn"])
        self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})
        self.assertEqual(self.reeve.asked("issue.clear")[-1], {"code": KEY_REFUSED})
        self.assert_is_secret(old, new)

    async def test_a_key_that_is_wrong_from_the_start_is_repaired_without_the_instance(self) -> None:
        await self.tv.switch_on()
        self.tv.accept(False)
        instance = await self.start("WRONG-KEY")
        self.configured("WRONG-KEY")
        self.assertEqual((await instance.call("health.get"))["status"], "Degraded")
        self.assertFalse(self.reeve.online[DEVICE_ID])
        await instance.stop()
        self.tv.accept()

        done = await self.repaired(None, "screen")

        self.assertEqual(done["kind"], "Finish")
        [key] = self.tv.keys
        self.assertEqual(self.reeve.asked("settings.config.save")[0]["config"]["clientKey"], key)
        self.assert_is_secret("WRONG-KEY", key)

    async def test_the_question_of_a_running_tv_can_be_accepted_later(self) -> None:
        await self.tv.switch_on()
        self.tv.answer = asyncio.get_running_loop().create_future()
        self.configured("OLD-KEY")
        with patch.object(main, "LET_IN_SECONDS", 0.3):
            instance = await self.start("OLD-KEY")
            asked, away = await instance.call("health.get"), self.reeve.online[DEVICE_ID]
            self.tv.answer.set_result(True)
            await self.reeve.until(lambda: self.reeve.devices[DEVICE_ID]["source"]["allowedValues"])
        await self.reeve.advance(10)
        health = await instance.call("health.get")
        [issue] = self.reeve.asked("issue.raise")
        done = await self.repair(instance, "ready")
        [key] = self.tv.keys

        self.assertEqual(asked["status"], "Degraded")
        self.assertIn("Accept it when the TV asks", asked["message"])
        self.assertFalse(away)
        self.assertEqual(health, {"status": "Healthy"})
        self.assertTrue(self.reeve.states[DEVICE_ID]["isOn"])
        self.assertEqual(
            (issue["severity"], issue["message"]), ("Warning", "The TV at 127.0.0.1 gave Reeve a new key.")
        )
        self.assertEqual(done["kind"], "Finish")
        self.assertEqual(self.tv.questions, 1)
        self.assertEqual(self.reeve.asked("settings.config.save")[0]["config"]["clientKey"], key)
        self.assertEqual(self.reeve.asked("issue.clear"), [{"code": KEY_REFUSED}])
        self.assert_is_secret("OLD-KEY", key)


class AwayTests(MainTests):
    async def test_a_tv_that_is_off_at_the_start_is_there_and_off(self) -> None:
        instance = await self.start(self.tv.key())
        off, health = dict(self.reeve.states[DEVICE_ID]), await instance.call("health.get")

        await self.tv.switch_on()
        await self.reeve.advance(10)

        self.assertEqual((off["isOn"], off["state"]), (False, "off"))
        self.assertTrue(self.reeve.online[DEVICE_ID])
        self.assertEqual(
            health,
            {
                "status": "Healthy",
                "message": "The TV at 127.0.0.1 does not answer. That is normal while the TV is off.",
            },
        )
        self.assertEqual(self.reeve.states[DEVICE_ID]["source"], "Netflix")
        self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})
        self.assertEqual(self.reeve.asked("issue.raise"), [])
        self.assertEqual([line for line in self.log.lines if "WARNING" in line or "ERROR" in line], [])

    async def test_a_tv_that_loses_its_power_is_off_at_once_and_returns(self) -> None:
        await self.tv.switch_on()
        await self.start(self.tv.key())

        await self.tv.switch_off()
        await self.reeve.until(lambda: self.reeve.states[DEVICE_ID]["state"] == "off")
        await self.reeve.advance(60)
        await self.tv.switch_on()
        await self.reeve.advance(10)

        self.assertTrue(self.reeve.states[DEVICE_ID]["isOn"])
        self.assertEqual(self.reeve.asked("device.availability"), [])
        self.assertEqual(self.tv.questions, 0)

    async def test_a_tv_that_starts_takes_its_key_a_little_later(self) -> None:
        self.tv.is_booting = True
        await self.tv.switch_on()
        instance = await self.start(self.tv.key())
        health = await instance.call("health.get")
        self.tv.is_booting = False

        await self.reeve.advance(10)

        self.assertEqual(health["status"], "Healthy")
        self.assertTrue(self.reeve.states[DEVICE_ID]["isOn"])
        self.assertEqual((self.reeve.asked("issue.raise"), self.tv.questions), ([], 0))

    async def test_a_tv_that_takes_the_connection_and_says_nothing_is_off(self) -> None:
        async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.read()
            writer.close()

        server = await asyncio.start_server(silent, "127.0.0.1", 0)
        self.addCleanup(server.close)
        simulator.PORTS[simulator.WSS] = server.sockets[0].getsockname()[1]

        instance = await self.start(self.tv.key())

        self.assertFalse(self.reeve.states[DEVICE_ID]["isOn"])
        self.assertEqual((await instance.call("health.get"))["status"], "Healthy")


class CertificateTests(MainTests):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.key = self.tv.key()
        self.other = Tv()
        self.other.certificate = self_signed()
        self.addAsyncCleanup(self.other.switch_off)

    async def replace_by(self, other: Tv) -> None:
        """Another device takes the address of the TV."""
        await self.tv.switch_off()
        await other.switch_on()
        await self.reeve.advance(30)

    async def test_a_device_with_another_certificate_gets_no_key(self) -> None:
        await self.tv.switch_on()
        instance = await self.start(self.key)

        await self.replace_by(self.other)
        away, health = self.reeve.online[DEVICE_ID], await instance.call("health.get")
        [issue] = self.reeve.asked("issue.raise")
        ready = await instance.call("repair_flow.start", {"repairFlowId": PAIR_AGAIN})
        await self.other.switch_off()
        await self.tv.switch_on()
        await self.reeve.advance(10)

        self.assertEqual((self.other.given, away), ([], False))
        self.assertEqual(health["status"], "Degraded")
        self.assertIn("another certificate", health["message"])
        self.assertEqual((issue["severity"], issue["repairFlowId"]), ("Error", PAIR_AGAIN))
        self.assertIn("another certificate", issue["message"])
        self.assertIn("another certificate", ready["description"])
        self.assertTrue(self.reeve.states[DEVICE_ID]["isOn"] and self.reeve.online[DEVICE_ID])
        self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})
        self.assertEqual(self.reeve.asked("issue.clear")[-1], {"code": KEY_REFUSED})

    async def test_another_certificate_is_told_when_the_name_has_a_silent_address_too(self) -> None:
        def addresses(host: str, port: int, *_: Any, **__: Any) -> list[Any]:
            self.assertEqual(host, "tv.example")
            kind = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "")
            return [(*kind, (address, port)) for address in ("127.0.0.1", "127.0.0.2")]

        await self.other.switch_on()
        configuration = {"host": "tv.example", "clientKey": self.key, "deviceId": DEVICE_ID, "name": "LG"}
        instance = self.reeve.create(**configuration, certificate=CERTIFICATE.fingerprint)
        with patch("socket.getaddrinfo", addresses):
            await instance.start()

        self.assertIn("another certificate", (await instance.call("health.get"))["message"])
        self.assertEqual(self.other.given, [])

    async def test_a_device_without_encryption_gets_no_key(self) -> None:
        await self.tv.switch_on()
        await self.start(self.key)
        self.other.has_wss = False

        await self.replace_by(self.other)

        self.assertEqual(self.other.given, [])
        self.assertEqual(self.reeve.states[DEVICE_ID]["state"], "off")

    async def test_the_repair_trusts_the_new_certificate_and_does_not_send_the_old_key(self) -> None:
        await self.tv.switch_on()
        instance = await self.start(self.key)
        self.configured(self.key, CERTIFICATE.fingerprint)
        await self.replace_by(self.other)
        self.other.accept()

        done = await self.repaired(instance, "new-screen")

        self.assertEqual(done["kind"], "Finish")
        [new] = self.other.keys
        config = self.reeve.asked("settings.config.save")[-1]["config"]
        self.assertEqual((config["clientKey"], config["certificate"]), (new, self.other.certificate.fingerprint))
        self.assertNotIn(self.key, self.other.given)
        self.assertTrue(self.reeve.online[DEVICE_ID])
        self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})

    async def test_a_refused_key_is_replaced_only_by_the_known_tv(self) -> None:
        for certificate in (CERTIFICATE.fingerprint, ""):
            with self.subTest(certificate=certificate):
                await self.tv.switch_on()
                self.tv.accept(False)
                stored = self.keep(self.configured("OLD-KEY", certificate))
                instance = self.reeve.create(**stored)
                await instance.start()
                self.assertEqual(self.reeve.asked("issue.raise")[-1]["repairFlowId"], PAIR_AGAIN)
                await self.replace_by(self.other)
                self.other.accept()

                told = await self.repaired(instance, "screen")

                self.assertIn("another certificate", told["step"]["description"])
                self.assertEqual((self.other.given, stored["clientKey"]), ([], "OLD-KEY"))
                confirmed = await self.repaired(instance, "new-screen")
                self.assertEqual(confirmed["kind"], "Finish")
                self.assertEqual(stored["certificate"], self.other.certificate.fingerprint)
                await instance.stop()
                await self.other.switch_off()
                self.other.given.clear()

    async def test_a_repair_without_the_instance_asks_before_it_trusts_another_certificate(self) -> None:
        stored = self.keep(self.configured(self.key, CERTIFICATE.fingerprint))
        await self.other.switch_on()
        self.other.accept()

        told = await self.repaired(None, "screen")
        self.assertIn("another certificate", told["step"]["description"])
        self.assertEqual((self.other.given, stored["certificate"]), ([], CERTIFICATE.fingerprint))
        screen = await self.repair(None, told["step"]["id"])
        done = await self.repaired(None, screen["step"]["id"])

        self.assertEqual(done["kind"], "Finish")
        self.assertEqual(stored["certificate"], self.other.certificate.fingerprint)

    async def test_a_tv_that_had_encryption_is_not_paired_again_without_it(self) -> None:
        self.configured(self.key, CERTIFICATE.fingerprint)
        self.other.has_wss = False
        await self.other.switch_on()
        self.other.accept()

        answer = await self.repaired(None, "screen")

        self.assertEqual((answer["kind"], self.other.given), ("Next", []))

    async def test_a_tv_from_before_the_update_is_remembered_at_its_first_connection(self) -> None:
        configuration = self.configured(self.key)
        stored = self.keep(configuration)
        instance = await self.start(self.key, None)
        await self.tv.switch_on()
        await self.reeve.advance(60)
        self.assertTrue(self.reeve.states[DEVICE_ID]["isOn"])
        self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})
        self.assertEqual(stored, configuration | {"certificate": CERTIFICATE.fingerprint})
        [saved] = self.reeve.asked("settings.config.save")
        self.assertEqual((saved["instanceId"], saved["sensitiveFieldNames"]), (ID, ["clientKey"]))
        await instance.stop()
        await self.reeve.create(**stored).start()
        await self.reeve.advance(60)
        self.assertEqual(len(self.reeve.asked("settings.config.save")), 1)

        await self.replace_by(self.other)
        self.assertEqual(self.other.given, [])

    async def test_the_certificate_that_another_replica_remembered_counts(self) -> None:
        for is_late in (False, True):
            with self.subTest(is_late=is_late):
                tv = Tv()
                self.addAsyncCleanup(tv.switch_off)
                await tv.switch_on()
                key = tv.key()
                stored = self.keep(self.configured(key))
                if not is_late:
                    stored["certificate"] = "ab" * 32
                instance = await self.start(key, None)
                stored["certificate"] = "ab" * 32
                await self.reeve.advance(30)
                asked = len(tv.given)
                await self.reeve.advance(60)

                self.assertEqual(stored["certificate"], "ab" * 32)
                self.assertEqual(len(tv.given), asked)
                self.assertIn("another certificate", (await instance.call("health.get"))["message"])
                await instance.stop()
                await tv.switch_off()

    async def test_an_encrypted_connection_that_fails_once_is_tried_first_again(self) -> None:
        for allowed in (None, True):
            with self.subTest(allowed=allowed):
                tv = Tv()
                tv.has_ws = True
                self.addAsyncCleanup(tv.switch_off)
                key = tv.key()
                stored = self.keep(self.configured(key))
                await tv.switch_on()
                encrypted = simulator.PORTS.pop(simulator.WSS)
                instance = self.reeve.create(**stored, allowUnencrypted=allowed)
                await instance.start()
                self.assertTrue(self.reeve.states[DEVICE_ID]["isOn"])

                simulator.PORTS[simulator.WSS] = encrypted
                for open_socket in list(tv.sockets):
                    await open_socket.close()
                await self.reeve.until(lambda: not self.reeve.states[DEVICE_ID]["isOn"])
                await self.reeve.advance(30)

                self.assertEqual(stored["certificate"], CERTIFICATE.fingerprint)
                self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})
                await instance.stop()
                await tv.switch_off()

    async def test_a_certificate_that_is_stored_already_counts_before_the_first_connection(self) -> None:
        stored = self.keep(self.configured(self.key))
        stored["certificate"] = CERTIFICATE.fingerprint
        await self.other.switch_on()
        instance = await self.start(self.key, None)

        self.assertEqual(self.other.given, [])
        self.assertIn("another certificate", (await instance.call("health.get"))["message"])

    async def test_a_certificate_that_cannot_be_read_is_named(self) -> None:
        for certificate in ("nonsense", "abcd", "zz" * 32):
            with self.subTest(certificate=certificate):
                await self.tv.switch_off()
                await self.tv.switch_on()
                self.tv.given.clear()
                instance = await self.start(self.key, certificate)
                health = await instance.call("health.get")
                await self.reeve.advance(20)

                self.assertEqual((self.tv.given, health["status"]), ([], "Degraded"))
                self.assertIn("fingerprint of the certificate", health["message"])
                self.assertEqual(self.reeve.asked("issue.raise")[-1]["repairFlowId"], PAIR_AGAIN)
                await instance.stop()

    async def test_a_new_certificate_with_the_same_key_reaches_the_instance(self) -> None:
        await self.tv.switch_on()
        instance = await self.start(self.key)
        self.keep(self.configured(self.key, CERTIFICATE.fingerprint))
        self.other.keys.add(self.key)
        await self.replace_by(self.other)
        with patch.object(self.other, "key", return_value=self.key):
            self.other.keys.clear()
            self.other.accept()
            await self.repaired(instance, "new-screen")
        self.other.keys.add(self.key)
        await self.reeve.advance(20)

        self.assertTrue(self.reeve.states[DEVICE_ID]["isOn"] and self.reeve.online[DEVICE_ID])
        self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})

    async def test_the_warning_stays_when_the_other_device_falls_silent(self) -> None:
        await self.tv.switch_on()
        instance = await self.start(self.key)
        await self.replace_by(self.other)
        await self.other.switch_off()
        await self.reeve.advance(30)

        self.assertIn("another certificate", (await instance.call("health.get"))["message"])
        ready = await instance.call("repair_flow.start", {"repairFlowId": PAIR_AGAIN})
        self.assertIn("another certificate", ready["description"])
        self.assertNotIn({"code": KEY_REFUSED}, self.reeve.asked("issue.clear")[1:])
        self.assertTrue(self.reeve.online[DEVICE_ID])
        self.assertEqual(self.reeve.states[DEVICE_ID]["state"], "off")

        await self.tv.switch_on()
        await self.reeve.advance(20)
        self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})
        self.assertNotIn(
            "another certificate",
            (await instance.call("repair_flow.start", {"repairFlowId": PAIR_AGAIN}))["description"],
        )

    async def test_the_known_tv_that_refuses_the_key_is_no_other_device(self) -> None:
        for is_answered in (True, False):
            with self.subTest(is_answered=is_answered):
                await self.tv.switch_on()
                key = self.tv.key()
                instance = await self.start(key)
                await self.replace_by(self.other)
                self.assertIn("another certificate", (await instance.call("health.get"))["message"])
                self.tv.keys.clear()
                if is_answered:
                    self.tv.accept(False)
                else:
                    self.tv.answer = None

                await self.other.switch_off()
                with patch.object(main, "LET_IN_SECONDS", 0.3):
                    await self.tv.switch_on()
                    await self.reeve.advance(10)

                self.assertNotIn("another certificate", (await instance.call("health.get"))["message"])
                ready = await instance.call("repair_flow.start", {"repairFlowId": PAIR_AGAIN})
                self.assertNotIn("another certificate", ready["description"])
                if is_answered:
                    self.assertIn("does not accept", self.reeve.asked("issue.raise")[-1]["message"])
                else:
                    self.assertEqual(self.reeve.asked("issue.clear")[-1], {"code": KEY_REFUSED})
                await instance.stop()
                await self.tv.switch_off()

    async def test_no_key_follows_a_redirect(self) -> None:
        self.tv.has_ws = self.tv.redirects = True
        await self.tv.switch_on()
        self.tv.accept()

        await self.start(self.key)
        paired = await self.repaired_unpinned()

        self.assertEqual((self.tv.given, paired["kind"]), ([], "Next"))

    async def repaired_unpinned(self) -> Any:
        self.keep(self.configured(self.key, "") | {"allowUnencrypted": "False"})
        return await self.repaired(None, "screen")

    async def test_a_key_that_was_not_saved_does_not_stand_in_for_a_new_pairing(self) -> None:
        await self.tv.switch_on()
        self.tv.accept()
        instance = await self.start("OLD-KEY")
        self.keep(self.configured("OLD-KEY", CERTIFICATE.fingerprint))
        await self.replace_by(self.other)

        answer = await self.repair(instance, "ready")

        self.assertEqual((answer["kind"], answer["step"]["id"]), ("Next", "screen"))
        self.assertEqual(self.reeve.asked("settings.config.save"), [])

    async def test_a_repair_does_without_encryption_only_when_that_is_allowed_and_was_always_so(self) -> None:
        self.other.has_wss = False
        await self.other.switch_on()
        self.other.accept()
        for certificate, allowed, kind in (
            (CERTIFICATE.fingerprint, "True", "Next"),
            ("", "False", "Next"),
            ("", "", "Next"),
            ("", "True", "Finish"),
        ):
            with self.subTest(certificate=certificate, allowed=allowed):
                self.other.given.clear()
                self.keep(self.configured(self.key, certificate) | {"allowUnencrypted": allowed})
                answer = await self.repaired(None, "screen")
                self.assertEqual((answer["kind"], len(self.other.given)), (kind, int(kind == "Finish")))

    async def test_a_certificate_that_cannot_be_saved_is_saved_later(self) -> None:
        stored = self.keep(self.configured(self.key))
        self.reeve.answer("settings.config.save", HostError("The settings are away.", "INTERNAL"))
        await self.tv.switch_on()
        await self.start(self.key, None)
        await self.reeve.advance(60)
        self.assertTrue(self.reeve.online[DEVICE_ID])
        self.assertEqual(len([line for line in self.log.lines if "could not be saved" in line]), 1)

        stored = self.keep(stored)
        await self.reeve.advance(60)

        self.assertEqual(stored["certificate"], CERTIFICATE.fingerprint)
        await self.replace_by(self.other)
        self.assertEqual(self.other.given, [])


class UnencryptedTests(MainTests):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.tv.has_wss = False
        await self.tv.switch_on()
        self.keep(self.configured(""))

    async def begin(self, allowed: bool | None) -> Instance:
        configuration = {**HOST, "clientKey": self.tv.key(), "deviceId": DEVICE_ID, "allowUnencrypted": allowed}
        instance = self.reeve.create(**configuration)
        await instance.start()
        return instance

    async def test_a_tv_without_encryption_is_paired_only_when_that_is_allowed(self) -> None:
        self.tv.accept()

        refused = await self.paired({"device": HOST | {"allowUnencrypted": False}})
        given = list(self.tv.given)
        allowed = await self.paired({"device": HOST | {"allowUnencrypted": True}})

        self.assertEqual((refused["kind"], refused["step"]["id"], given), ("Next", "device", []))
        self.assertIn("offers no encryption", refused["step"]["description"])
        self.assertEqual(allowed["finalConfig"]["certificate"], "")
        self.assertIs(allowed["finalConfig"]["allowUnencrypted"], True)

    async def test_a_tv_without_encryption_is_healthy_when_that_is_allowed(self) -> None:
        instance = await self.begin(True)

        self.assertTrue(self.reeve.states[DEVICE_ID]["isOn"])
        self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})

    async def test_a_tv_without_encryption_gets_no_key_when_that_is_not_allowed(self) -> None:
        instance = await self.begin(False)

        self.assertEqual(self.tv.given, [])
        health = await instance.call("health.get")
        self.assertEqual(health["status"], "Degraded")
        self.assertIn("offers no encryption", health["message"])
        self.assertFalse(self.reeve.online[DEVICE_ID])

    async def test_an_instance_from_before_the_update_works_on_and_says_what_to_do(self) -> None:
        instance = await self.begin(None)

        self.assertTrue(self.reeve.states[DEVICE_ID]["isOn"] and self.reeve.online[DEVICE_ID])
        health = await instance.call("health.get")
        self.assertEqual(health["status"], "Degraded")
        self.assertIn("without encryption", health["message"])
        self.assertIn("Edit the configuration", health["message"])

    async def test_an_edit_of_an_undecided_instance_asks_for_the_choice(self) -> None:
        configured = {**HOST, "clientKey": REDACTED, "deviceId": DEVICE_ID, "name": "LG", "wakeAddress": ""}
        before = {"__options_flow_prior__": configured}
        answers = HOST | {"wakeAddress": "192.0.2.255", "allowUnencrypted": False}

        asked = await self.submit("device", answers, before)
        self.assertEqual((asked["kind"], asked["step"]["id"]), ("Next", "choice"))
        [field] = asked["step"]["fields"]
        self.assertEqual([option["value"] for option in field["options"]], ["later", "allow", "refuse"])
        saved = configured | {"wakeAddress": "192.0.2.255"}
        for answer, expected in {
            "later": saved,
            "allow": saved | {"allowUnencrypted": True},
            "refuse": saved | {"allowUnencrypted": False},
        }.items():
            with self.subTest(answer=answer):
                done = await self.submit("choice", {"choice": answer}, before | {"device": answers})
                self.assertEqual(done, {"kind": "Finish", "finalConfig": expected})

        allowed = {"__options_flow_prior__": configured | {"allowUnencrypted": "True"}}
        asked = await self.submit("device", answers, allowed)
        self.assertEqual((asked["kind"], asked["step"]["id"]), ("Next", "choice"))
        for decided in ({"certificate": CERTIFICATE.fingerprint}, {"allowUnencrypted": "False"}):
            with self.subTest(decided=decided):
                done = await self.submit("device", answers, {"__options_flow_prior__": configured | decided})
                self.assertEqual(done["kind"], "Finish")
        ticked = await self.submit("device", answers | {"allowUnencrypted": True}, before)
        self.assertIs(ticked["finalConfig"]["allowUnencrypted"], True)

    async def test_a_tv_that_gets_encryption_is_remembered(self) -> None:
        for allowed in (None, True):
            with self.subTest(allowed=allowed):
                self.tv.has_wss = False
                await self.tv.switch_off()
                await self.tv.switch_on()
                stored = self.keep(self.configured(""))
                instance = await self.begin(allowed)
                await self.tv.switch_off()
                self.tv.has_wss = True
                await self.tv.switch_on()
                await self.reeve.advance(30)

                self.assertEqual(stored["certificate"], CERTIFICATE.fingerprint)
                self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})
                await instance.stop()
