import json
import logging
import unittest
from collections.abc import Mapping
from typing import Any

import reeve
from reeve.testing import Harness, Instance

import simulator
from authority import Authority
from main import PAIR_AGAIN, HomeWizard

SERIAL = "5c2faf000001"
ID = "3f2b8f0e-5d0c-4a55-9d53-5a8f2a6c1c11"
REDACTED = "***REDACTED***"
MEASUREMENT = {"energy_import_kwh": 1, "power_w": 90}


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
        self.reeve = await self.enterAsyncContext(Harness(HomeWizard, "reeve-plugin.json"))
        root, self.log = logging.getLogger(), Log()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.NOTSET)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, self.log)

    async def listen(self, *, has_v2: bool = True, **options: Any) -> simulator.Device:
        product = simulator.P1Meter(MEASUREMENT, has_v2=has_v2, **options)
        await product.listen()
        self.addAsyncCleanup(product.close)
        return product

    async def start(self, token: str | None = None) -> Instance:
        instance = self.reeve.create(host="127.0.0.1", token=token)
        await instance.start()
        return instance

    async def submit(
        self, step: str, answers: Mapping[str, Any] | None = None, *, before: Mapping[str, Any] | None = None
    ) -> Any:
        return await self.reeve.call(
            "config_flow.submit",
            {
                "flowId": "Kq3x-Zw81",
                "userId": ID,
                "stepId": step,
                "answers": answers or {},
                "priorStepAnswers": before or {},
            },
        )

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

    def assert_is_secret(self, token: str) -> None:
        self.assertNotIn(token, "\n".join(self.log.lines))
        self.assertNotIn(token, json.dumps(self.reeve.asked("issue.raise")))
        self.assertNotIn(token, json.dumps([self.reeve.devices, self.reeve.states]))


class ConfigFlowTests(MainTests):
    async def test_the_button_gives_the_token_the_plugin_starts_with(self) -> None:
        product = await self.listen()
        address = {"host": "127.0.0.1"}

        form = await self.reeve.call("config_flow.start")
        button = await self.submit(form["id"], address)
        waiting = await self.submit("button", before={form["id"]: address})
        product.is_button_pressed = True
        done = await self.submit("button", before={form["id"]: address})

        self.assertEqual([field["name"] for field in form["fields"]], ["host"])
        self.assertEqual((button["kind"], button["step"]["mode"]), ("Next", "Polling"))
        self.assertTrue(button["step"]["allowBack"])
        self.assertEqual(button["step"]["pollIntervalMs"], 2000)
        self.assertIn("Press the button", button["step"]["description"])
        self.assertEqual(waiting, button)
        self.assertEqual(list(product.tokens), ["local/reeve#Kq3x-Z"])
        [token] = product.tokens.values()
        self.assertEqual(done, {"kind": "Finish", "finalConfig": address | {"token": token}})
        await self.start(token)
        self.assertEqual(self.reeve.states[SERIAL]["power"], 90)
        self.assert_is_secret(token)

    async def test_a_device_with_api_v1_only_needs_no_token(self) -> None:
        await self.listen(has_v2=False)

        done = await self.submit("device", {"host": "127.0.0.1"})

        self.assertEqual(done, {"kind": "Finish", "finalConfig": {"host": "127.0.0.1"}})

    async def test_api_v1_that_is_off_can_be_turned_on_and_tried_again(self) -> None:
        product = await self.listen(has_v2=False)
        product.is_v1_on = False

        answer = await self.submit("device", {"host": "127.0.0.1"})

        self.assertEqual(answer["kind"], "Retry")
        self.assertIn("HomeWizard Energy app", answer["message"])

    async def test_nothing_at_the_address_is_said(self) -> None:
        answer = await self.submit("device", {"host": "127.0.0.1"})

        self.assertEqual(answer, {"kind": "Retry", "message": "The HomeWizard device at 127.0.0.1 does not answer."})

    async def test_a_device_of_another_maker_is_refused(self) -> None:
        product = await self.listen(has_v2=False)
        product.product_type = "toaster"

        answer = await self.submit("device", {"host": "127.0.0.1"})

        self.assertEqual(answer["kind"], "Retry")
        self.assertIn("does not answer like a HomeWizard device", answer["message"])

    async def test_a_device_that_goes_away_while_it_waits_for_the_button_is_said(self) -> None:
        product = await self.listen()
        await product.close()

        answer = await self.submit("button", before={"device": {"host": "127.0.0.1"}})

        self.assertEqual((answer["kind"], answer["step"]["id"]), ("Next", "button"))
        self.assertIn("does not answer", answer["step"]["description"])

    async def test_a_device_that_was_added_with_api_v1_is_paired_when_it_has_v2(self) -> None:
        await self.listen()

        step = await self.submit(
            "device", {"host": "127.0.0.1"}, before={"__options_flow_prior__": {"host": "127.0.0.1"}}
        )

        self.assertEqual((step["kind"], step["step"]["id"]), ("Next", "button"))

    async def test_a_new_address_keeps_the_token(self) -> None:
        await self.listen()
        before = {"__options_flow_prior__": {"host": "192.0.2.1", "token": REDACTED}}

        done = await self.submit("device", {"host": "127.0.0.1"}, before=before)

        self.assertEqual(done["finalConfig"], {"host": "127.0.0.1", "token": REDACTED})


