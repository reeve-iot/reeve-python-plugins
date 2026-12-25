import unittest
from typing import Any

import reeve
from reeve.testing import Harness, Instance

import simulator
from main import FritzBox

THERMOSTAT, PLUG, LAMP, BLIND = "11960 0000001", "08761 0000002", "12345-1", "14276 0000004-1"
REMOTE, WINDOW, REPEATER = "09995 0000005", "11324 0000006-1", "11657 0000007"
ROUTINE = "trg303e4f-41979A02D"


def token(value: str) -> dict[str, str]:
    return {"kind": "Enum", "tokenValue": value}


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(FritzBox, "reeve-plugin.json"))

    async def start(self, *devices: simulator.Device, **options: Any) -> Instance:
        self.box = simulator.Box(devices=list(devices), **options)
        await self.box.listen()
        self.addAsyncCleanup(self.box.close)
        instance = self.reeve.create(**self.box.configuration)
        await instance.start()
        return instance

    def values(self, source_id: str, *members: str) -> list[Any]:
        return [self.reeve.states[source_id].get(member) for member in members]

    def properties(self, source_id: str) -> dict[str, Any]:
        return {item["key"]: item["currentValue"] for item in self.reeve.states[source_id]["unmappedProperties"]}


class ThermostatTests(DeviceTests):
    async def test_it_reports_what_the_box_knows(self) -> None:
        await self.start(simulator.thermostat())

        described = self.reeve.devices[THERMOSTAT]
        self.assertEqual((described["deviceKind"], described["friendlyName"]), ("climate", "Büro"))
        target = described["targetTemperature"]
        self.assertEqual((target["minValue"], target["maxValue"], target["step"]), (8, 28, 0.5))
        self.assertEqual(self.values(THERMOSTAT, "currentTemperature", "targetTemperature"), [21.5, 21])
        self.assertEqual(self.values(THERMOSTAT, "ecoTemperature", "comfortTemperature"), [17, 21])
        self.assertEqual(self.values(THERMOSTAT, "mode", "preset", "awayMode"), ["heat", "comfort", "disabled"])
        self.assertEqual(self.values(THERMOSTAT, "childLock", "batteryLevel", "batteryLow"), ["locked", 70, False])
        self.assertEqual(self.properties(THERMOSTAT), {"windowOpen": "false"})

    async def test_its_modes(self) -> None:
        cases: list[tuple[dict[str, Any], list[Any]]] = [
            ({"tsoll": 253}, ["system_off", None, None, "disabled"]),
            ({"tsoll": 254}, ["heat", "boost", None, "disabled"]),
            ({"tsoll": 34}, ["heat", "eco", 17, "disabled"]),
            ({"tsoll": 40}, ["heat", None, 20, "disabled"]),
            ({"boostactive": 1, "tsoll": 254}, ["heat", "boost", None, "disabled"]),
            ({"summeractive": 1, "tsoll": 253}, ["system_off", None, None, "disabled"]),
            ({"holidayactive": 1, "tsoll": 32}, ["heat", None, 16, "enabled"]),
        ]
        instance = await self.start(simulator.thermostat())
        for hkr, expected in cases:
            with self.subTest(hkr=hkr):
                self.box.devices = [simulator.thermostat(windowopenactiv=1, **hkr)]
                await self.reeve.advance(30)
                self.assertEqual(self.values(THERMOSTAT, "mode", "preset", "targetTemperature", "awayMode"), expected)
                self.assertEqual(self.properties(THERMOSTAT), {"windowOpen": "true"})
        await instance.stop()

    async def test_every_command(self) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            ({"climate.targetTemperature": 19.5}, "39"),
            ({"climate.mode": token("system_off")}, "253"),
            ({"climate.preset": token("eco")}, "34"),
            ({"climate.preset": token("comfort")}, "42"),
            ({"climate.preset": token("boost")}, "254"),
            ({"climate.targetTemperature": 8}, "16"),
            ({"climate.targetTemperature": 28, "climate.mode": token("heat")}, "56"),
        ]
        instance = await self.start(simulator.thermostat())
        for values, expected in cases:
            with self.subTest(values=values):
                await instance.command(THERMOSTAT, values)
                self.assertEqual(self.box.sent("sethkrtsoll")[-1], {"ain": THERMOSTAT, "param": expected})
        self.assertEqual(self.values(THERMOSTAT, "targetTemperature"), [28])

    async def test_heat_brings_a_closed_valve_back_to_its_schedule(self) -> None:
        for next_halves, expected in ((34, "42"), (42, "34")):
            with self.subTest(next_halves=next_halves):
                closed = simulator.thermostat(tsoll=253)
                closed.parts["hkr"]["nextchange"]["tchange"] = next_halves
                instance = await self.start(closed)
                await instance.command(THERMOSTAT, {"climate.mode": token("heat")})
                await instance.command(THERMOSTAT, {"climate.mode": token("heat")})
                self.assertEqual([sent["param"] for sent in self.box.sent("sethkrtsoll")], [expected])
                await instance.stop()

    async def test_it_says_why_it_cannot_be_controlled(self) -> None:
        cases: dict[str, dict[str, Any]] = {
            "holiday": {"holidayactive": 1},
            "summer": {"summeractive": 1},
            "locked": {"lock": 1},
        }
        for reason, hkr in cases.items():
            with self.subTest(hkr=hkr):
                instance = await self.start(simulator.thermostat(**hkr))
                with self.assertRaisesRegex(reeve.PluginError, reason):
                    await instance.command(THERMOSTAT, {"climate.targetTemperature": 20})
                self.assertEqual(self.box.sent("sethkrtsoll"), [])
                await instance.stop()

    async def test_a_group_has_no_battery(self) -> None:
        group = simulator.thermostat("grp303E4F-3F7D9BE07")
        group.is_group, group.functions = True, simulator.THERMOSTAT
        group.parts = {"hkr": group.parts["hkr"]}
        await self.start(group)

        self.assertNotIn("batteryLevel", self.reeve.devices[group.ain])
        self.assertEqual(self.values(group.ain, "currentTemperature", "targetTemperature"), [21.5, 21])


