import asyncio
import json
import logging
import os
import ssl
import tempfile
import unittest
from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

from androidtvremote2.certificate_generator import generate_selfsigned_cert
from reeve import PluginError
from reeve.testing import Harness, Instance

import connection
import devices
import simulator
from main import NOT_PAIRED, PAIR_AGAIN, AndroidTvRemote
from simulator import DEVICE_ID, IME, LAUNCHER, MODEL, NETFLIX, OTHER_CERTIFICATE, PAIRING, REMOTE, STORE, YOUTUBE, Tv

ID = "3f2b8f0e-5d0c-4a55-9d53-5a8f2a6c1c11"
FLOW = "Kq3x-Zw81"
REDACTED = "***REDACTED***"
HOST = {"host": "192.0.2.20"}
CREDENTIALS, OTHER_CREDENTIALS = (b"".join(generate_selfsigned_cert("Reeve")).decode("ascii") for _ in range(2))
APPS = f"Netflix = {NETFLIX}\nTrailer=https://www.youtube.com/watch?v=abc"


class Log(logging.Handler):
    """Everything that the plugin and its libraries write at any level."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(name)s %(levelname)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


async def toaster(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """A device of another maker."""
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\ntoast")
    writer.close()


async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.read()
    writer.close()


class MainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(AndroidTvRemote, "reeve-plugin.json"))
        root, self.log = logging.getLogger(), Log()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.NOTSET)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, self.log)
        self.addCleanup(connection.Pairing.end, FLOW)
        self.tv = Tv()
        self.addAsyncCleanup(self.tv.unplug)

    @property
    def state(self) -> dict[str, Any]:
        return self.reeve.states[DEVICE_ID]

    async def start(self, credentials: str = CREDENTIALS, *, showApp: bool | None = None) -> Instance:
        given = {**HOST, "credentials": credentials, "deviceId": DEVICE_ID, "name": MODEL, "apps": APPS}
        instance = self.reeve.create(**given, showApp=showApp)
        await instance.start()
        return instance

    async def start_paired(self, *, showApp: bool | None = None) -> Instance:
        self.tv.knows(CREDENTIALS)
        await self.tv.plug_in()
        instance = await self.start(showApp=showApp)
        await self.reeve.until(lambda: self.reeve.states[DEVICE_ID].get("volume") is not None)
        return instance

    async def listen(self, port: int, serve: Any) -> None:
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        self.addCleanup(server.close)
        simulator.PORTS[port] = server.sockets[0].getsockname()[1]

    async def submit(self, step: str, answers: Mapping[str, Any], before: Mapping[str, Any] | None = None) -> Any:
        return await self.reeve.call(
            "config_flow.submit",
            {"flowId": FLOW, "userId": ID, "stepId": step, "answers": answers, "priorStepAnswers": before or {}},
        )

    async def enter(self, code: str | None) -> Any:
        return await self.submit("code", {"code": code or ""}, {"device": HOST})

    async def repair(self, instance: Instance | None, step: str, answers: Mapping[str, Any] | None = None) -> Any:
        request: dict[str, Any] = {
            "repairFlowId": PAIR_AGAIN,
            "flowId": FLOW,
            "userId": ID,
            "pluginInstanceId": ID,
            "issueId": ID,
            "stepId": step,
            "answers": answers or {},
            "priorStepAnswers": {},
        }
        return await (self.reeve if instance is None else instance).call("repair_flow.submit", request)

    def assert_is_secret(self, *credentials: str) -> None:
        reported = json.dumps([self.reeve.asked("issue.raise"), self.reeve.devices, self.reeve.states])
        for line in {line for text in credentials for line in text.splitlines()}:
            self.assertNotIn(line, "\n".join(self.log.lines))
            self.assertNotIn(line, reported)

    def assert_no_warnings(self) -> None:
        self.assertEqual([line for line in self.log.lines if "WARNING" in line or "ERROR" in line], [])


class ConfigFlowTests(MainTests):
    async def test_the_code_on_the_screen_gives_what_the_plugin_starts_with(self) -> None:
        await self.tv.plug_in()

        form = await self.reeve.call("config_flow.start")
        shown = await self.submit(form["id"], {"host": " 192.0.2.20 "})
        code = (self.tv.code or "").lower()
        done = await self.enter(f" {code} ")

        self.assertEqual([field["name"] for field in form["fields"]], ["host"])
        self.assertEqual((shown["kind"], shown["step"]["id"], shown["step"]["mode"]), ("Next", "code", "Form"))
        self.assertEqual(self.tv.asked_by, ["Reeve"])
        self.assertEqual(done["kind"], "Finish")
        credentials = done["finalConfig"].pop("credentials")
        self.assertEqual(done["finalConfig"], {**HOST, "deviceId": DEVICE_ID, "name": MODEL})
        instance = self.reeve.create(**done["finalConfig"], credentials=credentials)
        await instance.start()
        self.assertEqual(self.reeve.devices[DEVICE_ID]["friendlyName"], MODEL)
        self.assertTrue(self.state["isOn"])
        self.assert_is_secret(credentials)
        self.assertNotIn(code, "\n".join(self.log.lines).lower())

    async def test_no_file_is_made(self) -> None:
        await self.tv.plug_in()
        here = os.getcwd()
        with tempfile.TemporaryDirectory() as directory:
            os.chdir(directory)
            try:
                await self.submit("device", HOST)
                done = await self.enter(self.tv.code)
                await self.start(done["finalConfig"]["credentials"])
                self.assertEqual(os.listdir(), [])
            finally:
                os.chdir(here)
        self.assertTrue(self.state["isOn"])

    async def test_a_wrong_code_can_be_corrected(self) -> None:
        await self.tv.plug_in()
        await self.submit("device", HOST)
        code = self.tv.code or ""

        for wrong in (f"{int(code[:2], 16) ^ 1:02X}{code[2:]}", f"{code}0", f"{code[2:]}GG", ""):
            answer = await self.enter(wrong)
            self.assertEqual(answer["kind"], "Retry")
            self.assertIn("shows another code", answer["message"])
        done = await self.enter(code)

        self.assertEqual((done["kind"], self.tv.codes), ("Finish", 1))
        self.assertNotIn(code[2:], "\n".join(self.log.lines))

    async def test_a_code_that_only_the_tv_finds_wrong_leads_to_a_new_one(self) -> None:
        await self.tv.plug_in()
        await self.submit("device", HOST)
        code, self.tv.code = self.tv.code, "000000"

        answer = await self.enter(code)
        done = await self.enter(self.tv.code)

        self.assertEqual((answer["kind"], answer["step"]["id"], self.tv.codes), ("Next", "code", 2))
        self.assertIn("The TV ended the pairing. Now it shows a new one.", answer["step"]["description"])
        self.assertEqual(done["kind"], "Finish")

    async def test_a_pairing_that_was_cancelled_at_the_tv_begins_again(self) -> None:
        await self.tv.plug_in()
        await self.submit("device", HOST)
        code = self.tv.code
        self.tv.cancel()
        await self.tv.until(lambda: self.tv.code is None)

        answer = await self.enter(code)

        self.assertEqual((answer["kind"], answer["step"]["id"], self.tv.codes), ("Next", "code", 2))
        self.assertEqual((await self.enter(self.tv.code))["kind"], "Finish")

    async def test_a_step_that_reaches_another_process_begins_again(self) -> None:
        await self.tv.plug_in()

        answer = await self.enter("A1B2C3")

        self.assertEqual((answer["kind"], answer["step"]["id"], self.tv.codes), ("Next", "code", 1))
        self.assertEqual((await self.enter(self.tv.code))["kind"], "Finish")

    async def test_the_code_leaves_the_screen_when_the_flow_ends(self) -> None:
        await self.tv.plug_in()
        await self.submit("device", HOST)
        self.assertIsNotNone(self.tv.code)

        for _ in range(2):
            await self.reeve.call("config_flow.ended", {"flowId": FLOW, "reason": "Aborted"})

        await self.tv.until(lambda: self.tv.code is None)

    async def test_the_code_leaves_the_screen_when_nobody_enters_it(self) -> None:
        await self.tv.plug_in()
        with patch.object(connection, "CODE_SECONDS", 0.05):
            await self.submit("device", HOST)

        await self.tv.until(lambda: self.tv.code is None)

    async def test_a_tv_that_is_off_cannot_be_paired(self) -> None:
        answer = await self.submit("device", HOST)

        self.assertEqual((answer["kind"], answer["step"]["id"]), ("Next", "device"))
        self.assertEqual(answer["step"]["description"], "The TV at 192.0.2.20 does not answer. It has to be on.")
        self.assertEqual(answer["step"]["fields"][0]["defaultValue"], "192.0.2.20")

    async def test_a_tv_that_goes_away_between_the_steps_leads_back_to_the_address(self) -> None:
        await self.tv.plug_in()
        await self.submit("device", HOST)
        code = self.tv.code
        await self.tv.unplug()
        await self.tv.until(lambda: self.tv.code is None)

        answer = await self.enter(code)

        self.assertEqual((answer["kind"], answer["step"]["id"]), ("Next", "device"))

    async def test_a_device_of_another_maker_is_not_paired(self) -> None:
        for serve, text in (
            (toaster, "does not answer like an Android TV"),
            (silent, "The TV at 192.0.2.20 does not answer."),
        ):
            await self.listen(PAIRING, serve)
            with self.subTest(text), patch.object(connection, "START_SECONDS", 1):
                answer = await self.submit("device", HOST)
                self.assertEqual(answer["step"]["id"], "device")
                self.assertIn(text, answer["step"]["description"])

    async def test_a_device_that_only_speaks_tls_is_not_paired(self) -> None:
        self.tv.says_nothing = True
        await self.tv.plug_in()

        with patch.object(connection, "START_SECONDS", 1):
            answer = await self.submit("device", HOST)

        self.assertEqual(answer["step"]["id"], "device")

    async def test_the_settings_of_an_instance_keep_its_key(self) -> None:
        configured = {"host": "192.0.2.1", "credentials": REDACTED, "deviceId": DEVICE_ID, "showApp": "False"}
        before = {"__options_flow_prior__": configured | {"apps": APPS}}

        settings = await self.submit("device", HOST, before)
        before["device"] = HOST
        wrong = await self.submit("settings", {"apps": "Netflix", "showApp": True}, before)
        done = await self.submit("settings", {"apps": "", "showApp": True}, before)

        self.assertEqual((settings["kind"], settings["step"]["id"]), ("Next", "settings"))
        self.assertEqual([field["defaultValue"] for field in settings["step"]["fields"]], [APPS, "false"])
        self.assertEqual(wrong["kind"], "Retry")
        self.assertIn("'Netflix' is not a name", wrong["message"])
        self.assertEqual(done, {"kind": "Finish", "finalConfig": configured | HOST | {"apps": "", "showApp": True}})
        self.assertEqual(self.tv.codes, 0)


class RepairTests(MainTests):
    def configured(self) -> dict[str, str]:
        configuration = {**HOST, "credentials": CREDENTIALS, "deviceId": DEVICE_ID, "apps": APPS}
        self.reeve.answer("settings.config.get", {"config": configuration})
        return configuration

    async def test_a_tv_that_was_reset_is_paired_again(self) -> None:
        instance = await self.start_paired()
        configuration = self.configured()

        await self.tv.reset()
        await self.reeve.until(lambda: not self.reeve.online[DEVICE_ID])
        await self.reeve.advance(30)
        health = await instance.call("health.get")
        ready = await instance.call("repair_flow.start", {"repairFlowId": PAIR_AGAIN})
        code = await self.repair(instance, ready["id"])
        wrong = await self.repair(instance, "code", {"code": "?"})
        done = await self.repair(instance, "code", {"code": self.tv.code or ""})

        text = "The TV at 192.0.2.20 does not know Reeve any more."
        self.assertEqual(health, {"status": "Degraded", "message": text})
        [issue] = self.reeve.asked("issue.raise")
        self.assertEqual((issue["code"], issue["message"], issue["repairFlowId"]), (NOT_PAIRED, text, PAIR_AGAIN))
        self.assertEqual((ready["mode"], code["step"]["id"], wrong["kind"]), ("InfoMessage", "code", "Retry"))
        self.assertEqual(done["kind"], "Finish")
        [saved] = self.reeve.asked("settings.config.save")
        new = saved["config"]["credentials"]
        self.assertNotEqual(new, CREDENTIALS)
        self.assertEqual(
            saved,
            {
                "instanceId": ID,
                "config": configuration | {"credentials": new},
                "sensitiveFieldNames": ["credentials"],
            },
        )
        self.assertTrue(self.reeve.online[DEVICE_ID])
        self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})
        self.assertEqual(self.reeve.asked("issue.clear"), [{"code": NOT_PAIRED}] * 2)
        await instance.command(DEVICE_ID, {"mediaplayer.volume": 42})
        self.assertEqual(self.tv.volume, 21)
        self.assert_is_secret(CREDENTIALS, new)

    async def test_the_repair_works_without_the_instance(self) -> None:
        await self.tv.plug_in()
        self.configured()

        await self.repair(None, "ready")
        done = await self.repair(None, "code", {"code": self.tv.code or ""})

        self.assertEqual(done["kind"], "Finish")
        self.assertEqual(len(self.reeve.asked("settings.config.save")), 1)

    async def test_another_tv_at_the_address_is_not_paired(self) -> None:
        other = Tv(OTHER_CERTIFICATE)
        self.addAsyncCleanup(other.unplug)
        await other.plug_in()
        self.configured()

        answer = await self.repair(None, "ready")

        self.assertEqual((answer["kind"], answer["step"]["id"]), ("Next", "ready"))
        self.assertIn("Another TV has the address 192.0.2.20 now", answer["step"]["description"])
        self.assertEqual(other.codes, 0)

    async def test_a_tv_that_is_off_is_paired_later(self) -> None:
        self.configured()

        answer = await self.repair(None, "ready")

        self.assertEqual(answer["step"]["id"], "ready")
        self.assertEqual(answer["step"]["description"], "The TV at 192.0.2.20 does not answer. It has to be on.")

    async def test_a_certificate_that_the_tv_does_not_know_is_refused_with_both_versions_of_tls(self) -> None:
        for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
            with self.subTest(version):
                self.tv.version = version
                await self.tv.reset()
                self.tv.knows(OTHER_CREDENTIALS)
                refused = await self.start()
                self.assertEqual((await refused.call("health.get"))["status"], "Degraded")
                self.assertFalse(self.reeve.online[DEVICE_ID])
                await refused.stop()
                accepted = await self.start(OTHER_CREDENTIALS)
                self.assertEqual(await accepted.call("health.get"), {"status": "Healthy"})
                await accepted.stop()


class AwayTests(MainTests):
    async def test_a_tv_that_is_away_at_the_start_is_offline_until_it_comes(self) -> None:
        self.tv.knows(CREDENTIALS)
        instance = await self.start()
        online, health = self.reeve.online[DEVICE_ID], await instance.call("health.get")
        with self.assertRaisesRegex(PluginError, "SHIELD Android TV is not connected"):
            await instance.command(DEVICE_ID, {"mediaplayer.isOn": True})

        await self.tv.plug_in()
        await self.reeve.advance(10)

        self.assertFalse(online)
        self.assertEqual(health["status"], "Healthy")
        self.assertEqual(
            health["message"],
            "The TV at 192.0.2.20 does not answer. That is normal for a TV that leaves the network when it is off.",
        )
        self.assertTrue(self.reeve.online[DEVICE_ID] and self.state["isOn"])
        self.assertEqual(await instance.call("health.get"), {"status": "Healthy"})
        self.assertEqual(self.reeve.asked("issue.raise"), [])
        self.assert_no_warnings()

    async def test_a_tv_that_loses_its_power_is_offline_at_once_and_returns(self) -> None:
        instance = await self.start_paired()

        await self.tv.unplug()
        await self.reeve.until(lambda: not self.reeve.online[DEVICE_ID])
        health = await instance.call("health.get")
        await self.reeve.advance(60)
        self.tv.volume = 40
        await self.tv.plug_in()
        await self.reeve.advance(10)
        await self.reeve.until(lambda: self.state.get("volume") == 80)

        self.assertIn("ended the connection", health["message"])
        self.assertTrue(self.reeve.online[DEVICE_ID])
        self.assertEqual(self.tv.connections, 2)
        self.assert_no_warnings()

    async def test_a_device_of_another_maker_is_away_and_not_refused(self) -> None:
        await self.listen(REMOTE, toaster)

        instance = await self.start()

        health = await instance.call("health.get")
        self.assertEqual(health["status"], "Healthy")
        self.assertIn("does not answer like an Android TV", health["message"])
        self.assertEqual(self.reeve.asked("issue.raise"), [])

    async def test_a_tv_that_takes_the_connection_and_says_nothing_is_away(self) -> None:
        self.tv.knows(CREDENTIALS)
        self.tv.says_nothing = True
        await self.tv.plug_in()

        with patch("main.CONNECT_SECONDS", 0.3):
            instance = await self.start()

        self.assertFalse(self.reeve.online[DEVICE_ID])
        self.assertIn("does not answer", (await instance.call("health.get"))["message"])

    async def test_an_instance_that_stopped_leaves_the_tv_alone(self) -> None:
        instance = await self.start_paired()

        await instance.stop()
        with self.assertRaisesRegex(PluginError, "is not connected"):
            await instance.command(DEVICE_ID, {"mediaplayer.isOn": False})

        self.assertEqual((self.tv.is_on, self.tv.keys), (True, []))


class StateTests(MainTests):
    async def test_the_device_and_its_state(self) -> None:
        await self.start_paired()
        await self.reeve.until(lambda: self.state.get("source"))

        device = self.reeve.devices[DEVICE_ID]
        self.assertEqual((device["deviceKind"], device["friendlyName"]), ("mediaPlayer", MODEL))
        self.assertEqual(device["source"]["allowedValues"], ["Netflix", "Trailer"])
        self.assertTrue(device["volume"]["isControllable"] and device["isMuted"]["isControllable"])
        shown = {key: self.state[key] for key in ("isOn", "state", "volume", "isMuted", "source", "online")}
        self.assertEqual(
            shown,
            {"isOn": True, "state": "on", "volume": 40, "isMuted": False, "source": LAUNCHER, "online": True},
        )

    async def test_changes_at_the_tv_show_at_once(self) -> None:
        await self.start_paired()

        self.tv.set_volume(5, is_muted=True)
        await self.reeve.until(lambda: (self.state.get("volume"), self.state.get("isMuted")) == (10, True))
        self.tv.open_app(NETFLIX)
        await self.reeve.until(lambda: self.state.get("source") == "Netflix")
        self.tv.open_app(YOUTUBE)
        await self.reeve.until(lambda: self.state.get("source") == YOUTUBE)
        self.tv.switch(False)
        await self.reeve.until(lambda: not self.state["isOn"])

        self.assertEqual((self.state["state"], self.state["online"]), ("off", True))
        self.assertIsNone(self.state.get("source"))

    async def test_a_tv_without_a_volume_of_its_own(self) -> None:
        self.tv.volume = self.tv.volume_max = 0
        self.tv.knows(CREDENTIALS)
        await self.tv.plug_in()
        instance = await self.start()
        await self.reeve.until(lambda: not self.reeve.devices[DEVICE_ID]["volume"]["isControllable"])

        self.assertFalse(self.reeve.devices[DEVICE_ID]["isMuted"]["isControllable"])
        self.assertIsNone(self.state.get("volume"))
        with self.assertRaises(PluginError) as refused:
            await instance.command(DEVICE_ID, {"mediaplayer.volume": 10})
        self.assertEqual((refused.exception.code, self.tv.keys), ("NOT_SUPPORTED", []))

    async def test_the_current_app_can_be_left_out(self) -> None:
        await self.start_paired(showApp=False)

        self.assertFalse(self.tv.features & IME)
        self.assertIsNone(self.state.get("source"))


class CommandTests(MainTests):
    async def test_power_is_a_key_that_is_pressed_only_for_a_change(self) -> None:
        instance = await self.start_paired()

        await asyncio.gather(*(instance.command(DEVICE_ID, {"mediaplayer.isOn": False}) for _ in range(2)))
        off = self.state["isOn"], self.tv.is_on
        await asyncio.gather(*(instance.command(DEVICE_ID, {"mediaplayer.isOn": True}) for _ in range(2)))

        self.assertEqual((off, self.state["isOn"], self.tv.is_on), ((False, False), True, True))
        self.assertEqual(self.tv.keys, ["POWER", "POWER"])

    async def test_a_tv_that_leaves_the_network_was_switched_off(self) -> None:
        instance = await self.start_paired()
        self.tv.leaves_the_network_when_off = True

        await instance.command(DEVICE_ID, {"mediaplayer.isOn": False})

        self.assertFalse(self.tv.is_on)

    async def test_a_volume_is_reached_in_steps(self) -> None:
        instance = await self.start_paired()

        for percent, level in ((50, 25), (10, 5), (10, 5), (100, 50), (0, 0)):
            await instance.command(DEVICE_ID, {"mediaplayer.volume": percent})
            self.assertEqual((self.tv.volume, self.state["volume"]), (level, percent))

        self.assertEqual(len(self.tv.keys), 5 + 20 + 45 + 50)

    async def test_large_steps_go_past_a_volume_by_less_than_one_step(self) -> None:
        self.tv.volume_step = 3
        instance = await self.start_paired()

        await instance.command(DEVICE_ID, {"mediaplayer.volume": 50})

        self.assertEqual((self.tv.volume, self.tv.keys), (26, ["VOLUME_UP"] * 2))

    async def test_mute_is_a_key_that_is_pressed_only_for_a_change(self) -> None:
        instance = await self.start_paired()

        for value in (False, True, True, False):
            await instance.command(DEVICE_ID, {"mediaplayer.isMuted": value})
            self.assertEqual((self.tv.is_muted, self.state["isMuted"]), (value, value))

        self.assertEqual(self.tv.keys, ["VOLUME_MUTE", "VOLUME_MUTE"])

    async def test_playback(self) -> None:
        instance = await self.start_paired()

        for token in self.reeve.devices[DEVICE_ID]["command"]["allowedValues"]:
            await instance.command(DEVICE_ID, {"mediaplayer.command": {"kind": "Enum", "tokenValue": token}})
        await self.tv.until(lambda: len(self.tv.keys) == 5)

        self.assertEqual(self.tv.keys, ["MEDIA_PLAY", "MEDIA_PAUSE", "MEDIA_STOP", "MEDIA_NEXT", "MEDIA_PREVIOUS"])

    async def test_apps_start_by_name_by_id_and_by_link(self) -> None:
        instance = await self.start_paired()

        for source in ("Netflix", YOUTUBE, "Trailer"):
            await self.choose(instance, source)
        await self.tv.until(lambda: len(self.tv.links) == 3)

        self.assertEqual(self.tv.links, [STORE + NETFLIX, STORE + YOUTUBE, "https://www.youtube.com/watch?v=abc"])
        with self.assertRaises(PluginError) as refused:
            await self.choose(instance, "Nothing")
        self.assertEqual(refused.exception.code, "NOT_SUPPORTED")

    async def test_a_key_that_the_tv_ignores_fails(self) -> None:
        instance = await self.start_paired()
        self.tv.ignores_keys = True

        commands: list[dict[str, bool | int]] = [
            {"mediaplayer.isOn": False},
            {"mediaplayer.volume": 90},
            {"mediaplayer.isMuted": True},
        ]
        with patch.object(devices, "ANSWER_SECONDS", 0.1):
            for values in commands:
                with self.assertRaisesRegex(PluginError, "did not react"):
                    await instance.command(DEVICE_ID, values)

        self.assertEqual(self.tv.keys, ["POWER", "VOLUME_UP", "VOLUME_MUTE"])

    async def test_what_an_android_tv_does_not_have_is_refused(self) -> None:
        instance = await self.start_paired()

        with self.assertRaises(PluginError) as refused:
            await instance.command(DEVICE_ID, {"mediaplayer.position": 3})

        self.assertEqual(refused.exception.code, "NOT_SUPPORTED")

    async def choose(self, instance: Instance, source: str) -> None:
        await instance.command(DEVICE_ID, {"mediaplayer.source": {"kind": "OpenEnum", "textValue": source}})
