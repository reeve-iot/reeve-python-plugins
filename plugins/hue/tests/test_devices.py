import unittest
from typing import Any

import reeve
from reeve.testing import Harness, Instance

import simulator
from main import Hue
from simulator import battery, button, color, connectivity, device, dimming, group, light, scene, smart_scene, white

CHANGED = simulator.CHANGED


def effect(name: str) -> dict[str, str]:
    return {"kind": "OpenEnum", "textValue": name}


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(Hue, "reeve-plugin.json"))

    async def start(self, *resources: simulator.Resource) -> tuple[simulator.Bridge, Instance]:
        bridge = simulator.Bridge(resources)
        await bridge.listen()
        self.addAsyncCleanup(bridge.close)
        instance = self.reeve.create(
            host=bridge.host,
            applicationKey=bridge.key(),
            certificate=bridge.certificate,
            bridgeId=bridge.short_id,
        )
        await instance.start()
        return bridge, instance

    def state(self, source_id: str) -> dict[str, Any]:
        return self.reeve.states[source_id]


class LampTests(DeviceTests):
    lamp = "lamp/light/1"

    async def test_a_lamp_with_everything(self) -> None:
        effects = {
            "effects": {"status": "no_effect", "status_values": ["no_effect", "candle", "not_known_yet"]},
            "timed_effects": {"status": "no_effect", "status_values": ["no_effect", "sunrise"]},
        }
        bridge, instance = await self.start(
            *device("Lamp", light(**dimming(), **color(), **white(), **effects), connectivity())
        )

        self.assertEqual(list(self.reeve.devices), [self.lamp])
        description = self.reeve.devices[self.lamp]
        self.assertEqual((description["deviceKind"], description["friendlyName"]), ("light", "Lamp"))
        limits = description["colorTemperature"]
        self.assertEqual((limits["minValue"], limits["maxValue"]), (2000, 6536))
        self.assertEqual(description["effect"]["allowedValues"], ["no_effect", "candle", "sunrise"])
        state = self.state(self.lamp)
        self.assertEqual((state["isOn"], state["brightness"], state["effect"]), (False, 50, "no_effect"))
        self.assertEqual((state["colorMode"], state["colorTemperature"]), ("color_temp", 2732))

        await instance.command(self.lamp, {"light.brightness": 40, "light.transition": 1.5})
        await self.reeve.until(lambda: self.state(self.lamp)["brightness"] == 40)
        self.assertTrue(self.state(self.lamp)["isOn"])
        await instance.command(self.lamp, {"light.color": {"red": 255, "green": 0, "blue": 0}})
        await self.reeve.until(lambda: self.state(self.lamp)["colorMode"] == "rgb")
        shown = self.state(self.lamp)["color"]
        self.assertEqual([shown[key] for key in ("red", "green", "blue", "x", "y")], [255, 0, 0, 0.64, 0.33])
        picked = {"red": 0, "green": 0, "blue": 0, "model": "Xy", "x": 0.2, "y": 0.3}
        await instance.command(self.lamp, {"light.color": picked})
        await instance.command(self.lamp, {"light.colorTemperature": 9000})
        await self.reeve.until(lambda: self.state(self.lamp)["colorMode"] == "color_temp")
        await instance.command(self.lamp, {"light.effect": effect("candle")})
        await self.reeve.until(lambda: self.state(self.lamp)["effect"] == "candle")
        await instance.command(self.lamp, {"light.effect": effect("no_effect")})
        await self.reeve.until(lambda: self.state(self.lamp)["effect"] == "no_effect")
        await instance.command(self.lamp, {"light.effect": effect("sunrise")})
        await self.reeve.until(lambda: self.state(self.lamp)["effect"] == "sunrise")
        await instance.command(self.lamp, {"light.brightness": 0})
        await self.reeve.until(lambda: not self.state(self.lamp)["isOn"])

        on = {"on": {"on": True}}
        self.assertEqual({path for path, _ in bridge.commands}, {f"light/{self.lamp}"})
        self.assertEqual(
            [body for _, body in bridge.commands],
            [
                on | {"dimming": {"brightness": 40.0}, "dynamics": {"duration": 1500}},
                on | {"color": {"xy": {"x": 0.64, "y": 0.33}}},
                on | {"color": {"xy": {"x": 0.2, "y": 0.3}}},
                on | {"color_temperature": {"mirek": 153}},
                on | {"effects": {"effect": "candle"}},
                on | {"effects": {"effect": "no_effect"}},
                on | {"timed_effects": {"effect": "sunrise", "duration": 600000}},
                {"on": {"on": False}},
            ],
        )

    async def test_a_lamp_that_can_only_be_switched(self) -> None:
        bridge, instance = await self.start(*device("Lamp", light()))

        self.assertEqual(set(self.reeve.devices[self.lamp]), {"deviceKind", "sourceId", "friendlyName", "state"})
        await instance.command(self.lamp, {"light.isOn": True})
        await self.reeve.until(lambda: self.state(self.lamp)["isOn"])
        with self.assertRaisesRegex(reeve.PluginError, "Lamp"):
            await instance.command(self.lamp, {"light.brightness": 10})
        self.assertEqual(len(bridge.commands), 1)

    async def test_a_transition_alone_is_refused(self) -> None:
        _, instance = await self.start(*device("Lamp", light(**dimming())))

        with self.assertRaisesRegex(reeve.PluginError, "goes together with what is to change"):
            await instance.command(self.lamp, {"light.transition": 2})

    async def test_what_the_bridge_only_warns_about_is_no_failure(self) -> None:
        bridge, instance = await self.start(*device("Lamp", light(**dimming())))
        bridge.warning = 'device (light) is "soft off", command (.dimming.brightness) may not have effect'

        await instance.command(self.lamp, {"light.brightness": 30})

        self.assertEqual(len(bridge.commands), 1)

    async def test_the_reason_of_the_bridge_is_told(self) -> None:
        bridge, instance = await self.start(*device("Lamp", light()))
        bridge.failure = "device unreachable"

        with self.assertRaisesRegex(reeve.PluginError, "^Lamp did not take the command: device unreachable$"):
            await instance.command(self.lamp, {"light.isOn": True})

    async def test_the_lamps_of_one_device_have_numbers(self) -> None:
        await self.start(*device("Ceiling", light(), light()))

        self.assertEqual([found["friendlyName"] for found in self.reeve.devices.values()], ["Ceiling 1", "Ceiling 2"])

    async def test_a_lamp_without_power_is_offline(self) -> None:
        bridge, _ = await self.start(*device("Lamp", light(), connectivity()))

        bridge.change("lamp/zigbee_connectivity/2", status=simulator.AWAY)
        await self.reeve.until(lambda: not self.reeve.online[self.lamp])
        bridge.change("lamp/zigbee_connectivity/2", status=simulator.CONNECTED)
        await self.reeve.until(lambda: self.reeve.online[self.lamp])