class TokenTests(MainTests):
    async def test_a_token_that_stops_working_is_replaced_by_the_repair(self) -> None:
        product = await self.listen()
        old = product.token()
        instance = await self.start(old)
        self.reeve.answer("settings.config.get", {"config": {"host": "127.0.0.1", "token": old, "other": "kept"}})
        product.tokens.clear()

        await self.reeve.advance(10)
        health = await instance.call("health.get")
        away = self.reeve.online[SERIAL]
        step = await instance.call("repair_flow.start", {"repairFlowId": PAIR_AGAIN})
        waiting = await self.repair(instance)
        product.is_button_pressed = True
        done = await self.repair(instance)

        self.assertFalse(away)
        self.assertEqual(health["status"], "Degraded")
        [issue] = self.reeve.asked("issue.raise")
        self.assertEqual((issue["code"], issue["repairFlowId"]), ("TOKEN_REFUSED", PAIR_AGAIN))
        self.assertEqual((step["mode"], step["allowBack"], waiting), ("Polling", False, {"kind": "Next", "step": step}))
        self.assertEqual(done["kind"], "Finish")
        [new] = product.tokens.values()
        [saved] = self.reeve.asked("settings.config.save")
        self.assertEqual(
            saved,
            {
                "instanceId": ID,
                "config": {"host": "127.0.0.1", "token": new, "other": "kept"},
                "sensitiveFieldNames": ["token"],
            },
        )
        self.assertTrue(self.reeve.online[SERIAL])
        self.assertEqual((await instance.call("health.get"))["status"], "Healthy")
        self.assertEqual(self.reeve.asked("issue.clear")[-1], {"code": "TOKEN_REFUSED"})
        for token in (old, new):
            self.assert_is_secret(token)
            self.assertNotIn(token, json.dumps(health))

    async def test_a_wrong_token_fails_the_start_and_can_be_repaired(self) -> None:
        product = await self.listen()
        self.reeve.answer("settings.config.get", {"config": {"host": "127.0.0.1", "token": "wrong"}})

        with self.assertRaisesRegex(reeve.PluginError, "does not accept its token") as failed:
            await self.start("WRONG-TOKEN")
        product.is_button_pressed = True
        done = await self.repair(None)

        self.assertNotIn("WRONG-TOKEN", str(failed.exception))
        self.assertEqual(self.reeve.asked("issue.raise")[0]["repairFlowId"], PAIR_AGAIN)
        self.assertEqual(done["kind"], "Finish")
        [token] = product.tokens.values()
        self.assertEqual(self.reeve.asked("settings.config.save")[0]["config"]["token"], token)
        await self.start(token)
        self.assert_is_secret(token)
        self.assert_is_secret("WRONG-TOKEN")


class CertificateTests(MainTests):
    async def test_a_certificate_of_another_authority_is_refused(self) -> None:
        product = await self.listen(authority=Authority())
        product.is_button_pressed = True
        product.is_v1_on = False

        with self.assertRaisesRegex(reeve.PluginError, "has no certificate of HomeWizard"):
            await self.start(product.token())
        looked = await self.submit("device", {"host": "127.0.0.1"})
        pressed = await self.submit("button", before={"device": {"host": "127.0.0.1"}})

        self.assertEqual(looked["kind"], "Retry")
        self.assertIn("has no certificate of HomeWizard", pressed["step"]["description"])
        self.assertEqual(list(product.tokens), ["local/before"])


class ConnectionTests(MainTests):
    async def test_a_change_at_the_device_is_reported_after_five_seconds(self) -> None:
        product = await self.listen()
        await self.start(product.token())
        product.measurement = MEASUREMENT | {"power_w": 120}

        await self.reeve.advance(5)

        self.assertEqual(self.reeve.states[SERIAL]["power"], 120)

    async def test_a_device_that_is_away_is_offline_until_it_returns(self) -> None:
        for has_v2 in (False, True):
            with self.subTest(has_v2=has_v2):
                product = await self.listen(has_v2=has_v2)
                instance = await self.start(product.token() if has_v2 else None)
                await product.close()

                await self.reeve.advance(5)
                away, health = self.reeve.online[SERIAL], await instance.call("health.get")
                await product.listen()
                await self.reeve.advance(5)

                self.assertFalse(away)
                self.assertEqual(
                    health,
                    {"status": "Degraded", "message": "The HomeWizard device at 127.0.0.1 does not answer."},
                )
                self.assertTrue(self.reeve.online[SERIAL])
                self.assertEqual((await instance.call("health.get"))["status"], "Healthy")
                self.assertEqual(self.reeve.asked("issue.raise"), [])
                await instance.stop()
                await product.close()

    async def test_api_v1_that_is_turned_off_is_said(self) -> None:
        product = await self.listen(has_v2=False)
        instance = await self.start()
        product.is_v1_on = False

        await self.reeve.advance(5)

        self.assertIn("The local API", (await instance.call("health.get"))["message"])
        self.assertEqual(self.reeve.asked("issue.raise"), [])
