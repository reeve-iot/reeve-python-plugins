import json
from typing import Any
from unittest.mock import patch

import reeve
from roborock.data import UserData
from roborock.exceptions import RoborockException

from cases import RoborockTests
from connection import DAILY_REQUESTS, DAY_SECONDS, HOME_INTERVAL_SECONDS, UNANSWERED_REQUESTS
from main import SIGN_IN, SIGN_IN_REFUSED
from simulator import CODE, EMAIL, Unreached, Vacuum

ID = "3f2b8f0e-5d0c-4a55-9d53-5a8f2a6c1c11"
TURN = 30
STORAGE_AWAY = reeve.HostError("The storage is away.", "STORAGE_UNAVAILABLE")


class SetupTests(RoborockTests):
    async def submit(self, step: str, answers: dict[str, Any], prior: dict[str, Any] | None = None) -> Any:
        request = {"flowId": "f1", "userId": ID, "stepId": step, "answers": answers, "priorStepAnswers": prior or {}}
        answer = await self.reeve.call("config_flow.submit", request)
        if answer["kind"] != "Finish":
            self.said.append(answer)
        return answer

    async def test_a_code_from_an_e_mail_signs_in(self) -> None:
        cloud = await self.listen(Vacuum())
        first = await self.reeve.call("config_flow.start")
        self.assertEqual([field["name"] for field in first["fields"]], ["username", "region"])

        account = {"username": f" {EMAIL} ", "region": "auto"}
        second = (await self.submit("account", account))["step"]
        self.assertEqual(second["id"], "code")
        server = next(field["defaultValue"] for field in second["fields"] if field["name"] == "server")
        self.assertEqual((server, cloud.sent[0][0]), (cloud.url, EMAIL))

        done = await self.submit("code", {"code": CODE, "server": server}, {"account": account})
        self.assertEqual(done["kind"], "Finish")
        configuration = done["finalConfig"]
        self.assertEqual((configuration["username"], configuration["baseUrl"]), (EMAIL, cloud.url))
        self.assertEqual(UserData.from_dict(json.loads(configuration["userData"])), UserData.from_dict(cloud.user_data))

        await self.reeve.create(**configuration).start()
        self.assertTrue(self.reeve.online["vacuum"])

    async def test_a_region_that_was_chosen_is_asked(self) -> None:
        cloud = await self.listen()
        with patch("main.SERVERS", {"eu": cloud.url}), patch("roborock.web_api._base.BASE_URLS", []):
            answer = await self.submit("account", {"username": EMAIL, "region": "eu"})

        self.assertEqual(answer["kind"], "Next")

    async def test_what_roborock_refuses_is_explained(self) -> None:
        cloud = await self.listen()
        account = {"username": EMAIL, "region": "auto"}

        answer = await self.submit("account", account | {"username": "stranger@example.com"})
        self.assertIn("knows no account", answer["message"])
        for code, reason in {2008: "knows no account", 9002: "asked too often", 500: "refused the request"}.items():
            with self.subTest(code=code):
                cloud.send_code_answer = code
                with patch.object(cloud, "sent", []):
                    self.assertIn(reason, (await self.submit_afresh("account", account))["message"])
        for code, reason in {2018: "code is wrong", 3009: "accept the user agreement", 3039: "no account"}.items():
            with self.subTest(code=code):
                cloud.login_answer = code
                answers = {"code": CODE, "server": cloud.url}
                self.assertIn(reason, (await self.submit("code", answers, {"account": account}))["message"])

    async def submit_afresh(self, step: str, answers: dict[str, Any]) -> Any:
        """With the limits of the library as they are in a new process."""
        with self.clouds[-1].reached():
            return await self.submit(step, answers)

    async def test_a_cloud_that_is_away_or_odd_is_named_without_the_address(self) -> None:
        cloud = await self.listen()
        account = {"username": EMAIL, "region": "auto"}

        cloud.is_down = True
        self.assertEqual((await self.submit("account", account))["message"], "The cloud of Roborock does not answer.")
        cloud.is_down, cloud.does_garble = False, True
        self.assertIn("does not understand", (await self.submit("account", account))["message"])
        self.assertNotIn(EMAIL, "\n".join(line for line in self.log.lines if not line.startswith("aiohttp.access")))

    async def test_a_sign_in_that_cannot_be_read_does_not_start(self) -> None:
        for data in ("", "{}", "null", "nonsense"):
            with self.subTest(data=data), self.assertRaisesRegex(reeve.PluginError, "sign in again"):
                await self.reeve.create(
                    username=EMAIL, baseUrl="https://euiot.roborock.com", userData=data or None
                ).start()


