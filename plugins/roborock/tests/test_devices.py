from dataclasses import replace
from typing import Any
from unittest.mock import patch

import reeve
from roborock.data import HomeDataProductSchema, RoborockErrorCode, RoborockStateCode, ZeoError, ZeoState
from roborock.data.b01_q10.b01_q10_code_mappings import YXDeviceState
from roborock.data.dyad.dyad_code_mappings import RoborockDyadStateCode
from roborock.devices.traits.a01.device_feature import _DRYER_PRODUCT_IDS, build_force_load_dp_list  # pyright: ignore[reportPrivateUsage]
from roborock.exceptions import RoborockException, RoborockInvalidStatus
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
from simulator import ListeningVacuum, Vacuum, properties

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

    async def test_a_map_of_a_q10_does_no_harm(self) -> None:
        robot = Q10VacuumSimulator("q10")
        await self.start(robot)
        await self.reeve.until(lambda: self.reeve.states.get("q10", {}).get("online"))

        robot.mqtt_channel.notify_subscribers(
            RoborockMessage(RoborockMessageProtocol.MAP_RESPONSE, payload=q10_map(), version=b"B01")
        )
        robot.push_dps({122: 55})

        await self.reeve.until(lambda: self.reeve.states["q10"]["batteryLevel"] == 55)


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


def q10_map() -> bytes:
    """A map packet of ten by ten cells without rooms. Its layout is one LZ4 block that is not compressed."""
    layout = bytes(100) + b"\x01\x00"
    block = bytes([0xF0, len(layout) - 15]) + layout
    header = b"\x01\x01" + bytes(5) + b"\x00\x0a\x00\x0a" + bytes(16) + len(block).to_bytes(2, "big")
    return header + block
