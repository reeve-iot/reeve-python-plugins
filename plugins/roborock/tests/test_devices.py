import base64
import zlib
from dataclasses import replace
from typing import Any
from unittest.mock import Mock, patch

import reeve
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from roborock.data import HomeDataProductSchema, RoborockErrorCode, RoborockStateCode, ZeoError, ZeoState
from roborock.data.b01_q10.b01_q10_code_mappings import YXDeviceState
from roborock.data.dyad.dyad_code_mappings import RoborockDyadStateCode
from roborock.devices.traits.a01.device_feature import _DRYER_PRODUCT_IDS, build_force_load_dp_list  # pyright: ignore[reportPrivateUsage]
from roborock.exceptions import RoborockException, RoborockInvalidStatus
from roborock.protocols.b01_q7_protocol import create_map_key
from roborock.roborock_message import (
    RoborockDyadDataProtocol,
    RoborockMessage,
    RoborockMessageProtocol,
    RoborockZeoProtocol,
)
from roborock.testing import (
    DEFAULT_ZEO_PRODUCT,
    DEFAULT_ZEO_STATUS,
    DyadSimulator,
    Q10VacuumSimulator,
    ZeoSimulator,
)

from cases import RoborockTests
from simulator import Q7, ListeningVacuum, Vacuum, properties

TURN = 30


def verb(word: str) -> dict[str, Any]:
    return {"kind": "Enum", "tokenValue": word}


def word(text: str) -> dict[str, Any]:
    return {"kind": "OpenEnum", "textValue": text}