class ServerTests(RoborockTests):
    WRONG = (
        "http://euiot.roborock.com",
        "https://roborock.com",
        "https://euiot.roborock.com.example.org",
        "https://euiot.roborock.com@example.org",
        "https://user:word@euiot.roborock.com",
        "https://example.org/euiot.roborock.com",
        "https://example.org#.roborock.com",
        "https://example.org?.roborock.com",
        "https://example.org\\.roborock.com",
        "https://a.b.roborock.com",
        "https://euiot.roborock.com.",
        "https://euiotroborock.com",
        "https://euiot.roborock.com\n",
        "https://euiot.roboroc\u212a.com",
        "https://192.0.2.1",
        "",
    )

    async def test_nothing_is_sent_to_a_server_that_is_not_one_of_roborock(self) -> None:
        cloud = await self.listen(Vacuum())
        for url in self.WRONG:
            with self.subTest(url=url), self.assertRaisesRegex(reeve.PluginError, "not one of Roborock"):
                await self.reeve.create(**cloud.configuration | {"baseUrl": url or "-"}).start()
            for key, wrong in (("a", url), ("m", url.replace("https", "ssl") + ":8883")):
                data = json.loads(cloud.configuration["userData"])
                data["rriot"]["r"][key] = wrong
                configuration = cloud.configuration | {"userData": json.dumps(data)}
                with self.subTest(key=key, url=url), self.assertRaisesRegex(reeve.PluginError, "not one of Roborock"):
                    await self.reeve.create(**configuration).start()
        for broker in ("tcp://mqtt-eu-2.roborock.com:8883", "ssl://mqtt-eu-2.roborock.com", None):
            data = json.loads(cloud.configuration["userData"])
            data["rriot"]["r"]["m"] = broker
            with self.subTest(broker=broker), self.assertRaisesRegex(reeve.PluginError, "not one of Roborock"):
                await self.reeve.create(**cloud.configuration | {"userData": json.dumps(data)}).start()
        self.assertEqual(cloud.proxy.asked, [])

    async def test_upper_case_is_the_same_server(self) -> None:
        cloud = await self.listen(Vacuum())
        await self.reeve.create(**cloud.configuration | {"baseUrl": "https://EUIOT.Roborock.com/"}).start()
        self.assertTrue(self.reeve.online["vacuum"])

    async def test_the_answers_of_a_sign_in_are_checked_too(self) -> None:
        cloud = await self.listen()
        account = {"username": EMAIL, "region": "auto"}
        flow = {"flowId": "f1", "userId": ID, "stepId": "code", "priorStepAnswers": {"account": account}}
        asked = await self.reeve.call(
            "config_flow.submit", flow | {"answers": {"code": CODE, "server": "https://example.org"}}
        )
        cloud.url = "https://example.org"
        found = await self.reeve.call(
            "config_flow.submit", flow | {"stepId": "account", "answers": account, "priorStepAnswers": {}}
        )

        for answer in (asked, found):
            self.assertEqual(answer["kind"], "Retry")
            self.assertIn("not one of Roborock", answer["message"])
        self.assertEqual((cloud.sent, set(cloud.proxy.asked)), ([], {"euiot.roborock.com:443"}))