class PlugTests(DeviceTests):
    async def test_it_measures_and_switches(self) -> None:
        instance = await self.start(simulator.plug())

        self.assertEqual(self.reeve.devices[PLUG]["deviceKind"], "outlet")
        self.assertEqual(
            self.reeve.states[PLUG]["power"], {"power": 115.5, "energy": 7070, "voltage": 230, "current": 0.502}
        )
        self.assertEqual(self.values(PLUG, "childLock"), ["unlocked"])
        self.assertEqual(self.properties(PLUG), {"temperature": "28.5"})
        for is_on, command in ((False, "setswitchoff"), (True, "setswitchon")):
            await instance.command(PLUG, {"outlet.channels[0].isOn": is_on})
            self.assertEqual(self.box.sent(command), [{"ain": PLUG}])
            self.assertEqual(self.reeve.states[PLUG]["channels"][0]["isOn"], is_on)

    async def test_a_locked_one_is_not_switched(self) -> None:
        plug = simulator.plug()
        plug.parts["switch"]["lock"] = 1
        instance = await self.start(plug)

        with self.assertRaisesRegex(reeve.PluginError, "Washing machine is locked for apps"):
            await instance.command(PLUG, {"outlet.channels[0].isOn": False})

        self.assertEqual(self.box.sent("setswitchoff"), [])

    async def test_one_that_was_pulled_out_is_away(self) -> None:
        await self.start(simulator.plug())
        self.assertTrue(self.reeve.online[PLUG])

        self.box.devices = [simulator.plug(voltage=0, power=0, energy=0)]
        await self.reeve.advance(30)

        self.assertFalse(self.reeve.online[PLUG])