class VacuumTests(RoborockTests):
    async def test_a_vacuum_on_its_dock_has_the_values_home_assistant_shows(self) -> None:
        await self.start(Vacuum())

        state = self.reeve.states["vacuum"]
        members = ("friendlyName", "online", "activity", "batteryLevel", "fanSpeed", "selectedAreas")
        self.assertEqual([state[key] for key in members], ["Robbie", True, "docked", 100, "Balanced", []])
        self.assertEqual(
            properties(state),
            {
                "cleaningMode": "vac_and_mop",
                "mopIntensity": "intense",
                "mopRoute": "standard",
                "status": "charging",
                "error": "none",
                "dockError": "ok",
                "cleaningTime": "19.6",
                "cleaningArea": "21.0",
                "mainBrushLeft": "279.3",
                "sideBrushLeft": "179.3",
                "filterLeft": "129.3",
                "sensorsLeft": "9.3",
                "dockStrainerLeft": "85",
                "mopAttached": "true",
                "waterTankAttached": "true",
                "waterShortage": "false",
                "dirtyWaterTankFull": "true",
                "cleanWaterTankEmpty": "true",
                "totalCleaningTime": "20.7",
                "totalCleaningArea": "1159.2",
                "totalCleaningCount": "31",
                "lastCleaningStart": "2023-01-01T03:22:10+00:00",
                "lastCleaningEnd": "2023-01-01T03:43:58+00:00",
            },
        )

    async def test_the_description_offers_what_the_model_can_do(self) -> None:
        await self.start(Vacuum())

        device = self.reeve.devices["vacuum"]
        self.assertEqual(
            device["fanSpeed"]["allowedValues"], ["Quiet", "Balanced", "Turbo", "Max", "Max plus", "Off", "Custom"]
        )
        self.assertEqual(device["selectedAreas"]["allowedValues"], ["Kitchen", "Living room", "Hall"])
        self.assertEqual([option["sourceId"] for option in device["selectedAreas"]["options"]], ["16", "17", "18"])
        settable = {
            entry["key"]: entry["allowedValues"] for entry in device["unmappedProperties"] if entry["isControllable"]
        }
        self.assertEqual(settable["cleaningMode"], ["vacuum", "vac_and_mop", "mop", "custom"])
        self.assertEqual(
            settable["mopIntensity"], ["off", "mild", "standard", "intense", "custom_water_flow", "custom"]
        )
        self.assertEqual(set(settable), {"cleaningMode", "mopIntensity", "mopRoute"})

    async def test_what_a_vacuum_does_becomes_its_activity(self) -> None:
        robot = Vacuum()
        await self.start(robot)

        for state, activity in {
            RoborockStateCode.cleaning: "cleaning",
            RoborockStateCode.segment_cleaning: "cleaning",
            RoborockStateCode.paused: "paused",
            RoborockStateCode.returning_home: "returning",
            RoborockStateCode.idle: "idle",
            RoborockStateCode.washing_the_mop: "docked",
            RoborockStateCode.error: "error",
        }.items():
            with self.subTest(state=state):
                robot.status.state = state
                await self.reeve.advance(TURN)
                self.assertEqual(self.reeve.states["vacuum"]["activity"], activity)

    async def test_an_error_is_named(self) -> None:
        robot = Vacuum(state=RoborockStateCode.error, error_code=RoborockErrorCode.main_brush_jammed)
        await self.start(robot)

        self.assertEqual(properties(self.reeve.states["vacuum"])["error"], "main_brush_jammed")

    async def test_the_verbs_reach_the_vacuum(self) -> None:
        robot = Vacuum()
        _, instance = await self.start(robot)

        for name, method in {
            "start": "app_start",
            "pause": "app_pause",
            "stop": "app_stop",
            "return_to_base": "app_charge",
            "locate": "find_me",
        }.items():
            with self.subTest(verb=name):
                await instance.command("vacuum", {"vacuum.command": verb(name)})
                self.assertEqual(robot.commands[-1], (method, []))
        self.assertEqual(self.reeve.states["vacuum"]["activity"], "returning")

    async def test_start_goes_on_with_an_interrupted_cleaning(self) -> None:
        robot = Vacuum(state=RoborockStateCode.paused)
        _, instance = await self.start(robot)
        await instance.command("vacuum", {"vacuum.selectedAreas": ["Kitchen"], "vacuum.command": verb("start")})

        for resumes, method in {
            (0, 1): "app_charge",
            (1, 0): "app_start",
            (2, 0): "resume_zoned_clean",
            (3, 0): "resume_segment_clean",
        }.items():
            with self.subTest(in_cleaning=resumes[0], in_returning=resumes[1]):
                robot.resumes = resumes
                await self.reeve.advance(TURN)
                await instance.command("vacuum", {"vacuum.command": verb("start")})
                self.assertEqual(robot.commands[-1], (method, []))

    async def test_chosen_rooms_are_cleaned(self) -> None:
        robot = Vacuum()
        _, instance = await self.start(robot)

        await instance.command("vacuum", {"vacuum.selectedAreas": ["Hall", "Kitchen"]})
        self.assertEqual(robot.commands, [])
        self.assertEqual(self.reeve.states["vacuum"]["selectedAreas"], ["Hall", "Kitchen"])
        await instance.command("vacuum", {"vacuum.command": verb("start")})
        self.assertEqual(robot.commands, [("app_segment_clean", [{"segments": [18, 16]}])])

        robot.resumes = (3, 0)
        await self.reeve.advance(TURN)
        await instance.command("vacuum", {"vacuum.command": verb("start"), "vacuum.selectedAreas": ["Living room"]})
        self.assertEqual(robot.commands[-1], ("app_segment_clean", [{"segments": [17]}]))
        await instance.command("vacuum", {"vacuum.command": verb("start"), "vacuum.selectedAreas": []})
        self.assertEqual(robot.commands[-1], ("app_start", []))

    async def test_a_room_that_is_gone_is_not_chosen_any_more(self) -> None:
        robot = Vacuum()
        _, instance = await self.start(robot)
        await instance.command("vacuum", {"vacuum.selectedAreas": ["Hall", "Kitchen"]})

        robot.custom_handlers["get_room_mapping"] = lambda _: [[16, "2362048"], [20, "2362048"]]
        robot.status.map_status = 7
        await self.reeve.advance(TURN)

        self.assertEqual(
            self.reeve.devices["vacuum"]["selectedAreas"]["allowedValues"], ["Kitchen (16)", "Kitchen (20)"]
        )
        self.assertEqual(self.reeve.states["vacuum"]["selectedAreas"], [])
        with self.assertRaisesRegex(reeve.PluginError, "selectedAreas cannot be set") as failure:
            await instance.command("vacuum", {"vacuum.selectedAreas": ["Hall"]})
        self.assertEqual(failure.exception.code, "NOT_SUPPORTED")

    async def test_a_vacuum_without_rooms_has_no_choice_of_them(self) -> None:
        robot = Vacuum()
        del robot.custom_handlers["get_room_mapping"]
        await self.start(robot)

        self.assertNotIn("selectedAreas", self.reeve.devices["vacuum"])
        self.assertTrue(self.reeve.online["vacuum"])

    async def test_fan_and_mop_are_set(self) -> None:
        robot = Vacuum()
        _, instance = await self.start(robot)

        await instance.command("vacuum", {"vacuum.command": verb("start"), "vacuum.fanSpeed": word("Max plus")})
        self.assertEqual(robot.commands, [("set_custom_mode", [108]), ("app_start", [])])
        self.assertEqual(self.reeve.states["vacuum"]["fanSpeed"], "Max plus")

        await self.write(instance, "vacuum", mopIntensity="mild", mopRoute="deep")
        self.assertEqual(robot.commands[2:], [("set_water_box_custom_mode", [201]), ("set_mop_mode", [301])])
        state = properties(self.reeve.states["vacuum"])
        self.assertEqual((state["mopIntensity"], state["mopRoute"]), ("mild", "deep"))

        await self.write(instance, "vacuum", cleaningMode="mop")
        settings = [{"fan_power": 105, "water_box_mode": 202, "mop_mode": 300}]
        self.assertEqual(robot.commands[4:], [("set_clean_motor_mode", settings)])

    async def test_a_setting_that_does_not_exist_is_refused(self) -> None:
        robot = Vacuum()
        _, instance = await self.start(robot)

        with self.assertRaisesRegex(reeve.PluginError, "fanSpeed cannot be set"):
            await instance.command("vacuum", {"vacuum.fanSpeed": word("Warp")})
        for values, reason in [
            ({"mopRoute": "zigzag"}, "Mop route of Robbie is one of standard"),
            ({"status": "charging"}, "status cannot be set"),
            ({"vacuum.fanSpeed": "Quiet"}, "vacuum.fanSpeed cannot be set"),
        ]:
            with self.subTest(values=values), self.assertRaisesRegex(reeve.PluginError, reason):
                await self.write(instance, "vacuum", **values)
        self.assertEqual(robot.commands, [])

    async def test_a_command_the_vacuum_refuses_fails_with_a_text(self) -> None:
        robot = Vacuum()
        _, instance = await self.start(robot)

        for error, reason in [
            (RoborockInvalidStatus("locked"), "Robbie cannot do that at the moment."),
            (RoborockException("x"), "Robbie did not take the command."),
        ]:
            with self.subTest(reason=reason):
                robot.fail(error)
                with self.assertRaisesRegex(reeve.PluginError, reason):
                    await instance.command("vacuum", {"vacuum.command": verb("start")})
                robot.recover()

    async def test_a_vacuum_that_says_error_did_not_take_the_command(self) -> None:
        robot = Vacuum()
        _, instance = await self.start(robot)
        for answer in (["error"], ["FAILED"], "error"):
            for command in ("app_start", "app_pause", "set_custom_mode", "set_mop_mode", "set_clean_motor_mode"):
                robot.custom_handlers[command] = Mock(return_value=answer)
            with self.subTest(answer=answer):
                for values in ({"vacuum.command": verb("start")}, {"vacuum.command": verb("pause")}):
                    with self.assertRaisesRegex(reeve.PluginError, "Robbie did not take the command."):
                        await instance.command("vacuum", values)
                for setting in ({"mopRoute": "deep"}, {"cleaningMode": "mop"}):
                    with self.assertRaisesRegex(reeve.PluginError, "Robbie did not take the command."):
                        await self.write(instance, "vacuum", **setting)

        for answer in (["ok"], "ok", [], 0, 1, [0]):
            robot.custom_handlers["app_start"] = Mock(return_value=answer)
            with self.subTest(answer=answer):
                await instance.command("vacuum", {"vacuum.command": verb("start")})

    async def test_an_answer_that_says_neither_is_told_as_it_is(self) -> None:
        robot = Vacuum()
        _, instance = await self.start(robot)
        for answer in (["busy"], [False], [{"code": -1}], False, -1, [-1], {"code": 1}, ["ok", "busy"]):
            robot.custom_handlers["app_start"] = Mock(return_value=answer)
            robot.custom_handlers["set_clean_motor_mode"] = Mock(return_value=answer)
            with self.subTest(answer=answer):
                with self.assertRaisesRegex(
                    reeve.PluginError, "Robbie did not confirm the command. It may still follow"
                ):
                    await instance.command("vacuum", {"vacuum.command": verb("start")})
                with self.assertRaisesRegex(
                    reeve.PluginError, "Robbie did not confirm the command. It may still follow"
                ):
                    await self.write(instance, "vacuum", cleaningMode="mop")
        robot.custom_handlers["app_start"] = Mock(return_value=["unknown_method"])
        with self.assertRaisesRegex(reeve.PluginError, "Robbie does not support that."):
            await instance.command("vacuum", {"vacuum.command": verb("start")})

    async def test_a_message_of_the_vacuum_shows_at_once(self) -> None:
        robot = Vacuum()
        await self.start(robot)

        robot.status.state, robot.status.battery = RoborockStateCode.cleaning, 91
        robot.trigger_push_update()

        await self.reeve.until(lambda: self.reeve.states["vacuum"]["activity"] == "cleaning")
        self.assertEqual(self.reeve.states["vacuum"]["batteryLevel"], 91)

    async def test_a_short_silence_does_not_take_the_vacuum_offline(self) -> None:
        robot = Vacuum()
        await self.start(robot)

        robot.fail(RoborockException("asleep"))
        await self.reeve.advance(3 * TURN)
        self.assertTrue(self.reeve.online["vacuum"])
        await self.reeve.advance(TURN)
        self.assertFalse(self.reeve.online["vacuum"])

        robot.recover()
        await self.reeve.advance(TURN)
        self.assertTrue(self.reeve.online["vacuum"])

    async def test_the_cloud_is_asked_half_as_often_except_while_cleaning(self) -> None:
        robot = Vacuum()
        robot.leave_home_network()
        _, instance = await self.start(robot)
        self.assertTrue(any("so the cloud is used" in line for line in self.log.lines))

        robot.questions = 0
        await self.reeve.advance(4 * TURN)
        self.assertEqual(robot.questions, 2)

        await instance.command("vacuum", {"vacuum.command": verb("start")})
        self.assertEqual(self.reeve.states["vacuum"]["activity"], "cleaning")
        robot.questions = 0
        await self.reeve.advance(4 * TURN)
        self.assertEqual(robot.questions, 4)