class RequestTests(RoborockTests):
    async def test_restarts_do_not_ask_for_the_devices_again(self) -> None:
        cloud, instance = await self.start(Vacuum())
        for _ in range(6):
            await instance.stop()
            with cloud.forget_requests():
                instance = await self.start_instance(cloud)
            self.assertTrue(self.reeve.online["vacuum"])

        self.assertEqual(cloud.home_requests, 1)

    async def test_a_restart_after_a_while_finds_new_devices(self) -> None:
        cloud, instance = await self.start(Vacuum())
        cloud.robots["second"] = Vacuum("second", "Marvin")

        for seconds, known in {HOME_INTERVAL_SECONDS - 1: {"vacuum"}, 1: {"vacuum", "second"}}.items():
            cloud.now += seconds
            await instance.stop()
            with cloud.forget_requests():
                instance = await self.start_instance(cloud)
            self.assertEqual(self.reeve.devices.keys(), known)
        self.assertEqual(cloud.home_requests, 2)

    async def test_a_new_device_that_has_to_wait_for_the_next_day_is_told_and_comes_by_itself(self) -> None:
        cloud, instance = await self.start(Vacuum())
        await instance.stop()
        cloud.robots["second"] = Vacuum("second", "Marvin")
        cloud.now += HOME_INTERVAL_SECONDS
        self.store(requests=[cloud.now - 1000] * DAILY_REQUESTS)

        instance = await self.start_instance(cloud)
        self.assertEqual((cloud.home_requests, self.reeve.devices.keys()), (1, {"vacuum"}))
        health = await self.health(instance)
        self.assertEqual(health["status"], "Degraded")
        self.assertIn("40 times in a day", health["message"])
        self.assertIn("New devices", health["message"])
        self.assertEqual(len([line for line in self.log.lines if "40 times in a day" in line]), 1)
        await self.reeve.advance(10 * TURN)
        self.assertEqual(cloud.home_requests, 1)

        cloud.now += DAY_SECONDS - 1000
        with cloud.forget_requests():
            await self.reeve.advance(4 * TURN)

        self.assertEqual((cloud.home_requests, self.reeve.devices.keys()), (2, {"vacuum", "second"}))
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_a_clock_that_goes_back_does_not_reset_the_limits(self) -> None:
        cloud, instance = await self.start(Vacuum())
        await instance.stop()
        cloud.now -= 60
        with cloud.forget_requests():
            instance = await self.start_instance(cloud)
        self.assertEqual(cloud.home_requests, 1)
        await instance.stop()

        self.store(requests=[cloud.now] * DAILY_REQUESTS)
        cloud.now -= 5 * HOME_INTERVAL_SECONDS
        with cloud.forget_requests():
            instance = await self.start_instance(cloud)
        self.assertEqual(cloud.home_requests, 1)
        self.assertIn("40 times in a day", (await self.health(instance))["message"])

    async def test_the_known_devices_work_without_the_cloud(self) -> None:
        cloud, instance = await self.start(Vacuum())
        await instance.stop()
        cloud.now += HOME_INTERVAL_SECONDS
        cloud.is_down = True

        with cloud.forget_requests():
            instance = await self.start_instance(cloud)

        self.assertTrue(self.reeve.online["vacuum"])
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_a_cloud_that_is_away_at_the_first_start_is_asked_again_later(self) -> None:
        cloud = await self.listen(Vacuum())
        cloud.does_garble = True
        instance = await self.start_instance(cloud)
        self.assertEqual((await self.health(instance))["status"], "Degraded")
        cloud.does_garble = False

        await self.reeve.advance(4 * TURN)
        await instance.stop()
        instance = await self.start_instance(cloud)
        self.assertEqual((cloud.home_requests, dict(self.reeve.devices)), (0, {}))
        self.assertIn("does not understand. The plugin asks again 40 minutes", (await self.health(instance))["message"])

        cloud.now += HOME_INTERVAL_SECONDS
        with cloud.forget_requests():
            await self.reeve.advance(TURN)
        self.assertEqual(cloud.home_requests, 1)
        self.assertTrue(self.reeve.online["vacuum"])
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_a_storage_that_cannot_be_written_does_not_lift_the_limit(self) -> None:
        self.reeve.answer("storage.put", STORAGE_AWAY)
        cloud = await self.listen(Vacuum())
        for _ in range(4):
            with cloud.forget_requests():
                instance = await self.start_instance(cloud)
            await self.reeve.advance(4 * TURN)
            self.assertIn("cannot store", (await self.health(instance))["message"])
            await instance.stop()
        self.assertEqual((cloud.home_requests, dict(self.reeve.devices)), (0, {}))

        with cloud.forget_requests():
            instance = await self.start_instance(cloud)
            await self.reeve.advance(DAILY_REQUESTS * TURN)
            self.reeve.answer("storage.put", self._put)
            await self.reeve.advance(TURN)
        self.assertEqual(cloud.home_requests, 1)
        self.assertTrue(self.reeve.online["vacuum"])
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_the_record_of_an_earlier_version_with_keys_of_devices_is_removed(self) -> None:
        self.storage["account"] = "keys"
        cloud, instance = await self.start(Vacuum())
        self.assertEqual(list(self.storage), ["devices"])
        await instance.stop()

        self.reeve.answer("storage.delete", STORAGE_AWAY)
        with cloud.forget_requests():
            await self.start_instance(cloud)
        self.assertTrue(self.reeve.online["vacuum"])

    async def test_the_known_devices_work_with_a_storage_that_cannot_be_written(self) -> None:
        cloud, instance = await self.start(Vacuum())
        await instance.stop()
        cloud.now += HOME_INTERVAL_SECONDS
        self.reeve.answer("storage.put", STORAGE_AWAY)

        for _ in range(4):
            with cloud.forget_requests():
                instance = await self.start_instance(cloud)
            self.assertTrue(self.reeve.online["vacuum"])
            self.assertEqual(await self.health(instance), {"status": "Healthy"})
            await instance.stop()
        self.assertEqual(cloud.home_requests, 1)

    async def test_a_storage_that_fails_after_the_question_leaves_the_limit(self) -> None:
        cloud = await self.listen(Vacuum())
        for _ in range(8):
            written: list[Any] = []

            def put(request: Any, written: list[Any] = written) -> None:
                if written:
                    raise STORAGE_AWAY
                written.append(request)
                self._put(request)

            self.reeve.answer("storage.put", put)
            with cloud.forget_requests():
                instance = await self.start_instance(cloud)
            await self.reeve.advance(4 * TURN)
            await instance.stop()
        self.assertEqual(cloud.home_requests, UNANSWERED_REQUESTS)
        lines = [line for line in self.log.lines if "could not be stored" in line]
        self.assertLessEqual(len(lines), 8)

    async def test_an_odd_answer_does_not_bring_secrets_into_the_log(self) -> None:
        """What is in the log is looked at after every test."""
        for oddity in ("does_mislabel", "has_odd_device"):
            with self.subTest(oddity=oddity):
                self.storage.clear()
                cloud = await self.listen(Vacuum())
                setattr(cloud, oddity, True)
                await self.start_instance(cloud)
                self.assertEqual((cloud.home_requests, dict(self.reeve.devices)), (1, {}))

    async def test_what_another_account_left_is_not_used(self) -> None:
        cloud, instance = await self.start(Vacuum())
        await instance.stop()
        data = json.loads(cloud.configuration["userData"]) | {"rruid": "another"}

        with cloud.forget_requests():
            await self.reeve.create(**cloud.configuration | {"userData": json.dumps(data)}).start()

        self.assertEqual(cloud.home_requests, 2)