class GroupTests(DeviceTests):
    async def test_a_room_and_a_zone(self) -> None:
        on = {"on": {"on": True}}
        bridge, instance = await self.start(
            *device("Red", light(**dimming(), **color(0.64, 0.33), **white(None)) | on),
            *device("White", light(**dimming(), **white(250)) | on),
            *device("Warm", light(**dimming(), **white(350)) | on),
            *device("Remote", button(1)),
            *group("Kitchen", "room", "red", "white", "warm", "remote"),
            *group("Corner", "zone", "red/light/1"),
            *group("Hall", "room", "remote"),
        )

        self.assertNotIn("hall", self.reeve.devices)
        self.assertNotIn("effect", self.reeve.devices["kitchen"])
        kitchen, corner = self.state("kitchen"), self.state("corner")
        self.assertEqual((kitchen["colorMode"], kitchen["colorTemperature"]), ("color_temp", 3333))
        self.assertEqual((corner["colorMode"], corner["color"]["red"]), ("rgb", 255))

        await instance.command("kitchen", {"light.brightness": 60, "light.transition": 2})
        await self.reeve.until(lambda: self.state("kitchen")["brightness"] == 60)
        await instance.command("corner", {"light.isOn": True})
        await self.reeve.until(lambda: self.state("corner")["isOn"])
        await instance.command("kitchen", {"light.isOn": False})
        await self.reeve.until(lambda: not self.state("kitchen")["isOn"])

        self.assertEqual(
            bridge.commands,
            [
                ("grouped_light/kitchen/lights", on | {"dimming": {"brightness": 60}, "dynamics": {"duration": 2000}}),
                ("grouped_light/corner/lights", on),
                ("grouped_light/kitchen/lights", {"on": {"on": False}}),
            ],
        )

    async def test_the_scenes_of_a_room(self) -> None:
        bridge, instance = await self.start(
            *device("Lamp", light(**dimming())),
            *group("Kitchen", "room", "lamp"),
            *group("Office", "room", "lamp"),
            scene("Relax", "kitchen", "dynamic_palette"),
            scene("Bright", "kitchen"),
            smart_scene("Natural light", "kitchen"),
            scene("Focus", "office"),
        )

        shown = self.reeve.devices["kitchen"]["effect"]
        self.assertEqual(
            (shown["displayName"], shown["allowedValues"]), ("Scene", ["Bright", "Natural light", "Relax"])
        )
        self.assertEqual(self.state("kitchen")["effect"], "Relax")
        self.assertIsNone(self.state("office").get("effect"))

        bridge.change("kitchen/relax", status={"active": "inactive"})
        await instance.command("kitchen", {"light.effect": effect("Bright"), "light.brightness": 20})
        await self.reeve.until(lambda: self.state("kitchen")["effect"] == "Bright")
        await instance.command("kitchen", {"light.effect": effect("Natural light")})
        await self.reeve.until(lambda: self.state("kitchen")["effect"] == "Natural light")

        self.assertEqual(
            bridge.commands,
            [
                ("scene/kitchen/bright", {"recall": {"action": "active", "dimming": {"brightness": 20}}}),
                ("smart_scene/kitchen/natural light", {"recall": {"action": "activate"}}),
            ],
        )