class LightTests(DeviceTests):
    async def test_it_reports_what_it_shows(self) -> None:
        await self.start(simulator.lamp())

        temperature = self.reeve.devices[LAMP]["colorTemperature"]
        self.assertEqual((temperature["minValue"], temperature["maxValue"]), (2700, 6500))
        self.assertEqual(self.values(LAMP, "isOn", "brightness", "colorMode"), [True, 50, "rgb"])
        self.assertEqual(self.values(LAMP, "color"), [{"red": 0, "green": 0, "blue": 255}])

    async def test_every_command(self) -> None:
        instance = await self.start(simulator.lamp())

        await instance.command(LAMP, {"light.isOn": False})
        self.assertEqual(self.values(LAMP, "isOn"), [False])
        await instance.command(LAMP, {"light.brightness": 80})
        self.assertEqual(self.values(LAMP, "isOn", "brightness"), [True, 80])
        await instance.command(LAMP, {"light.brightness": 0})
        self.assertEqual(self.values(LAMP, "isOn", "brightness"), [False, 80])
        await instance.command(LAMP, {"light.isOn": True, "light.colorTemperature": 3000})
        self.assertEqual(self.values(LAMP, "isOn", "colorMode", "colorTemperature"), [True, "color_temp", 3000])
        green = {"red": 0, "green": 255, "blue": 0}
        await instance.command(LAMP, {"light.color": green})
        self.assertEqual(self.values(LAMP, "colorMode", "color"), ["rgb", green])
        self.assertEqual(len(self.box.sent("getcolordefaults")), 2)

    async def test_one_with_few_colours_gets_the_nearest(self) -> None:
        instance = await self.start(simulator.lamp(can_all_colors=False))

        await instance.command(LAMP, {"light.color": {"red": 255, "green": 20, "blue": 0}})

        self.assertEqual(self.box.sent("setcolor"), [{"ain": LAMP, "hue": "358", "saturation": "180", "duration": "0"}])

    async def test_one_without_colours_or_levels(self) -> None:
        plain = simulator.Device(LAMP, "Lamp", simulator.LAMP | simulator.SWITCHABLE, {"simpleonoff": {"state": 0}})
        instance = await self.start(plain)

        self.assertEqual(self.reeve.devices[LAMP].keys() & {"brightness", "color", "colorTemperature"}, set())
        with self.assertRaises(reeve.PluginError):
            await instance.command(LAMP, {"light.brightness": 40})
        await instance.command(LAMP, {"light.isOn": True})
        self.assertEqual(self.values(LAMP, "isOn"), [True])


class BlindTests(DeviceTests):
    async def test_the_position_counts_how_far_it_is_open(self) -> None:
        instance = await self.start(simulator.blind())

        self.assertEqual(self.values(BLIND, "position", "state", "deviceClass"), [70, "open", "blind"])
        await instance.command(BLIND, {"cover.position": 25})
        self.assertEqual(self.box.sent("setlevelpercentage"), [{"ain": BLIND, "level": "75"}])
        self.assertEqual(self.values(BLIND, "position"), [25])
        for state, position in (("close", 0), ("stop", 0), ("open", 100)):
            await instance.command(BLIND, {"cover.state": token(state)})
            self.assertEqual(self.box.sent("setblind")[-1], {"ain": BLIND, "target": state})
            self.assertEqual(self.values(BLIND, "position"), [position])


class ButtonTests(DeviceTests):
    async def test_a_press_is_an_event_once(self) -> None:
        remote = simulator.buttons()
        await self.start(remote)

        described = self.reeve.devices[REMOTE]
        self.assertEqual([channel["name"] for channel in described["channels"]], ["Top right", "Bottom right"])
        self.assertEqual(self.values(REMOTE, "batteryLevel", "batteryLow"), [90, False])
        self.assertEqual(self.values(f"{REMOTE}-sensor", "temperature", "humidity"), [23, 44])
        remote.buttons[f"{REMOTE}-2"]["lastpressedtimestamp"] = 1767225600
        await self.reeve.advance(60)

        [event] = self.reeve.asked("device.event")
        self.assertEqual(event["sourceId"], REMOTE)
        self.assertEqual(event["event"]["eventType"], "button.singleClick")
        self.assertEqual(event["event"]["payload"], {"buttonIndex": 1})
        self.assertEqual(event["event"]["occurredAtUtc"], "2026-01-01T00:00:00+00:00")

    async def test_a_press_from_before_is_none(self) -> None:
        remote = simulator.buttons()
        remote.buttons[f"{REMOTE}-1"]["lastpressedtimestamp"] = 1767225600
        await self.start(remote)
        await self.box.close()
        await self.reeve.advance(30)
        remote.buttons[f"{REMOTE}-1"]["lastpressedtimestamp"] = 1767225700
        await self.box.listen()
        await self.reeve.advance(30)

        self.assertTrue(self.reeve.online[REMOTE])
        self.assertEqual(self.reeve.asked("device.event"), [])