class SignInTests(RoborockTests):
    async def repair(self, instance: Any, step: str, answers: dict[str, Any]) -> Any:
        request = {"repairFlowId": SIGN_IN, "flowId": "f1", "userId": ID, "pluginInstanceId": ID, "issueId": ID}
        request |= {"stepId": step, "answers": answers, "priorStepAnswers": {}}
        return await instance.call("repair_flow.submit", request)

    async def test_a_refused_sign_in_is_repaired_with_a_new_code(self) -> None:
        cloud = await self.listen(Vacuum())
        old = cloud.configuration
        cloud.accepted = "a-newer-token"
        instance = self.reeve.create(**old)
        await instance.start()

        [issue] = self.reeve.asked("issue.raise")
        self.assertEqual((issue["code"], issue["repairFlowId"]), (SIGN_IN_REFUSED, SIGN_IN))
        self.assertEqual((await self.health(instance))["status"], "Degraded")
        self.assertEqual(self.reeve.asked("issue.clear"), [])

        cloud.token = "a-newer-token"
        self.reeve.answer("settings.config.get", {"config": old})
        step = (await self.repair(instance, "send", {}))["step"]
        self.assertEqual((step["id"], cloud.sent[-1][0]), ("code", EMAIL))
        with cloud.forget_requests():
            done = await self.repair(instance, "code", {"code": CODE, "server": cloud.url})

        self.assertEqual(done["kind"], "Finish")
        [saved] = self.reeve.asked("settings.config.save")
        self.assertEqual(saved["config"], cloud.configuration)
        self.assertEqual(saved["sensitiveFieldNames"], ["userData"])
        self.assertTrue(self.reeve.online["vacuum"])
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_a_broker_that_refuses_the_sign_in_raises_the_issue(self) -> None:
        cloud, instance = await self.start(Unreached("far"))

        await self.reeve.until(lambda: self.reeve.asked("issue.raise"))
        self.assertGreaterEqual(cloud.broker.sign_ins, 1)
        self.assertIn("does not accept the sign-in", (await self.health(instance))["message"])

    async def test_an_accepted_sign_in_takes_an_old_issue_back(self) -> None:
        await self.start(Vacuum())

        self.assertEqual(self.reeve.asked("issue.clear"), [{"code": SIGN_IN_REFUSED}])


