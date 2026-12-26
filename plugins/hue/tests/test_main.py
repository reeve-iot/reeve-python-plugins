import asyncio
import json
import logging
import unittest
from collections.abc import Mapping
from typing import Any
from unittest import mock

import reeve
from aiohue.v2.controllers import events
from reeve.testing import Harness, Instance

import connection
import simulator
from main import CONFIGURED, PAIR_AGAIN, PAIRING_LOST, Hue
from simulator import device, dimming, light

ID = "3f2b8f0e-5d0c-4a55-9d53-5a8f2a6c1c11"
REDACTED = "***REDACTED***"
LAMP, DESK = "lamp/light/1", "desk/light/1"
ON = {"light.isOn": True}


class Log(logging.Handler):
    """Everything that the plugin and its libraries write at any level."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.stream_ended = asyncio.Event()
        self.setFormatter(logging.Formatter("%(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))
        if "Disconnected from EventStream" in self.lines[-1]:
            self.stream_ended.set()


class MainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(Hue, "reeve-plugin.json"))
        root, self.log = logging.getLogger(), Log()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.NOTSET)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, self.log)

    async def listen(self, **options: Any) -> simulator.Bridge:
        bridge = simulator.Bridge([*device("Lamp", light(**dimming())), *device("Desk", light(**dimming()))], **options)
        await bridge.listen()
        self.addAsyncCleanup(bridge.close)
        return bridge

    def configuration(self, bridge: simulator.Bridge, key: str | None = None) -> dict[str, str]:
        return {
            "host": bridge.host,
            "applicationKey": key or bridge.key(),
            "certificate": bridge.certificate,
            "bridgeId": bridge.short_id,
        }

    async def start(self, configuration: Mapping[str, str]) -> Instance:
        instance = self.reeve.create(**configuration)
        await instance.start()
        return instance

    async def submit(
        self, step: str, answers: Mapping[str, Any] | None = None, *, before: Mapping[str, Any] | None = None
    ) -> Any:
        request = {
            "flowId": "Kq3x-Zw81",
            "userId": ID,
            "stepId": step,
            "answers": answers or {},
            "priorStepAnswers": before or {},
        }
        return await self.reeve.call("config_flow.submit", request)

    async def repair(self, instance: Instance | None) -> Any:
        request: dict[str, Any] = {
            "repairFlowId": PAIR_AGAIN,
            "flowId": "p0Lw_1aa",
            "userId": ID,
            "pluginInstanceId": ID,
            "issueId": ID,
            "stepId": "button",
            "answers": {},
            "priorStepAnswers": {},
        }
        return await (self.reeve if instance is None else instance).call("repair_flow.submit", request)

    async def health(self, instance: Instance) -> tuple[str, str]:
        health = await instance.call("health.get")
        self.assert_is_secret(health)
        return health["status"], health.get("message", "")

    def assert_is_secret(self, *shown: Any, key: str | None = None) -> None:
        keys = [key] if key else [request["applicationKey"] for request in self.configurations]
        texts = [*self.log.lines, json.dumps([self.reeve.asked("issue.raise"), self.reeve.devices, self.reeve.states])]
        for secret in keys:
            self.assertNotIn(secret, "\n".join([*texts, json.dumps(shown)]))

    configurations: tuple[Mapping[str, str], ...] = ()


class ConfigFlowTests(MainTests):
    async def test_the_button_gives_the_key_the_plugin_starts_with(self) -> None:
        bridge = await self.listen()
        address = {"host": bridge.host}

        form = await self.reeve.call("config_flow.start")
        button = await self.submit(form["id"], address)
        waiting = await self.submit("button", before={form["id"]: address})
        bridge.is_button_pressed = True
        done = await self.submit("button", before={form["id"]: address})

        self.assertEqual([field["name"] for field in form["fields"]], ["host"])
        self.assertEqual((button["kind"], button["step"]["mode"]), ("Next", "Polling"))
        self.assertTrue(button["step"]["allowBack"])
        self.assertEqual(button["step"]["pollIntervalMs"], 2000)
        self.assertEqual(waiting, button)
        self.assertEqual(list(bridge.keys), ["reeve#Kq3x-Z"])
        [key] = bridge.keys.values()
        self.assertEqual(done, {"kind": "Finish", "finalConfig": self.configuration(bridge, key)})
        await self.start(done["finalConfig"])
        self.assertIn(LAMP, self.reeve.states)
        self.assert_is_secret(key=key)

    async def test_a_bridge_without_api_v2_is_refused(self) -> None:
        bridge = await self.listen()
        bridge.has_v2 = False

        answer = await self.submit("device", {"host": bridge.host})

        self.assertEqual(answer["kind"], "Retry")
        self.assertIn("old round bridge", answer["message"])

    async def test_a_foreign_device_and_an_empty_address_are_refused(self) -> None:
        bridge = await self.listen()
        bridge.is_hue = False
        answers = [await self.submit("device", {"host": bridge.host})]
        await bridge.close()
        answers.append(await self.submit("device", {"host": bridge.host}))

        for answer in answers:
            self.assertEqual(answer, {"kind": "Retry", "message": f"No Hue Bridge answers at {bridge.host}."})

    async def test_a_device_that_never_answers_is_given_up(self) -> None:
        bridge = await self.listen()
        bridge.speaks.clear()

        with mock.patch.object(connection, "REQUEST_SECONDS", 0.2):
            answer = await self.submit("device", {"host": bridge.host})

        self.assertEqual(answer, {"kind": "Retry", "message": f"No Hue Bridge answers at {bridge.host}."})

    async def test_a_bridge_that_goes_away_while_it_waits_for_the_button_is_said(self) -> None:
        bridge = await self.listen()
        await bridge.close()

        answer = await self.submit("button", before={"device": {"host": bridge.host}})

        self.assertEqual((answer["kind"], answer["step"]["id"]), ("Next", "button"))
        self.assertIn("No Hue Bridge answers", answer["step"]["description"])

    async def test_a_new_address_of_the_same_bridge_keeps_the_key(self) -> None:
        bridge = await self.listen()
        configured = self.configuration(bridge, REDACTED) | {"host": "192.0.2.1"}

        done = await self.submit("device", {"host": bridge.host}, before={CONFIGURED: configured})
        other = await self.submit(
            "device", {"host": bridge.host}, before={CONFIGURED: configured | {"certificate": "00" * 32}}
        )

        self.assertEqual(done, {"kind": "Finish", "finalConfig": configured | {"host": bridge.host}})
        self.assertEqual((other["kind"], other["step"]["id"]), ("Next", "button"))


class PairingLostTests(MainTests):
    async def test_a_key_that_is_revoked_is_replaced_by_the_repair(self) -> None:
        bridge = await self.listen()
        old = self.configuration(bridge)
        self.configurations = (old,)
        instance = await self.start(old)
        self.reeve.answer("settings.config.get", {"config": old | {"other": "kept"}})
        bridge.keys.clear()

        with self.assertRaisesRegex(reeve.PluginError, "does not accept the key"):
            await instance.command(LAMP, ON)
        await self.reeve.advance(5)
        away, health = self.reeve.online[LAMP], await self.health(instance)
        await self.reeve.advance(20)
        step = await instance.call("repair_flow.start", {"repairFlowId": PAIR_AGAIN})
        waiting = await self.repair(instance)
        bridge.is_button_pressed = True
        done = await self.repair(instance)

        self.assertFalse(away)
        self.assertEqual(
            health, ("Degraded", f"The Hue Bridge at {bridge.host} does not accept the key of Reeve any more.")
        )
        [issue] = self.reeve.asked("issue.raise")
        self.assertEqual((issue["code"], issue["repairFlowId"]), (PAIRING_LOST, PAIR_AGAIN))
        self.assertEqual((step["mode"], step["allowBack"], waiting), ("Polling", False, {"kind": "Next", "step": step}))
        self.assertEqual(done["kind"], "Finish")
        [new] = bridge.keys.values()
        [saved] = self.reeve.asked("settings.config.save")
        self.assertEqual(saved["config"], old | {"applicationKey": new, "other": "kept"})
        self.assertEqual((saved["instanceId"], saved["sensitiveFieldNames"]), (ID, ["applicationKey"]))
        self.assertTrue(self.reeve.online[LAMP])
        self.assertEqual(await self.health(instance), ("Healthy", ""))
        self.assertEqual(self.reeve.asked("issue.clear")[-1], {"code": PAIRING_LOST})
        self.assert_is_secret(key=new)

    async def test_a_key_that_is_revoked_while_nobody_sends_a_command(self) -> None:
        bridge = await self.listen()
        instance = await self.start(self.configuration(bridge))
        bridge.keys.clear()
        bridge.break_stream()
        await self.log.stream_ended.wait()
        await self.reeve.advance(5)

        self.assertEqual((await self.health(instance))[0], "Degraded")
        self.assertEqual(len(self.reeve.asked("issue.raise")), 1)

    async def test_a_wrong_key_fails_the_start_and_can_be_repaired(self) -> None:
        bridge = await self.listen()
        wrong = self.configuration(bridge, "WRONG-KEY")
        self.configurations = (wrong,)
        self.reeve.answer("settings.config.get", {"config": wrong})

        with self.assertRaisesRegex(reeve.PluginError, "does not accept the key") as failed:
            await self.start(wrong)
        bridge.is_button_pressed = True
        done = await self.repair(None)

        self.assertEqual(done["kind"], "Finish")
        await self.start(self.reeve.asked("settings.config.save")[0]["config"])
        self.assertTrue(self.reeve.online[LAMP])
        self.assert_is_secret(str(failed.exception))

    async def test_another_certificate_gets_no_key_until_the_bridge_is_paired_again(self) -> None:
        bridge = await self.listen()
        configuration = self.configuration(bridge)
        instance = await self.start(configuration)
        self.reeve.answer("settings.config.get", {"config": configuration})
        await bridge.close()
        await self.log.stream_ended.wait()
        bridge.renew()
        await bridge.listen()

        await self.reeve.advance(5)
        health = await self.health(instance)
        streams = bridge.streams
        bridge.is_button_pressed = True
        done = await self.repair(instance)

        self.assertIn("has another certificate", health[1])
        self.assertEqual(streams, 0)
        self.assertEqual(self.reeve.asked("issue.raise")[0]["repairFlowId"], PAIR_AGAIN)
        self.assertEqual(done["kind"], "Finish")
        self.assertEqual(self.reeve.asked("settings.config.save")[0]["config"]["certificate"], bridge.certificate)
        self.assertEqual(await self.health(instance), ("Healthy", ""))

    async def test_the_repair_pairs_no_other_bridge(self) -> None:
        bridge = await self.listen(bridge_id="ECB5FAFFFE000002")
        configuration = self.configuration(bridge, "OLD") | {"bridgeId": "ecb5fa000001"}
        self.reeve.answer("settings.config.get", {"config": configuration})
        bridge.is_button_pressed = True

        answer = await self.repair(None)

        self.assertIn("Another Hue Bridge answers", answer["step"]["description"])
        self.assertEqual(bridge.keys, {})
        self.assertEqual(self.reeve.asked("settings.config.save"), [])


class ConnectionTests(MainTests):
    async def test_a_stream_that_breaks_misses_nothing(self) -> None:
        bridge = await self.listen()
        instance = await self.start(self.configuration(bridge))
        bridge.break_stream()
        await self.log.stream_ended.wait()
        bridge.change(LAMP, on={"on": True})
        bridge.remove("desk", DESK)

        await self.reeve.advance(5)

        self.assertTrue(self.reeve.states[LAMP]["isOn"])
        self.assertFalse(self.reeve.online[DESK])
        self.assertEqual(await self.health(instance), ("Healthy", ""))
        bridge.change(LAMP, on={"on": False})
        await self.reeve.until(lambda: not self.reeve.states[LAMP]["isOn"])
        self.assertEqual(self.reeve.asked("issue.raise"), [])

    async def test_what_changes_while_the_state_is_read_is_not_missed(self) -> None:
        bridge = await self.listen()
        bridge.speaks.clear()

        start = asyncio.create_task(self.start(self.configuration(bridge)))
        await bridge.was_asked.wait()
        bridge.change(LAMP, on={"on": True})
        bridge.speaks.set()
        await start

        await self.reeve.until(lambda: self.reeve.states[LAMP]["isOn"])

    async def test_a_bridge_that_restarts_is_offline_until_it_returns(self) -> None:
        bridge = await self.listen()
        instance = await self.start(self.configuration(bridge))
        await bridge.close()
        await self.log.stream_ended.wait()

        await self.reeve.advance(5)
        away, health = dict(self.reeve.online), await self.health(instance)
        bridge.change(LAMP, on={"on": True})
        await bridge.listen()
        await self.reeve.advance(5)

        self.assertEqual(away, {LAMP: False, DESK: False})
        self.assertEqual(health, ("Degraded", f"The Hue Bridge at {bridge.host} does not answer."))
        self.assertEqual(self.reeve.online, {LAMP: True, DESK: True})
        self.assertTrue(self.reeve.states[LAMP]["isOn"])
        self.assertEqual(await self.health(instance), ("Healthy", ""))

    async def test_a_bridge_that_is_away_at_the_start_or_never_answers_is_said(self) -> None:
        bridge = await self.listen()
        bridge.speaks.clear()
        with (
            mock.patch.object(connection, "OPEN_SECONDS", 0.3),
            self.assertRaisesRegex(reeve.PluginError, "does not answer"),
        ):
            await self.start(self.configuration(bridge))
        await bridge.close()
        with self.assertRaisesRegex(reeve.PluginError, "does not answer"):
            await self.start(self.configuration(bridge))

    async def test_a_bridge_without_its_stream_is_not_taken_as_connected(self) -> None:
        bridge = await self.listen()
        bridge.has_stream = False

        with self.assertRaisesRegex(reeve.PluginError, "does not report its changes"):
            await self.start(self.configuration(bridge))

    async def test_the_stream_stays_open_while_nothing_changes(self) -> None:
        bridge = await self.listen()
        with mock.patch.multiple(events, KEEPALIVE_INTERVAL=0.05, CONNECTION_TIMEOUT=0.5):
            await self.start(self.configuration(bridge))
            await asyncio.sleep(1.5)

        self.assertFalse(self.log.stream_ended.is_set())
        self.assertEqual(bridge.streams, 1)
        self.assertEqual(bridge.commands, [])

    async def test_the_simulator_ends_the_stream_of_a_client_that_left(self) -> None:
        bridge = await self.listen()
        instance = await self.start(self.configuration(bridge))
        before = bridge.streams

        await instance.stop()

        async with asyncio.timeout(5):
            await bridge.stream_ended.wait()
        self.assertEqual((before, bridge.streams), (1, 0))

    async def test_devices_come_and_go(self) -> None:
        bridge = await self.listen()
        await self.start(self.configuration(bridge))

        bridge.add(*device("New", light()))
        await self.reeve.until(lambda: "new/light/1" in self.reeve.states)
        bridge.remove("desk", DESK)
        await self.reeve.until(lambda: not self.reeve.online[DESK])


class CommandTests(MainTests):
    async def test_many_commands_at_once_go_one_after_another(self) -> None:
        bridge = await self.listen()
        instance = await self.start(self.configuration(bridge))

        await asyncio.gather(*(instance.command(LAMP, {"light.brightness": level}) for level in range(1, 13)))

        self.assertEqual(len(bridge.commands), 12)
        self.assertGreaterEqual(bridge.times[-1] - bridge.times[0], 11 * 0.1 - 0.05)
        await self.reeve.until(lambda: self.reeve.states[LAMP]["brightness"] == 12)

    async def test_a_command_the_bridge_has_no_time_for_is_repeated(self) -> None:
        bridge = await self.listen()
        instance = await self.start(self.configuration(bridge))
        bridge.refusals = 2

        await instance.command(LAMP, ON)

        self.assertEqual((bridge.refusals, len(bridge.commands)), (0, 1))