class HomeNetworkTests(RoborockTests):
    async def test_a_vacuum_is_controlled_over_its_port_in_the_home_network(self) -> None:
        robot = ListeningVacuum()
        await robot.listen()
        with self.port_of(robot):
            cloud = await self.listen()
            cloud.robots[robot.duid] = robot
            instance = await self.start_instance(cloud)
            self.assertTrue(robot.is_connected)

            robot.mqtt_channel.inject_error(RoborockException("no cloud"))
            await instance.command("vacuum", {"vacuum.command": verb("start"), "vacuum.fanSpeed": word("Turbo")})
            self.assertEqual(robot.commands, [("set_custom_mode", [103]), ("app_start", [])])
            self.assertEqual(self.reeve.states["vacuum"]["activity"], "cleaning")

            await robot.hang_up()
            await self.reeve.advance(4 * TURN)
            self.assertFalse(self.reeve.online["vacuum"])
            await instance.stop()

    def port_of(self, robot: ListeningVacuum) -> Any:
        return patch("roborock.devices.transport.local_channel._PORT", robot.port)


class Q10Tests(RoborockTests):
    async def test_a_q10_tells_its_state_by_itself(self) -> None:
        robot = Q10VacuumSimulator("q10")
        _, instance = await self.start(robot)

        await self.reeve.until(lambda: self.reeve.states.get("q10", {}).get("online"))
        state = self.reeve.states["q10"]
        self.assertEqual([state[key] for key in ("activity", "batteryLevel", "fanSpeed")], ["docked", 100, "Balanced"])
        self.assertEqual(properties(state)["cleaningMode"], "vac_and_mop")
        self.assertEqual(properties(state)["status"], "charging")

        for name, code, activity in [
            ("start", YXDeviceState.CLEANING, "cleaning"),
            ("pause", YXDeviceState.PAUSED, "paused"),
            ("stop", YXDeviceState.IDLE, "idle"),
            ("return_to_base", YXDeviceState.RETURNING_HOME, "returning"),
        ]:
            with self.subTest(verb=name):
                await instance.command("q10", {"vacuum.command": verb(name)})
                self.assertEqual(robot.status[121], code.code)
                await self.reeve.until(lambda activity=activity: self.reeve.states["q10"]["activity"] == activity)

    async def test_the_settings_of_a_q10_are_set(self) -> None:
        robot = Q10VacuumSimulator("q10")
        _, instance = await self.start(robot)
        await self.reeve.until(lambda: self.reeve.states.get("q10", {}).get("online"))

        await instance.command("q10", {"vacuum.fanSpeed": word("Max plus")})
        await self.write(instance, "q10", cleaningMode="mop")

        self.assertEqual((robot.status[123], robot.status[137]), (8, 3))
        await self.reeve.until(lambda: properties(self.reeve.states["q10"])["cleaningMode"] == "mop")
        self.assertEqual(self.reeve.states["q10"]["fanSpeed"], "Max plus")

    async def test_a_code_of_a_q10_that_is_not_known_takes_the_place_of_the_old_value(self) -> None:
        robot = Q10VacuumSimulator("q10")
        await self.start(robot)
        robot.push_dps({121: 8, 123: 4, 137: 3, 90: 500})
        await self.reeve.until(lambda: self.reeve.states["q10"].get("fanSpeed") == "Max")
        state = self.reeve.states["q10"]
        self.assertEqual((state["activity"], properties(state)["cleaningMode"]), ("docked", "mop"))
        self.assertNotIn(properties(state)["fault"], (None, "none"))

        robot.push_dps({121: 77, 123: 77, 137: 77, 90: 4711})
        await self.reeve.until(lambda: properties(self.reeve.states["q10"])["status"] == "unknown")
        state = self.reeve.states["q10"]
        self.assertEqual((state.get("activity"), state.get("fanSpeed"), state["online"]), (None, None, True))
        self.assertEqual((properties(state)["cleaningMode"], properties(state)["fault"]), (None, "unknown (4711)"))

        robot.push_dps({90: 4712})
        await self.reeve.until(lambda: properties(self.reeve.states["q10"])["fault"] == "unknown (4712)")
        robot.push_dps({121: 5, 90: 0})
        await self.reeve.until(lambda: self.reeve.states["q10"].get("activity") == "cleaning")
        self.assertEqual(properties(self.reeve.states["q10"])["fault"], "none")

    async def test_a_map_of_a_q10_does_no_harm(self) -> None:
        robot = Q10VacuumSimulator("q10")
        await self.start(robot)
        await self.reeve.until(lambda: self.reeve.states.get("q10", {}).get("online"))

        robot.mqtt_channel.notify_subscribers(
            RoborockMessage(RoborockMessageProtocol.MAP_RESPONSE, payload=bytes(64), version=b"B01")
        )
        robot.push_dps({122: 55})

        await self.reeve.until(lambda: self.reeve.states["q10"]["batteryLevel"] == 55)


