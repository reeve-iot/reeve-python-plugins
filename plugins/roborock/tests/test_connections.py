"""The plugin with the real connections of the library: HTTP, MQTT and the port of a vacuum in the home network."""

import asyncio
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import reeve
from reeve.testing import Instance
from roborock.data import HomeDataRoom, UserData
from roborock.exceptions import RoborockException
from roborock.protocol import create_mqtt_params
from roborock.testing import DyadSimulator, Q10VacuumSimulator

import household
from cases import RoborockTests
from connection import (
    DAILY_REQUESTS,
    DAY_SECONDS,
    HOME_INTERVAL_SECONDS,
    LONGEST_RETRY_SECONDS,
    RETRY_SECONDS,
    UNANSWERED_REQUESTS,
    Store,
)
from internet import server_context
from main import SIGN_IN_REFUSED
from simulator import Q7, Cloud, ListeningVacuum, Vacuum, properties

TURN = 30
TROUBLES = {
    "no proxy": "gives the plugin no way",
    "away": "does not answer",
    "hangs": "cannot be reached through the proxy",
    "closes": "refused the connection",
    "login": "refused the connection",
    "not allowed": "does not let the plugin reach",
    "unreachable": "cannot be reached through the proxy",
}
LESS_AND_LESS, EACH_MINUTE = [1, 3, 7, 15, 25, 35], [1, 2, 3, 4, 5, 6]
"""The minutes after the start in which the plugin looks again for the cloud."""
LIBRARY = "/site-packages/roborock/"


async def reachable() -> None:
    """Nothing is in the way."""


def verb(word: str) -> dict[str, Any]:
    return {"kind": "Enum", "tokenValue": word}


def library_tasks() -> list[str]:
    """What the library still does in the background."""
    running: list[Any] = [task.get_coro() for task in asyncio.all_tasks()]
    return [work.__qualname__ for work in running if LIBRARY in work.cr_code.co_filename]


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(10):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0)


class Q10(Q10VacuumSimulator):
    is_off = False
    is_stubborn = False
    """Whether it tells its state and obeys no order."""

    async def _handle_publish(self, message: Any, channel: Any) -> None:
        if not self.is_stubborn or b'"102"' in message.payload:
            await super()._handle_publish(message, channel)


class ConnectionTests(RoborockTests):
    async def wired(self, *robots: Any) -> Cloud:
        for limit in ("rpc.b01_q7_channel", "rpc.a01_channel", "rpc.v1_channel"):
            self.enterContext(patch(f"roborock.devices.{limit}._TIMEOUT", 0.2))
        self.enterContext(patch("devices.ANSWER_SECONDS", 0.2))
        cloud = await self.listen(*robots)
        cloud.wire()
        for robot in robots:
            if isinstance(robot, ListeningVacuum):
                self.enterContext(patch("roborock.devices.transport.local_channel._PORT", robot.port))
                self.addAsyncCleanup(robot.hang_up)
        return cloud

    async def start_wired(self, *robots: Any) -> tuple[Cloud, Instance]:
        cloud = await self.wired(*robots)
        return cloud, await self.start_instance(cloud)

    async def give_up_start(self, cloud: Cloud, moment: Callable[[], object]) -> None:
        """Starts an instance and gives the start up like Reeve once the moment has come."""
        starting = asyncio.create_task(self.start_instance(cloud))
        await until(moment)
        starting.cancel()
        with suppress(asyncio.CancelledError):
            await starting

    def assert_quiet(self) -> None:
        self.assertEqual(library_tasks(), [])


class WholeTests(ConnectionTests):
    async def test_every_kind_of_device_works_over_its_real_connection(self) -> None:
        values: Any = {214: 60, 215: 120}
        vacuum, q7, q10 = ListeningVacuum(), Q7(), Q10("q10")
        cloud, instance = await self.start_wired(vacuum, q7, q10, DyadSimulator("dyad", status=values))

        self.assertEqual({name for name, is_on in self.reeve.online.items() if is_on}, {"vacuum", "q7", "q10", "dyad"})
        self.assertTrue(vacuum.is_connected)
        for name in ("vacuum", "q7", "q10"):
            with self.subTest(device=name):
                await instance.command(name, {"vacuum.command": verb("start")})
                self.assertEqual(self.reeve.states[name]["activity"], "cleaning")
        await self.write(instance, "q10", cleaningMode="mop")
        self.assertEqual(properties(self.reeve.states["q10"])["cleaningMode"], "mop")
        self.assertEqual((cloud.broker.sign_ins, cloud.home_requests), (1, 1))

        await instance.stop()
        self.assert_quiet()
        await until(lambda: not vacuum.is_connected and not cloud.broker.connections)


