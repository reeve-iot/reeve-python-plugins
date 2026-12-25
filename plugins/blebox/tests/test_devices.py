import asyncio
import unittest
from types import SimpleNamespace as Fake
from unittest.mock import AsyncMock

import devices


def box(**features):
    return Fake(unique_id="abc", name="Hall", features=features)


def sensor(kind, value, **more):
    return Fake(device_class=kind, native_value=value, is_error=False, **more)


def cover(**more):
    values = {
        "current": 30,
        "is_position_inverted": True,
        "is_slider": True,
        "has_stop": True,
        "has_tilt": False,
        "is_calibrated": False,
        "tilt_current": None,
        "state": 1,
        "cover_type": None,
        "async_set_position": AsyncMock(),
        "async_stop": AsyncMock(),
    }
    return Fake(**values | more)


def command(device, **values):
    asyncio.run(device.command({key.replace("__", "."): value for key, value in values.items()}))


class DevicesTests(unittest.TestCase):
    def test_the_relays_of_a_box_are_channels_of_one_switch(self):
        relays = [
            Fake(name=None, is_on=on, async_turn_on=AsyncMock(), async_turn_off=AsyncMock()) for on in (True, False)
        ]
        [switch] = devices.of(box(switches=relays))

        asyncio.run(switch.command({"switch.channels[1].isOn": True}))

        self.assertEqual([channel["isOn"] for channel in switch.state()["channels"]], [True, False])
        relays[1].async_turn_on.assert_awaited_once()
        relays[0].async_turn_on.assert_not_awaited()

    def test_a_channel_the_box_does_not_have_is_refused(self):
        [switch] = devices.of(box(switches=[Fake(name=None, is_on=True)]))

        with self.assertRaises(devices.Unsupported):
            asyncio.run(switch.command({"switch.channels[1].isOn": True}))

    def test_a_cover_is_open_at_100_and_the_box_counts_the_other_way(self):
        blind = cover()
        [device] = devices.of(box(covers=[blind]))

        command(device, cover__position=80.0)

        self.assertEqual(device.state()["position"], 70)
        self.assertEqual(device.state()["state"], "opening")
        blind.async_set_position.assert_awaited_once_with(20)

    def test_a_cover_without_a_known_position_reports_none(self):
        [device] = devices.of(box(covers=[cover(current=-1)]))

        self.assertNotIn("position", device.state())

    def test_a_brightness_in_percent_becomes_the_value_of_the_light(self):
        light = Fake(
            index=None,
            is_on=True,
            brightness=128,
            color_mode=3,
            sensible_on_value="ff",
            apply_brightness=lambda value, brightness: (value, brightness),
            async_on=AsyncMock(),
            async_off=AsyncMock(),
        )
        [device] = devices.of(box(lights=[light]))

        command(device, light__isOn=True, light__brightness=100.0)
        command(device, light__brightness=0.0)

        self.assertEqual(device.state()["brightness"], 50)
        light.async_on.assert_awaited_once_with(("ff", 255))
        light.async_off.assert_awaited_once()

    def test_different_readings_share_a_sensor_and_equal_ones_do_not(self):
        found = devices.of(
            box(
                sensors=[
                    sensor("temperature", 21.5),
                    sensor("temperature", 4.0),
                    sensor("humidity", 40),
                    sensor("frequency", 50),
                ],
                binary_sensors=[Fake(device_class="moisture", state=True)],
            )
        )

        first, second = (device.state() for device in found)
        self.assertEqual((first["temperature"], first["humidity"], first["leakDetected"]), (21.5, 40, True))
        self.assertEqual(second["temperature"], 4.0)
        self.assertNotIn("humidity", second)

    def test_milliamperes_and_kilowatt_hours_become_the_units_of_reeve(self):
        [device] = devices.of(box(sensors=[sensor("current", 1500), sensor("forwardActiveEnergy", 2.5)]))

        self.assertEqual((device.state()["current"], device.state()["energy"]), (1.5, 2500))

    def test_a_broken_probe_reports_no_value(self):
        broken = sensor("temperature", -999)
        broken.is_error = True

        self.assertNotIn("temperature", devices.of(box(sensors=[broken]))[0].state())