class Q7Tests(RoborockTests):
    async def test_a_q7_has_the_values_home_assistant_shows(self) -> None:
        await self.start(Q7())

        state = self.reeve.states["q7"]
        members = ("friendlyName", "online", "activity", "batteryLevel", "fanSpeed")
        self.assertEqual([state[key] for key in members], ["Seven", True, "cleaning", 100, "Balanced"])
        self.assertEqual(
            properties(state),
            {
                "cleaningMode": "vac_and_mop",
                "mopIntensity": "medium",
                "cleaningRoute": "balanced",
                "cleaningCycles": "one",
                "status": "sweep_moping",
                "fault": "none",
                "mainBrushLeft": "216.7",
                "sideBrushLeft": "150.0",
                "filterLeft": "125.0",
                "mopLeft": "160.0",
                "sensorsLeft": "21.7",
            },
        )

    async def test_the_description_of_a_q7_has_its_settings_and_no_rooms(self) -> None:
        await self.start(Q7())

        device = self.reeve.devices["q7"]
        self.assertEqual(device["fanSpeed"]["allowedValues"], ["Quiet", "Balanced", "Turbo", "Max", "Max plus"])
        self.assertNotIn("selectedAreas", device)
        self.assertEqual(
            {entry["key"]: entry["allowedValues"] for entry in device["unmappedProperties"] if entry["isControllable"]},
            {
                "cleaningMode": ["vacuum", "vac_and_mop", "mop"],
                "mopIntensity": ["low", "medium", "high"],
                "cleaningRoute": ["balanced", "deep"],
                "cleaningCycles": ["one", "two"],
            },
        )

    async def test_what_a_q7_does_becomes_its_activity(self) -> None:
        robot = Q7()
        await self.start(robot)
        for code, activity in [
            (0, "idle"),
            (1, "idle"),
            (2, "paused"),
            (3, "returning"),
            (4, "docked"),
            (5, "cleaning"),
            (6, "cleaning"),
            (7, "cleaning"),
            (8, "docked"),
            (9, "docked"),
            (10, "docked"),
            (11, "paused"),
            (999, None),
        ]:
            with self.subTest(code=code):
                robot.values["status"] = code
                await self.reeve.advance(2 * TURN)
                self.assertEqual(self.reeve.states["q7"]["activity"], activity)
                self.assertEqual(self.reeve.states["q7"]["batteryLevel"], 100)

    async def test_a_q7_that_is_stuck_shows_it(self) -> None:
        robot = Q7()
        await self.start(robot)
        for code, status, fault, activity in [
            (513, 1, "robot_trapped", "error"),
            (514, 2, "robot_trapped", "error"),
            (512, 0, "docking_error", "error"),
            (572, 11, "main_brush_entangled", "error"),
            (504, 1, "fault_504", "error"),
            (522, 5, "mop_not_installed", "cleaning"),
            (560, 4, "side_brush_entangled", "docked"),
            (518, 1, "low_battery", "idle"),
            (533, 0, "long_sleep", "idle"),
            (407, 1, "cleaning_in_progress", "idle"),
            (2012, 1, "cannot_reach_target", "idle"),
            (2102, 1, "cleaning_complete", "idle"),
            (611, 1, "positioning_failed", "error"),
            (612, 1, "map_changed", "idle"),
            (4711, 1, "unknown (4711)", "idle"),
            ("odd", 1, "unknown (odd)", "idle"),
            (0, 1, "none", "idle"),
        ]:
            with self.subTest(code=code):
                robot.values |= {"fault": code, "status": status}
                await self.reeve.advance(2 * TURN)
                state = self.reeve.states["q7"]
                self.assertEqual((properties(state)["fault"], state["activity"]), (fault, activity))

        del robot.values["fault"]
        await self.reeve.advance(2 * TURN)
        self.assertIsNone(properties(self.reeve.states["q7"])["fault"])

    async def test_a_q7_that_says_fail_did_not_take_the_command(self) -> None:
        robot = Q7()
        _, instance = await self.start(robot)
        for robot.result in ("fail", "FAILED", "error"):
            with (
                self.subTest(result=robot.result),
                self.assertRaisesRegex(reeve.PluginError, "Seven did not take the command."),
            ):
                await instance.command("q7", {"vacuum.command": verb("start")})
            with self.assertRaisesRegex(reeve.PluginError, "Seven did not take the command."):
                await self.write(instance, "q7", cleaningRoute="deep")

    async def test_a_q7_is_not_asked_for_a_value_that_it_does_not_know(self) -> None:
        for unknown in ({"mop_life"}, {"fault", "repeat_state"}):
            with self.subTest(unknown=unknown):
                robot = Q7()
                robot.unknown = unknown
                _, instance = await self.start(robot)
                state = self.reeve.states["q7"]
                self.assertEqual((state["activity"], state["batteryLevel"]), ("cleaning", 100))
                self.assertIsNone(properties(state)["mopLeft" if unknown == {"mop_life"} else "fault"])
                self.assertEqual([len(question) for question in robot.questions], [13] + 13 * [1])

                robot.questions.clear()
                await self.reeve.advance(2 * TURN)
                [question] = robot.questions
                self.assertEqual(set(question) & unknown, set())
                self.assertEqual(len(question), 13 - len(unknown))
                await instance.stop()

    async def test_a_q7_that_refuses_everything_is_not_asked_for_each_value(self) -> None:
        robot = Q7()
        robot.code = 1
        _, instance = await self.start(robot)
        self.assertEqual([len(question) for question in robot.questions], [13, 1])
        self.assertFalse(self.reeve.online["q7"])
        self.assertIn("Seven never answered", (await self.health(instance))["message"])

        robot.code = 0
        robot.questions.clear()
        await self.reeve.advance(2 * TURN)
        self.assertTrue(self.reeve.online["q7"])
        self.assertEqual([len(question) for question in robot.questions], [13])

    async def test_a_message_that_cannot_be_read_does_no_harm_to_others(self) -> None:
        robot = Q7()
        _, instance = await self.start(robot, Vacuum())
        for robot.noise in (b"[1, 2]", b"\xff\xfe", b'{"dps": {"10001": "[]"}}'):
            with self.subTest(noise=robot.noise):
                await self.reeve.advance(2 * TURN)
                self.assertTrue(self.reeve.online["vacuum"])
                self.assertTrue(self.reeve.online["q7"])
            robot.noise = None
            await self.reeve.advance(2 * TURN)
        robot.noise = b"[1, 2]"
        with self.assertRaisesRegex(reeve.PluginError, "Seven did not take the command."):
            await instance.command("q7", {"vacuum.command": verb("start")})
        await self.reeve.advance(6 * TURN)
        self.assertEqual((self.reeve.online["vacuum"], self.reeve.online["q7"]), (True, False))
        self.assertEqual((await self.health(instance))["message"], "Seven does not answer.")

    async def test_the_verbs_reach_a_q7(self) -> None:
        robot = Q7()
        _, instance = await self.start(robot)
        everything = {"clean_type": 0, "room_ids": []}
        for name, method, params, activity in [
            ("pause", "service.set_room_clean", everything | {"ctrl_value": 2}, "paused"),
            ("start", "service.set_room_clean", everything | {"ctrl_value": 1}, "cleaning"),
            ("stop", "service.set_room_clean", everything | {"ctrl_value": 0}, "idle"),
            ("return_to_base", "service.start_recharge", {}, "returning"),
            ("locate", "service.find_device", {}, "returning"),
        ]:
            with self.subTest(verb=name):
                robot.commands.clear()
                await instance.command("q7", {"vacuum.command": verb(name)})
                self.assertEqual(robot.commands, [(method, params)])
                self.assertEqual(self.reeve.states["q7"]["activity"], activity)

    async def test_the_settings_of_a_q7_are_set(self) -> None:
        robot = Q7()
        _, instance = await self.start(robot)

        await instance.command("q7", {"vacuum.fanSpeed": word("Max plus")})
        self.assertEqual(
            (robot.commands, self.reeve.states["q7"]["fanSpeed"]), ([("prop.set", {"wind": 5})], "Max plus")
        )
        for key, value, params in [
            ("cleaningMode", "vacuum", {"mode": 0}),
            ("mopIntensity", "high", {"water": 3}),
            ("cleaningRoute", "deep", {"clean_path_preference": 1}),
            ("cleaningCycles", "two", {"repeat_state": 1}),
        ]:
            with self.subTest(property=key):
                robot.commands.clear()
                await self.write(instance, "q7", **{key: value})
                self.assertEqual(robot.commands, [("prop.set", params)])
                self.assertEqual(properties(self.reeve.states["q7"])[key], value)

    async def test_what_a_q7_cannot_do_is_refused(self) -> None:
        robot = Q7()
        _, instance = await self.start(robot)

        with self.assertRaises(reeve.PluginError):
            await instance.command("q7", {"vacuum.fanSpeed": word("Whirl")})
        with self.assertRaises(reeve.PluginError):
            await self.write(instance, "q7", cleaningRoute="scenic")
        self.assertEqual(robot.commands, [])
        robot.code = 1
        with self.assertRaisesRegex(reeve.PluginError, "Seven did not take the command."):
            await instance.command("q7", {"vacuum.command": verb("start")})

    async def test_a_q7_that_does_not_answer_goes_offline_and_comes_back(self) -> None:
        robot = Q7()
        await self.start(robot)

        robot.code = 1
        await self.reeve.advance(4 * TURN)
        self.assertFalse(self.reeve.online["q7"])
        robot.code = 0
        await self.reeve.advance(2 * TURN)
        self.assertTrue(self.reeve.online["q7"])

    async def test_a_value_a_q7_does_not_know_is_empty(self) -> None:
        robot = Q7()
        del robot.values["water"], robot.values["mop_life"]
        await self.start(robot)

        values = properties(self.reeve.states["q7"])
        self.assertEqual((values["mopIntensity"], values["mopLeft"]), (None, None))
        self.assertTrue(self.reeve.online["q7"])

    async def test_a_map_of_a_q7_does_no_harm(self) -> None:
        robot = Q7()
        await self.start(robot)

        with self.assertLogs("roborock.devices.traits.b01.q7.map_content", "DEBUG") as log:
            robot.mqtt_channel.notify_subscribers(
                RoborockMessage(RoborockMessageProtocol.MAP_RESPONSE, payload=q7_map(), version=b"B01")
            )
        self.assertRegex(log.output[0], "reads no maps")
        robot.values["quantity"] = 55
        await self.reeve.advance(2 * TURN)
        self.assertEqual(self.reeve.states["q7"]["batteryLevel"], 55)

    async def test_a_q7_without_a_serial_number_works(self) -> None:
        for number in (None, ""):
            with self.subTest(number=number):
                robot = Q7()
                robot.device_info.sn = number
                await self.start(robot)
                self.assertTrue(self.reeve.online["q7"])