class ConnectionTests(RoborockTests):
    async def test_an_instance_can_be_asked_before_it_starts(self) -> None:
        cloud = await self.listen(Vacuum())
        instance = self.reeve.create(**cloud.configuration)

        self.assertEqual(await self.health(instance), {"status": "Unknown"})
        with self.assertRaisesRegex(reeve.PluginError, "There is no device 'vacuum'"):
            await self.write(instance, "vacuum", mopRoute="deep")

    async def test_a_vacuum_that_answers_later_is_added(self) -> None:
        robot = Vacuum()
        robot.fail(RoborockException("switched off"))
        cloud = await self.listen(robot, Vacuum("second", "Marvin"))
        with (
            patch("roborock.devices.device.MIN_BACKOFF_INTERVAL", _Moment()),
            patch("roborock.devices.device.MAX_BACKOFF_INTERVAL", _Moment()),
        ):
            instance = await self.start_instance(cloud)
            self.assertEqual(self.reeve.devices.keys(), {"second"})
            self.assertIn({"sourceId": "vacuum", "online": False}, self.reeve.asked("device.availability"))
            self.assertIn("Robbie", (await self.health(instance))["message"])

            robot.recover()
            await self.reeve.until(lambda: self.reeve.online.get("vacuum"))
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_a_stop_closes_the_connections(self) -> None:
        robot = Vacuum()
        _, instance = await self.start(robot)

        await instance.stop()

        assert robot.local_channel is not None
        robot.local_channel.close.assert_called()
        self.assertEqual((robot.local_channel.subscribers, robot.mqtt_channel.subscribers), ([], []))

    async def test_a_model_that_is_not_supported_is_named_in_the_log(self) -> None:
        robot = Unreached("other")
        robot.device_info.pv, robot.device_info.name = "B01", "Other"
        robot.product.model = "roborock.vacuum.xy01"
        _, instance = await self.start(Vacuum(), robot)

        self.assertEqual(list(self.reeve.devices), ["vacuum"])
        self.assertIn("main: Other is a roborock.vacuum.xy01, which the plugin does not support.", self.log.lines)
        self.assertEqual((await self.health(instance))["status"], "Healthy")


class _Moment:
    """A pause between two tries that takes no time and does not grow."""

    def total_seconds(self) -> float:
        return 0

    def __mul__(self, _: float) -> _Moment:
        return self

    def __lt__(self, _: object) -> bool:
        return True