class PlugTests(DeviceTests):
    async def test_a_plug_is_an_outlet(self) -> None:
        bridge, instance = await self.start(*device("Heater", light(), connectivity(), archetype="plug"))
        plug = "heater/light/1"

        self.assertEqual(self.reeve.devices[plug]["deviceKind"], "outlet")
        await instance.command(plug, {"outlet.channels[0].isOn": True})
        await self.reeve.until(lambda: self.state(plug)["channels"][0]["isOn"])

        self.assertEqual(bridge.commands, [(f"light/{plug}", {"on": {"on": True}})])


class SensorTests(DeviceTests):
    async def test_a_motion_sensor(self) -> None:
        bridge, _ = await self.start(
            *device(
                "Hall",
                {"type": "motion", "enabled": True, "motion": {"motion_report": {"changed": CHANGED, "motion": False}}},
                {
                    "type": "temperature",
                    "enabled": True,
                    "temperature": {"temperature_report": {"changed": CHANGED, "temperature": 20.46}},
                },
                {
                    "type": "light_level",
                    "enabled": True,
                    "light": {"light_level_report": {"changed": CHANGED, "light_level": 20001}},
                },
                battery(15, "low"),
                connectivity(),
            )
        )

        self.assertEqual(list(self.reeve.devices), ["hall"])
        state = self.state("hall")
        self.assertEqual(
            [state[key] for key in ("motionDetected", "temperature", "illuminance", "batteryLevel", "batteryLow")],
            [False, 20.5, 100, 15, True],
        )
        bridge.change("hall/motion/1", motion={"motion_report": {"changed": CHANGED, "motion": True}})
        await self.reeve.until(lambda: self.state("hall")["motionDetected"])
        bridge.change("hall/motion/1", enabled=False)
        await self.reeve.until(lambda: self.state("hall").get("motionDetected") is None)

    async def test_a_camera(self) -> None:
        motion = {"motion_report": {"changed": CHANGED, "motion": True}}
        await self.start(*device("Camera", {"type": "camera_motion", "enabled": True, "motion": motion}))

        self.assertTrue(self.state("camera")["motionDetected"])

    async def test_a_contact_sensor(self) -> None:
        bridge, _ = await self.start(
            *device(
                "Door",
                {"type": "contact", "enabled": True, "contact_report": {"changed": CHANGED, "state": "contact"}},
                {"type": "tamper", "tamper_reports": []},
                battery(),
            )
        )

        state = self.state("door")
        self.assertEqual((state["contactOpen"], state["tamperDetected"], state["batteryLow"]), (False, False, False))
        bridge.change("door/contact/1", contact_report={"changed": CHANGED, "state": "no_contact"})
        await self.reeve.until(lambda: self.state("door")["contactOpen"])
        report = {"changed": CHANGED, "source": "battery_door", "state": "tampered"}
        bridge.change("door/tamper/2", tamper_reports=[report])
        await self.reeve.until(lambda: self.state("door")["tamperDetected"])