class CloudDeviceTests(RoborockTests):
    async def test_a_wet_and_dry_vacuum_is_a_sensor(self) -> None:
        values: Any = {RoborockDyadDataProtocol.MESH_LEFT: 60, RoborockDyadDataProtocol.BRUSH_LEFT: 120}
        robot = DyadSimulator("dyad", status=values)
        await self.start(robot)

        state = self.reeve.states["dyad"]
        self.assertEqual((state["type"], state["batteryLevel"]), ("Sensor", 100))
        self.assertEqual(
            properties(state),
            {
                "status": "charging",
                "error": "none",
                "filterLeft": "99.0",
                "rollerLeft": "98.0",
                "totalCleaningTime": "120",
            },
        )
        robot.set_state(RoborockDyadStateCode.drying, push=True)
        await self.reeve.until(lambda: properties(self.reeve.states["dyad"])["status"] == "drying")

    async def test_a_device_of_the_cloud_that_sleeps_is_online_while_it_speaks(self) -> None:
        values: Any = {RoborockDyadDataProtocol.MESH_LEFT: 60, RoborockDyadDataProtocol.BRUSH_LEFT: 120}
        robot = DyadSimulator("dyad", status=values)
        await self.start(robot)

        robot.mqtt_channel.publish_side_effect = RoborockException("asleep")
        await self.reeve.advance(4 * TURN)
        self.assertFalse(self.reeve.online["dyad"])
        robot.set_state(RoborockDyadStateCode.washing, push=True)
        await self.reeve.until(lambda: self.reeve.online["dyad"])

    async def test_a_washing_machine_is_an_appliance(self) -> None:
        robot = washer("zeo")
        _, instance = await self.start(robot)

        device, state = self.reeve.devices["zeo"], self.reeve.states["zeo"]
        self.assertEqual(state["deviceClass"], "laundry_washer")
        self.assertEqual(
            [state[key] for key in ("operationalState", "mode", "phase")], ["stopped", "standard", "standby"]
        )
        self.assertNotIn("null", device["mode"]["allowedValues"])
        self.assertEqual(properties(state)["temperature"], "medium")

        robot.set_protocol_value(218, 253)
        robot.set_state(ZeoState.rinsing, push=True)
        await self.reeve.until(lambda: self.reeve.states["zeo"]["operationalState"] == "running")
        await self.reeve.advance(2 * TURN)
        self.assertEqual(self.reeve.states["zeo"]["remainingTime"], 253 * 60)

        robot.set_error(ZeoError.door_lock_error, push=True)
        await self.reeve.until(lambda: self.reeve.states["zeo"].get("error") == "door_lock_error")
        self.assertEqual(self.reeve.states["zeo"]["operationalState"], "error")

        with self.assertRaises(reeve.PluginError) as failure:
            await instance.command("zeo", {"appliance.command": verb("start")})
        self.assertEqual(failure.exception.code, "NOT_SUPPORTED")

    async def test_a_code_of_a_washing_machine_that_is_not_known_is_no_other_one(self) -> None:
        robot = washer("zeo")
        await self.start(robot)

        settings = {
            RoborockZeoProtocol.MODE: "mode",
            RoborockZeoProtocol.TEMP: "temperature",
            RoborockZeoProtocol.RINSE_TIMES: "rinses",
            RoborockZeoProtocol.SPIN_LEVEL: "spinLevel",
            RoborockZeoProtocol.DRYING_MODE: "dryingMode",
            RoborockZeoProtocol.DETERGENT_TYPE: "detergent",
            RoborockZeoProtocol.SOFTENER_TYPE: "softener",
        }
        members = (RoborockZeoProtocol.STATE, RoborockZeoProtocol.PROGRAM)
        robot.push_dps({int(protocol): 99 for protocol in (*members, *settings)})
        await self.reeve.until(lambda: self.reeve.states["zeo"].get("phase") == "unknown")

        state = self.reeve.states["zeo"]
        self.assertEqual((state.get("operationalState"), state.get("mode")), (None, None))
        self.assertEqual(
            {key: properties(state)[key] for key in settings.values()}, dict.fromkeys(settings.values(), "unknown")
        )

        robot.push_dps({int(RoborockZeoProtocol.ERROR): 99})
        await self.reeve.until(lambda: self.reeve.states["zeo"].get("error") == "unknown")
        self.assertEqual(self.reeve.states["zeo"]["operationalState"], "error")

    async def test_a_dryer_is_told_from_a_washing_machine(self) -> None:
        model = next(iter(_DRYER_PRODUCT_IDS))
        await self.start(washer("dryer", model))

        self.assertEqual(self.reeve.states["dryer"]["deviceClass"], "laundry_dryer")

    async def test_a_value_the_model_does_not_know_is_not_asked_for(self) -> None:
        robot = DyadSimulator("dyad")
        robot.product = replace(robot.product, schema=[HomeDataProductSchema(id=code) for code in ("201", "209")])
        await self.start(robot)

        self.assertEqual(properties(self.reeve.states["dyad"]), {"status": "charging"})
        self.assertEqual(self.reeve.states["dyad"]["batteryLevel"], 100)


def washer(duid: str, model: str = "roborock.wm.a102") -> ZeoSimulator:
    """Knows a value for everything that the library asks a machine for."""
    product = replace(DEFAULT_ZEO_PRODUCT, model=model)
    unset: Any = {protocol: 0 for protocol in (*build_force_load_dp_list(model), RoborockZeoProtocol.UV_LIGHT)}
    return ZeoSimulator(duid, status=unset | DEFAULT_ZEO_STATUS, product=product)


def q7_map() -> bytes:
    """Something in the packing in which a Q7 sends a map."""
    packed = pad(zlib.compress(b"a map").hex().encode(), 16)
    key = create_map_key("q7_sn", "roborock.vacuum.sc01").key
    return base64.b64encode(AES.new(key, AES.MODE_ECB).encrypt(packed))