class StopTests(ConnectionTests):
    async def test_a_start_that_is_given_up_closes_the_connection_to_a_vacuum_that_was_still_asked(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        robot.was_asked.clear()
        robot.is_mute = True

        await self.give_up_start(cloud, robot.was_asked.is_set)

        self.assert_quiet()
        await until(lambda: not robot.is_connected and not cloud.broker.connections)

    async def test_a_start_that_is_given_up_closes_the_connection_to_a_vacuum_that_did_not_greet(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        robot.does_greet = False

        await self.give_up_start(cloud, robot.was_asked.is_set)

        self.assert_quiet()
        await until(lambda: not robot.is_connected and not cloud.broker.connections)

    async def test_a_closed_broker_is_not_signed_in_to_any_more(self) -> None:
        cloud = await self.wired()
        host = Mock(egress_proxy=AsyncMock(return_value=cloud.proxy.answer))
        broker = household.Broker(host, create_mqtt_params(UserData.from_dict(cloud.user_data).rriot), Mock())
        await broker.close()

        with self.assertRaises(RoborockException):
            await broker.publish("topic", b"")
        self.assertEqual(cloud.broker.sign_ins, 0)

    async def test_a_device_that_is_slow_does_not_make_the_start_too_long(self) -> None:
        robot = Q10("q10")
        cloud = await self.wired(robot)
        robot.is_off = True

        with patch("main.START_SECONDS", 0):
            await self.start_instance(cloud)

        self.assertIn("main: Not all devices answered during the start.", self.log.lines)
        self.assertFalse(self.reeve.online["q10"])

    async def test_a_stop_closes_the_connection_that_a_new_try_has_just_made(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        await (await self.start_instance(cloud)).stop()
        robot.is_mute = robot.is_off = True
        with (
            patch("roborock.devices.device.START_ATTEMPT_TIMEOUT", timedelta()),
            patch("roborock.devices.device.MIN_BACKOFF_INTERVAL", timedelta()),
        ):
            instance = await self.start_instance(cloud)
            self.assertIn("Robbie did not answer yet.", (await self.health(instance))["message"])
            connects = robot.connects
            await until(lambda: robot.connects > connects + 1 and robot.is_connected)
            await instance.stop()

        self.assert_quiet()
        await until(lambda: not robot.is_connected and not cloud.broker.connections)

    async def test_a_start_that_fails_closes_the_connections(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        self.reeve.answer("device.discovered", reeve.HostError("There is no room for more devices.", "LIMIT"))

        with self.assertRaises(reeve.PluginError):
            await self.start_instance(cloud)

        self.assertEqual(robot.connects, 1)
        self.assert_quiet()
        await until(lambda: not robot.is_connected and not cloud.broker.connections)
        self.assertEqual(self.reeve.asked("connection.release"), [{"resourceId": "account"}])


class SilenceTests(ConnectionTests):
    async def test_a_q10_that_is_off_is_offline_and_takes_no_command(self) -> None:
        robot = Q10("q10")
        cloud, instance = await self.start_wired(robot)
        self.assertTrue(self.reeve.online["q10"])

        robot.is_off = True
        with self.assertRaisesRegex(reeve.PluginError, "did not confirm the command"):
            await instance.command("q10", {"vacuum.command": verb("start")})
        with self.assertRaisesRegex(reeve.PluginError, "did not confirm the command"):
            await self.write(instance, "q10", cleaningMode="mop")
        await self.reeve.advance(4 * TURN)
        self.assertFalse(self.reeve.online["q10"])
        self.assertEqual(cloud.broker.connections, 1)

        robot.is_off = False
        await self.reeve.advance(2 * TURN)
        self.assertTrue(self.reeve.online["q10"])

    async def test_a_q10_that_says_something_by_itself_is_online(self) -> None:
        robot = Q10("q10")
        await self.start_wired(robot)
        robot.is_off = True
        await self.reeve.advance(4 * TURN)
        self.assertFalse(self.reeve.online["q10"])

        robot.push_dps({122: 41})
        await self.reeve.until(lambda: self.reeve.online["q10"])
        self.assertEqual(self.reeve.states["q10"]["batteryLevel"], 41)

    async def test_a_q10_that_does_not_do_what_it_is_told_fails_the_command(self) -> None:
        robot = Q10("q10")
        _, instance = await self.start_wired(robot)
        robot.is_stubborn = True

        for name in ("start", "pause", "return_to_base"):
            with self.subTest(verb=name), self.assertRaisesRegex(reeve.PluginError, "did not confirm"):
                if name == "return_to_base":
                    robot.status[121] = 5
                await instance.command("q10", {"vacuum.command": verb(name)})
        with self.assertRaisesRegex(reeve.PluginError, "did not confirm"):
            await instance.command("q10", {"vacuum.fanSpeed": {"kind": "OpenEnum", "textValue": "Max plus"}})
        await instance.command("q10", {"vacuum.command": verb("locate")})

    async def test_a_q7_that_is_off_is_offline_and_takes_no_command(self) -> None:
        robot: Any = Q7()
        _, instance = await self.start_wired(robot)

        robot.is_off = True
        with self.assertRaisesRegex(reeve.PluginError, "did not take the command"):
            await instance.command("q7", {"vacuum.command": verb("start")})
        await self.reeve.advance(4 * TURN)
        self.assertFalse(self.reeve.online["q7"])

    async def test_a_device_that_is_missed_is_named(self) -> None:
        robot: Any = Q7()
        _, instance = await self.start_wired(robot, Q10("q10"))
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

        robot.is_off = True
        await self.reeve.advance(6 * TURN)
        self.assertEqual(await self.health(instance), {"status": "Degraded", "message": "Seven does not answer."})
        self.assertEqual(self.log.lines.count("devices: Seven does not answer."), 1)
        robot.is_off = False
        await self.reeve.advance(2 * TURN)
        self.assertEqual(await self.health(instance), {"status": "Healthy"})


class RefusalTests(ConnectionTests):
    async def test_a_refused_sign_in_is_not_repeated_with_every_question(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot, Q7())
        instance = await self.start_instance(cloud)
        await instance.stop()
        cloud.broker.does_accept = False
        cloud.broker.sign_ins = 0
        with self.at() as clock:
            await self.start_instance(cloud)
            self.assertTrue(self.reeve.online["vacuum"])
            await self.reeve.until(lambda: self.reeve.asked("issue.raise"))

            await robot.hang_up()
            await until(lambda: not robot.is_connected)
            for _ in range(20):
                await self.reeve.advance(TURN)
            self.assertFalse(self.reeve.online["vacuum"])
            self.assertEqual(cloud.broker.sign_ins, 1)

            cloud.broker.does_accept = True
            clock.now = household.REFUSAL_PAUSE_SECONDS - 1
            await self.reeve.advance(2 * TURN)
            self.assertEqual(cloud.broker.sign_ins, 1)
            cleared = len(self.reeve.asked("issue.clear"))
            clock.now += 1
            await self.reeve.advance(4 * TURN)
            self.assertEqual(cloud.broker.sign_ins, 2)
            self.assertTrue(self.reeve.online["vacuum"])
            self.assertEqual(self.reeve.asked("issue.clear")[cleared:], [{"code": SIGN_IN_REFUSED}])

    @contextmanager
    def at(self) -> Generator[Any]:
        """The clock of the pause."""
        clock = SimpleNamespace(now=0.0)
        with patch.object(household, "time", SimpleNamespace(monotonic=lambda: clock.now)):
            yield clock


class FirstStartTests(ConnectionTests):
    async def test_the_devices_are_known_after_a_start_that_was_given_up(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        robot.is_mute = True
        await self.give_up_start(cloud, robot.was_asked.is_set)

        robot.is_mute = False
        with cloud.forget_requests():
            await self.start_instance(cloud)

        self.assertTrue(self.reeve.online["vacuum"])
        self.assertEqual(cloud.home_requests, 1)

    async def test_a_question_for_the_devices_that_was_given_up_is_asked_again(self) -> None:
        cloud = await self.wired(Q7())
        cloud.does_hang = True
        await self.give_up_start(cloud, lambda: cloud.home_requests)

        cloud.does_hang = False
        with cloud.forget_requests():
            await self.start_instance(cloud)

        self.assertTrue(self.reeve.online["q7"])

    async def test_a_question_that_is_given_up_every_time_ends(self) -> None:
        cloud = await self.wired(Q7())
        cloud.does_hang = True
        for number in range(1, UNANSWERED_REQUESTS + 1):
            with cloud.forget_requests():
                await self.give_up_start(cloud, lambda number=number: cloud.home_requests == number)

        cloud.does_hang = False
        with cloud.forget_requests():
            instance = await self.start_instance(cloud)
        self.assertEqual(cloud.home_requests, UNANSWERED_REQUESTS)
        self.assertIn("asks again 40 minutes after", (await self.health(instance))["message"])

        cloud.now += HOME_INTERVAL_SECONDS
        with cloud.forget_requests():
            await self.reeve.advance(TURN)
        self.assertTrue(self.reeve.online["q7"])

    async def test_no_more_questions_are_asked_in_a_day_than_the_library_allows_itself(self) -> None:
        cloud = await self.wired(Q7())
        cloud.does_hang = True
        first = cloud.now
        while cloud.home_requests < DAILY_REQUESTS:
            before = cloud.home_requests
            with cloud.forget_requests():
                await self.give_up_start(cloud, lambda before=before: cloud.home_requests > before)
            if cloud.home_requests % UNANSWERED_REQUESTS == 0:
                cloud.now += HOME_INTERVAL_SECONDS
        self.assertLess(cloud.now - first, 24 * 60 * 60)

        cloud.does_hang = False
        with cloud.forget_requests():
            instance = await self.start_instance(cloud)
        self.assertEqual(cloud.home_requests, DAILY_REQUESTS)
        self.assertIn("40 times in a day", (await self.health(instance))["message"])

        cloud.now = first + 24 * 60 * 60
        with cloud.forget_requests():
            await self.reeve.advance(TURN)
        self.assertTrue(self.reeve.online["q7"])
        self.assertEqual(cloud.home_requests, DAILY_REQUESTS + 1)


class CopyTests(ConnectionTests):
    async def test_a_second_copy_asks_nothing(self) -> None:
        cloud = await self.wired(Q7())
        self.reeve.answer("connection.acquire", {"held": False})

        with self.assertRaisesRegex(reeve.PluginError, "Another copy"):
            await self.start_instance(cloud)

        self.assertEqual((cloud.home_requests, cloud.broker.sign_ins), (0, 0))
        self.assertEqual(self.reeve.asked("connection.release"), [])

    async def test_a_copy_that_loses_the_account_lets_go_and_takes_it_back_later(self) -> None:
        cloud, instance = await self.start_wired(Q7())
        self.reeve.answer("connection.acquire", {"held": False})

        await instance.call("connection.lost", {"resourceId": "account"})
        self.assert_quiet()
        await until(lambda: not cloud.broker.connections)
        await self.reeve.advance(4 * TURN)
        self.assertFalse(self.reeve.online["q7"])
        self.assertIn("Another copy", (await self.health(instance))["message"])
        self.assertEqual(cloud.broker.sign_ins, 1)

        self.reeve.answer("connection.acquire", {"held": True})
        await self.reeve.advance(2 * TURN)
        self.assertTrue(self.reeve.online["q7"])
        self.assertEqual(cloud.home_requests, 1)

    async def test_a_copy_that_takes_the_account_back_goes_on_with_the_count_of_the_other(self) -> None:
        cloud, instance = await self.start_wired(Q7())
        self.reeve.answer("connection.acquire", {"held": False})
        await instance.call("connection.lost", {"resourceId": "account"})
        requests = [cloud.now - number for number in range(DAILY_REQUESTS - 1)]
        self.store(requests=requests)
        await self.reeve.advance(2 * TURN)
        self.assertEqual(self.stored()["requests"], requests)

        self.reeve.answer("storage.read.open", reeve.HostError("The storage is away.", "STORAGE_UNAVAILABLE"))
        self.reeve.answer("connection.acquire", {"held": True})
        await self.reeve.advance(2 * TURN)
        self.assertEqual(self.stored()["requests"], requests)
        self.reeve.answer("storage.read.open", self._read)
        cloud.now += HOME_INTERVAL_SECONDS
        with cloud.forget_requests():
            await self.reeve.advance(4 * TURN)

        self.assertTrue(self.reeve.online["q7"])
        self.assertEqual(self.stored()["requests"], [*requests, cloud.now])


class OddAnswerTests(ConnectionTests):
    async def test_a_vacuum_that_cannot_be_understood_is_tried_again_and_leaves_the_others_alone(self) -> None:
        robot = ListeningVacuum()
        robot.custom_handlers["get_network_info"] = Mock(return_value={"ssid": "home"})
        with patch("roborock.devices.device.MIN_BACKOFF_INTERVAL", timedelta()):
            _, instance = await self.start_wired(robot, Q7())
            self.assertEqual([name for name, is_on in self.reeve.online.items() if is_on], ["q7"])
            self.assertEqual((await self.health(instance))["message"], "Robbie did not answer yet.")

            del robot.custom_handlers["get_network_info"]
            await self.reeve.until(lambda: self.reeve.online.get("vacuum"))
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_a_state_that_cannot_be_told_takes_only_its_device_offline(self) -> None:
        robot = Q7()
        _, instance = await self.start_wired(robot, Q10("q10"))
        with patch("devices.Q7Vacuum.values", side_effect=TypeError("odd")):
            await self.reeve.advance(2 * TURN)
            self.assertEqual([name for name, is_on in self.reeve.online.items() if is_on], ["q10"])
            message = "Seven gave an answer that the plugin does not understand."
            self.assertEqual(await self.health(instance), {"status": "Degraded", "message": message})
        await self.reeve.advance(2 * TURN)
        self.assertTrue(self.reeve.online["q7"])

    async def test_odd_values_of_a_vacuum_leave_the_others_alone(self) -> None:
        answers: list[tuple[str, Any]] = [
            ("get_status", {"state": "nonsense"}),
            ("get_status", [{"battery": {}, "clean_time": "long", "state": 8}]),
            ("get_consumable", [{"main_brush_work_time": "long"}]),
            ("app_get_init_status", [{"new_feature_info": "none"}]),
            ("get_clean_summary", "nonsense"),
        ]
        for method, answer in answers:
            with self.subTest(method=method, answer=answer):
                self.storage.clear()
                robot = ListeningVacuum()
                robot.custom_handlers[method] = Mock(return_value=answer)
                _, instance = await self.start_wired(robot, Q7())
                await self.reeve.advance(4 * TURN)
                self.assertTrue(self.reeve.online["q7"])
                await instance.stop()
                self.assert_quiet()

    async def test_an_error_code_that_is_not_known_is_no_success(self) -> None:
        values: Any = {214: 60, 215: 120}
        robot = DyadSimulator("dyad", status=values)
        await self.start(robot)

        for code, text in {20001: "water_level_sensor_stuck", 4711: "unknown", 0: "none"}.items():
            with self.subTest(code=code):
                robot.push_dps({216: code})
                await self.reeve.until(lambda text=text: properties(self.reeve.states["dyad"])["error"] == text)


class RoomTests(ConnectionTests):
    async def test_a_room_without_a_name_is_not_asked_for_at_every_start(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        cloud.nameless = {18}

        for _ in range(8):
            with cloud.forget_requests():
                instance = await self.start_instance(cloud)
            self.assertEqual(
                self.reeve.devices["vacuum"]["selectedAreas"]["allowedValues"], ["Kitchen", "Living room", "Room 18"]
            )
            await instance.stop()

        self.assertEqual((cloud.home_requests, cloud.room_requests), (2, 1))

    async def test_names_of_rooms_that_two_vacuums_lack_are_asked_for_once(self) -> None:
        store = Store(Mock(storage_put=AsyncMock()), "account")

        async def answer() -> list[HomeDataRoom]:
            await asyncio.sleep(0)
            return [HomeDataRoom(4711, "Attic")]

        ask = AsyncMock(side_effect=answer)

        answers = await asyncio.gather(store.rooms("home", ask, reachable), store.rooms("home", ask, reachable))

        self.assertEqual([[room.name for room in rooms] for rooms in answers], [["Attic"], ["Attic"]])
        self.assertEqual(ask.await_count, 1)

    async def test_names_of_rooms_are_not_asked_for_when_that_cannot_be_stored(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        await (await self.start_instance(cloud)).stop()
        robot.custom_handlers["get_room_mapping"] = Mock(return_value=[[16, "2362048"], [19, "4711"]])
        self.reeve.answer("storage.put", reeve.HostError("The storage is away.", "STORAGE_UNAVAILABLE"))

        for _ in range(4):
            with cloud.forget_requests():
                instance = await self.start_instance(cloud)
            rooms = self.reeve.devices["vacuum"]["selectedAreas"]["allowedValues"]
            self.assertEqual(rooms, ["Kitchen", "Room 19"])
            await instance.stop()
        self.assertEqual(cloud.room_requests, 0)

    async def test_names_of_rooms_that_were_not_answered_are_asked_for_again(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        await (await self.start_instance(cloud)).stop()
        robot.custom_handlers["get_room_mapping"] = Mock(return_value=[[16, "2362048"], [19, "4711"]])
        cloud.does_hang = True
        with cloud.forget_requests():
            await self.give_up_start(cloud, lambda: cloud.home_requests == 2)

        cloud.does_hang = False
        with cloud.forget_requests():
            await self.start_instance(cloud)
        self.assertEqual(cloud.room_requests, 1)

    async def test_names_of_rooms_that_had_to_wait_for_the_next_day_are_asked_for_then(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        await (await self.start_instance(cloud)).stop()
        robot.custom_handlers["get_room_mapping"] = Mock(return_value=[[16, "2362048"], [19, "4711"]])
        cloud.now += HOME_INTERVAL_SECONDS
        first = cloud.now - 1000
        self.store(requests=[first] * (DAILY_REQUESTS - 1))
        with cloud.forget_requests():
            instance = await self.start_instance(cloud)
        self.assertEqual((cloud.home_requests, cloud.room_requests), (2, 0))
        self.assertIn("names of rooms", (await self.health(instance))["message"])

        cloud.now = first + DAY_SECONDS
        await self.reeve.advance(4 * TURN)

        self.assertEqual((cloud.home_requests, cloud.room_requests), (3, 1))
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_a_chosen_room_stays_chosen_when_the_names_come(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        await (await self.start_instance(cloud)).stop()
        robot.custom_handlers["get_room_mapping"] = Mock(return_value=[[16, "2362048"], [19, "4711"]])
        self.store(requests=[cloud.now - 1000] * DAILY_REQUESTS)
        instance = await self.start_instance(cloud)
        connects = robot.connects
        await instance.command("vacuum", {"vacuum.selectedAreas": ["Kitchen"]})

        cloud.now += DAY_SECONDS
        await self.reeve.advance(4 * TURN)
        self.assertEqual((cloud.room_requests, robot.connects), (1, connects))
        await instance.command("vacuum", {"vacuum.command": verb("start")})

        self.assertEqual(robot.commands[-1], ("app_segment_clean", [{"segments": [16]}]))

    async def test_names_that_are_known_are_not_missed_when_the_day_is_used_up(self) -> None:
        robots = [Vacuum(f"shared-{number}", f"Shared {number}") for number in range(3)]
        cloud = await self.listen(*robots)
        cloud.shared = {robot.duid for robot in robots}
        cloud.nameless = {18}
        await (await self.start_instance(cloud)).stop()
        cloud.now += HOME_INTERVAL_SECONDS
        first = cloud.now
        self.store(requests=[first - number * 2000 for number in range(DAILY_REQUESTS)])
        asked = cloud.shared_requests
        self.assertEqual(asked, 3)
        with cloud.forget_requests():
            instance = await self.start_instance(cloud)

        for _ in range(3 * 24):
            cloud.now += 60 * 60
            with cloud.forget_requests():
                await self.reeve.advance(2 * TURN)

        self.assertEqual((cloud.home_requests, cloud.shared_requests), (2, asked))
        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_questions_for_rooms_count_for_the_day_too(self) -> None:
        store = Store(Mock(storage_put=AsyncMock()), "account")
        ask = AsyncMock(return_value=[HomeDataRoom(4711, "Attic")])

        for number in range(DAILY_REQUESTS + 5):
            await store.rooms(f"place {number}", ask, reachable)

        self.assertEqual(ask.await_count, DAILY_REQUESTS)
        self.assertFalse(store.may_ask)


class EgressTests(ConnectionTests):
    async def test_the_cloud_is_reached_through_the_proxy_only(self) -> None:
        robot = ListeningVacuum()
        cloud, _ = await self.start_wired(robot, Q7())

        self.assertTrue(self.reeve.online["vacuum"] and self.reeve.online["q7"])
        servers = {"euiot.roborock.com:443", "api-eu.roborock.com:443", "mqtt-eu-2.roborock.com:8883"}
        self.assertEqual(set(cloud.proxy.asked), servers)
        self.assertGreater(robot.connects, 0)

    async def test_without_a_proxy_there_is_no_connection(self) -> None:
        cloud = await self.wired(Q7())
        self.reeve.answer("egress.proxy", reeve.HostError("There is no proxy.", "INVALID_OPERATION"))
        instance = await self.start_instance(cloud)

        self.assertIn("no way to the cloud of Roborock", (await self.health(instance))["message"])
        self.assertEqual((cloud.home_requests, cloud.broker.sign_ins, cloud.proxy.asked), (0, 0, []))

    async def test_a_broker_without_a_proxy_is_not_reached_either(self) -> None:
        cloud = await self.wired(Q7())
        await (await self.start_instance(cloud)).stop()
        cloud.broker.sign_ins = 0
        self.reeve.answer("egress.proxy", reeve.HostError("There is no proxy.", "INVALID_OPERATION"))
        with cloud.forget_requests():
            await self.start_instance(cloud)
        await self.reeve.advance(4 * TURN)

        self.assertEqual(cloud.broker.sign_ins, 0)
        self.assertIn("Reeve gives the plugin no way", "\n".join(self.log.lines))
        self.assertFalse(self.reeve.online["q7"])

    async def test_a_server_that_reeve_does_not_allow_is_named_so(self) -> None:
        cloud = await self.wired(Q7())
        cloud.proxy.refuses = True
        instance = await self.start_instance(cloud)
        self.assertIn("does not let the plugin reach", (await self.health(instance))["message"])

    @contextmanager
    def trouble(self, cloud: Cloud, kind: str) -> Generator[None]:
        """What can be wrong on the way, after which nothing has reached Roborock."""
        proxy = cloud.proxy
        match kind:
            case "no proxy":
                self.reeve.answer("egress.proxy", reeve.HostError("There is no proxy.", "INVALID_OPERATION"))
            case "away":
                self.reeve.answer("egress.proxy", proxy.answer | {"port": 1})
            case "not allowed":
                proxy.refuses = True
            case _:
                proxy.trouble = kind
        with patch("egress.KNOCK_SECONDS", 0.2):
            yield
        proxy.refuses, proxy.trouble = False, ""
        self.reeve.answer("egress.proxy", proxy.answer)

    async def test_a_question_that_never_left_does_not_count(self) -> None:
        for kind, reason in TROUBLES.items():
            with self.subTest(kind=kind):
                self.storage.clear()
                cloud = await self.wired(Q7())
                with self.trouble(cloud, kind):
                    instance = await self.start_instance(cloud)
                    message = (await self.health(instance))["message"]
                    self.assertIn(reason, message)
                    self.assertIn("tries again in a minute", message)
                    self.assertEqual((cloud.home_requests, self.stored()["requests"]), (0, []))
                    knocks = len(cloud.proxy.asked)
                    await self.reeve.advance(TURN)
                    self.assertEqual(len(cloud.proxy.asked), knocks)

                cloud.now += RETRY_SECONDS
                await self.reeve.advance(TURN)
                self.assertTrue(self.reeve.online["q7"])
                self.assertEqual(len(self.stored()["requests"]), 1)
                self.assertEqual(await self.health(instance), {"status": "Healthy"})
                await instance.stop()

    async def test_a_proxy_that_is_away_for_a_day_uses_up_nothing(self) -> None:
        cloud = await self.wired(Q7())
        with self.trouble(cloud, "unreachable"):
            instance = await self.start_instance(cloud)
            for number in range(100):
                cloud.now += 15 * 60
                if number % 4 == 0:
                    await instance.stop()
                    instance = await self.start_instance(cloud)
                before = len(cloud.proxy.asked)
                await self.reeve.advance(TURN)
                self.assertLessEqual(len(cloud.proxy.asked) - before, 1)
        self.assertEqual((cloud.home_requests, self.stored()["requests"]), (0, []))

        cloud.now += LONGEST_RETRY_SECONDS
        await self.reeve.advance(TURN)
        self.assertTrue(self.reeve.online["q7"])

    async def test_a_trouble_on_the_way_is_named_with_a_known_list_too(self) -> None:
        for kind, reason in TROUBLES.items():
            for is_due in (False, True):
                with self.subTest(kind=kind, is_due=is_due):
                    self.storage.clear()
                    cloud = await self.wired(Q7())
                    await (await self.start_instance(cloud)).stop()
                    requests = self.stored()["requests"]
                    if is_due:
                        cloud.now += HOME_INTERVAL_SECONDS
                        cloud.robots["q10"] = Q10("q10")
                    with self.trouble(cloud, kind), cloud.forget_requests():
                        instance = await self.start_instance(cloud)
                        if kind != "hangs" or is_due:
                            self.assertIn(reason, (await self.health(instance))["message"])
                        self.assertEqual(self.stored()["requests"], requests)
                    if is_due:
                        cloud.now += RETRY_SECONDS
                        with cloud.forget_requests():
                            await self.reeve.advance(TURN)
                        self.assertIn("q10", self.reeve.devices)
                        self.assertEqual(len(self.stored()["requests"]), len(requests) + 1)
                    await instance.stop()

    async def test_names_of_rooms_that_never_left_are_asked_for_again(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        await (await self.start_instance(cloud)).stop()
        requests = self.stored()["requests"]
        robot.custom_handlers["get_room_mapping"] = Mock(return_value=[[16, "2362048"], [19, "4711"]])
        with self.trouble(cloud, "not allowed"):
            instance = await self.start_instance(cloud)
            self.assertEqual((cloud.room_requests, self.stored()["requests"]), (0, requests))
            self.assertIn("names of rooms", (await self.health(instance))["message"])

        cloud.now += RETRY_SECONDS
        await self.reeve.advance(4 * TURN)
        self.assertEqual((cloud.room_requests, len(self.stored()["requests"])), (1, len(requests) + 1))

    async def test_the_second_server_is_looked_at_too(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        await (await self.start_instance(cloud)).stop()
        requests = self.stored()["requests"]
        robot.custom_handlers["get_room_mapping"] = Mock(return_value=[[16, "2362048"], [19, "4711"]])
        cloud.proxy.unreachable = {"api-eu.roborock.com:443"}
        message = ""
        for _ in range(20):
            cloud.now += 15 * 60
            instance = await self.start_instance(cloud)
            message = (await self.health(instance))["message"]
            await instance.stop()
        self.assertIn("cannot be reached through the proxy", message)
        self.assertIn("missing until the cloud is reached", message)
        self.assertEqual(self.stored()["requests"], requests)

        self.storage.clear()
        instance = await self.start_instance(cloud)
        self.assertIn("cannot be reached through the proxy", (await self.health(instance))["message"])
        self.assertEqual(self.stored()["requests"], [])

    async def looks(self, cloud: Cloud, count: int) -> list[int]:
        """Starts an instance and gives the minutes in which it looks again for the cloud."""
        self.storage.clear()
        start, looks = cloud.now, list[int]()
        instance = await self.start_instance(cloud)
        while len(looks) < count:
            cloud.now += 60
            before = len(cloud.proxy.asked)
            await self.reeve.advance(TURN)
            if len(cloud.proxy.asked) > before:
                looks.append(round((cloud.now - start) / 60))
        await self.health(instance)
        await instance.stop()
        return looks

    async def test_a_server_that_stays_away_is_looked_for_less_and_less(self) -> None:
        for kind, minutes in {"unreachable": LESS_AND_LESS, "not allowed": EACH_MINUTE}.items():
            with self.subTest(kind=kind):
                cloud = await self.wired(Q7())
                with self.trouble(cloud, kind):
                    self.assertEqual(await self.looks(cloud, len(minutes)), minutes)
        self.assertIn("tries again in 10 minutes", self.said[0]["message"])

    async def test_a_look_that_reaches_one_of_the_servers_is_made_less_and_less(self) -> None:
        for refused, minutes in (("api-eu.roborock.com:443", LESS_AND_LESS), ("euiot.roborock.com:443", EACH_MINUTE)):
            with self.subTest(refused=refused):
                cloud = await self.wired(Q7())
                cloud.proxy.refused = {refused}
                self.assertEqual(await self.looks(cloud, len(minutes)), minutes)
                if minutes == EACH_MINUTE:
                    self.assertEqual(set(cloud.proxy.asked), {refused})

    async def test_the_broker_is_back_soon_after_a_trouble_on_the_way(self) -> None:
        cloud = await self.wired(Q7())
        with (
            patch("roborock.mqtt.roborock_session.MIN_BACKOFF_INTERVAL", timedelta(milliseconds=1)),
            patch("roborock.mqtt.roborock_session.BACKOFF_MULTIPLIER", 10_000_000),
            patch("egress.BROKER_PAUSES", dict.fromkeys((False, True), timedelta(milliseconds=1))),
        ):
            for kind in ("not allowed", "unreachable"):
                with self.subTest(kind=kind):
                    instance = await self.start_instance(cloud)
                    with self.trouble(cloud, kind):
                        asked = len(cloud.proxy.asked)
                        cloud.broker.hang_up()
                        await until(lambda asked=asked: len(cloud.proxy.asked) > asked + 3)
                        self.assertIn(TROUBLES[kind], (await self.health(instance))["message"])
                    await until(lambda: cloud.broker.connections)
                    await instance.stop()

    async def test_a_broker_that_is_not_available_is_no_trouble_of_the_proxy(self) -> None:
        cloud = await self.wired(Q7())
        await (await self.start_instance(cloud)).stop()

        async def decline(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            """Answers a sign-in with the code for a server that is not available."""
            await reader.read(1)
            writer.write(bytes([0x20, 3, 0, 136, 0]))
            writer.close()

        closing = await asyncio.start_server(decline, "127.0.0.1", 0, ssl=server_context())
        self.addCleanup(closing.close)
        with patch("roborock.devices.device.MIN_BACKOFF_INTERVAL", timedelta()):
            with self.trouble(cloud, "not allowed"):
                instance = await self.start_instance(cloud)
                self.assertIn("does not let the plugin reach", (await self.health(instance))["message"])
            cloud.proxy.servers["mqtt-eu-2.roborock.com:8883"] = closing.sockets[0].getsockname()[1]
            asked = len(cloud.proxy.asked)
            await until(lambda: len(cloud.proxy.asked) > asked + 3)

        self.assertEqual((await self.health(instance))["message"], "Seven did not answer yet.")
        await instance.stop()

    async def test_a_trouble_that_is_over_is_not_named_any_more(self) -> None:
        robot = ListeningVacuum()
        cloud = await self.wired(robot)
        cloud.nameless = {18}
        await (await self.start_instance(cloud)).stop()
        self.store(home={"answeredAt": cloud.now + HOME_INTERVAL_SECONDS, "triedAt": 0, "unanswered": 0})
        cloud.now += HOME_INTERVAL_SECONDS
        with self.trouble(cloud, "unreachable"):
            instance = await self.start_instance(cloud)
            self.assertIn("cannot be reached", (await self.health(instance))["message"])
        with patch("roborock.devices.device.MIN_BACKOFF_INTERVAL", timedelta()):
            await instance.stop()
            instance = await self.start_instance(cloud)
        cloud.now += RETRY_SECONDS
        await self.reeve.advance(4 * TURN)

        self.assertEqual(await self.health(instance), {"status": "Healthy"})

    async def test_the_limit_of_the_day_is_named_after_a_trouble_too(self) -> None:
        cloud = await self.wired(Q7())
        await (await self.start_instance(cloud)).stop()
        cloud.now += HOME_INTERVAL_SECONDS
        self.store(requests=[cloud.now - 1000] * DAILY_REQUESTS)
        with self.trouble(cloud, "unreachable"):
            instance = await self.start_instance(cloud)
            message = (await self.health(instance))["message"]
            self.assertIn("40 times in a day", message)
            self.assertEqual(len(self.stored()["requests"]), DAILY_REQUESTS)

    async def test_the_address_of_the_proxy_is_in_no_log(self) -> None:
        cloud = await self.wired(Q7())
        await (await self.start_instance(cloud)).stop()
        with self.trouble(cloud, "away"):
            await self.start_instance(cloud)
        self.assertEqual([line for line in self.log.lines if line.startswith("socks:")], [])

    async def test_a_proxy_that_moved_is_found_again(self) -> None:
        cloud, instance = await self.start_wired(Q7())
        await cloud.proxy.close()
        await cloud.proxy.listen()
        self.reeve.answer("egress.proxy", cloud.proxy.answer)
        await instance.stop()
        cloud.now += HOME_INTERVAL_SECONDS
        with cloud.forget_requests():
            await self.start_instance(cloud)
        self.assertTrue(self.reeve.online["q7"])
        self.assertEqual(cloud.home_requests, 2)

    async def test_a_server_with_a_certificate_for_another_name_gets_nothing(self) -> None:
        cloud = await self.wired(Q7())
        with patch("simulator.CERTIFICATE", server_context("*.example.org")):
            other = Cloud()
            await other.listen()
        self.addAsyncCleanup(other.close)
        cloud.proxy.servers = other.proxy.servers
        instance = await self.start_instance(cloud)
        self.assertEqual((await self.health(instance))["status"], "Degraded")
        self.assertEqual((other.home_requests, other.broker.sign_ins), (0, 0))
        self.assertEqual(len(self.stored()["requests"]), 1)

    async def test_a_test_reaches_only_this_computer(self) -> None:
        for host, port in (("example.org", 443), ("192.0.2.1", 443)):
            with self.subTest(host=host), self.assertRaisesRegex(OSError, "only this computer"):
                await asyncio.open_connection(host, port)