class ButtonTests(DeviceTests):
    def events(self) -> list[tuple[str, int, str | None]]:
        events = [request["event"] for request in self.reeve.asked("device.event")]
        return [(event["eventType"], event["payload"]["buttonIndex"], event["payload"].get("raw")) for event in events]

    async def test_a_dial_with_buttons(self) -> None:
        bridge, _ = await self.start(
            *device("Dial", button(2), button(1), {"type": "relative_rotary"}, battery(), connectivity())
        )
        source_id = "dial-buttons"

        self.assertEqual(self.reeve.devices[source_id]["deviceKind"], "sceneController")
        self.assertEqual(
            [channel["name"] for channel in self.reeve.devices[source_id]["channels"]], ["Button 1", "Button 2", "Dial"]
        )
        self.assertEqual(self.state(source_id)["batteryLevel"], 80)

        bridge.press("dial/button/2", "initial_press", "short_release")
        bridge.press("dial/button/1", "initial_press", "repeat", "long_press", "repeat", "long_release")
        rotation = {"direction": "counter_clock_wise", "steps": 30, "duration": 400}
        report = {"updated": CHANGED, "action": "start", "rotation": rotation}
        bridge.change("dial/relative_rotary/3", relative_rotary={"rotary_report": report})
        await self.reeve.until(lambda: len(self.events()) == 4)

        self.assertEqual(
            self.events(),
            [
                ("button.singleClick", 0, None),
                ("button.hold", 1, None),
                ("button.release", 1, None),
                ("raw", 2, "counter_clock_wise"),
            ],
        )
        self.assertIn('"steps": 30', self.reeve.asked("device.event")[-1]["rawPayload"])

    async def test_a_switch_that_tells_only_the_press_and_a_doorbell(self) -> None:
        bell = button(1, "initial_press", "short_release", "double_short_release") | {"type": "bell_button"}
        bridge, _ = await self.start(*device("Tap", button(1, "initial_press")), *device("Door", bell))

        self.assertEqual(self.reeve.devices["tap-buttons"]["availableEventTypes"], ["button.singleClick"])
        self.assertIn("button.doubleClick", self.reeve.devices["door-buttons"]["availableEventTypes"])
        bridge.press("tap/button/1", "initial_press")
        bridge.press("door/bell_button/1", "initial_press", "double_short_release")
        await self.reeve.until(lambda: len(self.events()) == 2)

        self.assertEqual(self.events(), [("button.singleClick", 0, None), ("button.doubleClick", 0, None)])