class SensorTests(DeviceTests):
    async def test_a_contact_has_the_battery_of_its_device(self) -> None:
        await self.start(*simulator.contact())

        self.assertEqual(list(self.reeve.devices), [WINDOW])
        self.assertEqual(self.values(WINDOW, "contactOpen", "batteryLevel", "batteryLow"), [True, 80, False])

    async def test_a_repeater_measures_the_temperature(self) -> None:
        await self.start(simulator.repeater())

        self.assertEqual(
            self.reeve.devices[REPEATER].keys() - {"deviceKind", "sourceId", "friendlyName"}, {"temperature"}
        )
        self.assertEqual(self.values(REPEATER, "temperature"), [19.5])

    async def test_a_meter_without_a_switch(self) -> None:
        meter = simulator.plug()
        meter.functions = simulator.METER | simulator.TEMPERATURE
        meter.parts = {
            "powermeter": {"voltage": "", "power": 230000, "energy": 1500},
            "temperature": {"celsius": 200, "offset": 0},
        }
        await self.start(meter)

        self.assertEqual(self.values(PLUG, "type", "power", "energy", "voltage"), ["Sensor", 230, 1500, None])


class RoutineTests(DeviceTests):
    async def test_one_is_a_switch(self) -> None:
        instance = await self.start(routines={ROUTINE: {"name": "Night", "@active": 1}})

        self.assertEqual(self.reeve.devices[ROUTINE]["deviceKind"], "switch")
        self.assertTrue(self.reeve.states[ROUTINE]["channels"][0]["isOn"])
        for is_on in (False, True):
            await instance.command(ROUTINE, {"switch.channels[0].isOn": is_on})
            self.assertEqual(self.box.sent("settriggeractive")[-1], {"ain": ROUTINE, "active": str(int(is_on))})
            self.assertEqual(self.reeve.states[ROUTINE]["channels"][0]["isOn"], is_on)

    async def test_an_older_box_has_none(self) -> None:
        await self.start(simulator.repeater(), routines=None)
        await self.reeve.advance(60)

        self.assertEqual(list(self.reeve.devices), [REPEATER])
        self.assertEqual(len(self.box.sent("gettriggerlistinfos")), 1)


class ComingAndGoingTests(DeviceTests):
    async def test_devices_come_and_go(self) -> None:
        plug, remote = simulator.plug(), simulator.buttons()
        remote.is_present = False
        await self.start(plug, remote)
        self.assertEqual(self.reeve.online, {PLUG: True, REMOTE: False, f"{REMOTE}-sensor": False})

        plug.is_present, remote.is_present = False, True
        self.box.devices.append(simulator.repeater())
        await self.reeve.advance(30)
        self.assertEqual([self.reeve.online[ain] for ain in (PLUG, REMOTE, REPEATER)], [False, True, True])
        self.assertEqual(len(self.reeve.devices[REMOTE]["channels"]), 2)

        self.box.devices = [plug]
        plug.is_present = True
        await self.reeve.advance(30)
        self.assertEqual([self.reeve.online[ain] for ain in (PLUG, REMOTE, REPEATER)], [True, False, False])

    async def test_a_command_for_one_that_is_away_fails_with_a_text(self) -> None:
        plug = simulator.plug()
        instance = await self.start(plug)
        plug.is_present = False

        with self.assertRaisesRegex(reeve.PluginError, "cannot do this with the device"):
            await instance.command(PLUG, {"outlet.channels[0].isOn": False})
