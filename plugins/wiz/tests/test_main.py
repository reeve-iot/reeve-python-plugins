import asyncio
import errno
from unittest import mock

import pywizlight.bulb
import pywizlight.push_manager
import reeve

import devices
import simulator
from home import Home

LIGHT, OCCUPANCY = "a8bb5006033d-light", "a8bb5006033d-occupancy"
KEY = "00112233445566778899aabbccddeeff"


class Stranger(simulator.Device):
    """Speaks JSON over the same port, and nothing else about it is known."""

    def _answer(self, method: str, params: dict[str, object]) -> dict[str, object]:
        return {"result": {"hello": "world"}}


class WizTests(Home):
    def give_up_after(self, seconds: float) -> None:
        """The library waits 13 seconds for an answer, and trusts what was pushed for 33."""
        self.enterContext(mock.patch.object(pywizlight.bulb, "TIMEOUT", seconds))
        self.enterContext(mock.patch.object(pywizlight.bulb, "MAX_TIME_BETWEEN_PUSH", 0))

    async def test_a_change_at_the_device_is_pushed(self) -> None:
        device = simulator.ColorLight()
        await self.start(device)
        await self.reeve.until(lambda: device.phone)

        device.change(state=True, dimming=70)

        await self.reeve.until(lambda: self.reeve.states[LIGHT]["isOn"])
        self.assertEqual(self.reeve.states[LIGHT]["brightness"], 70)

    async def test_without_pushes_a_change_is_found_after_fifteen_seconds(self) -> None:
        in_use = OSError(errno.EADDRINUSE, "Address already in use")
        with mock.patch.object(pywizlight.push_manager, "create_udp_socket", side_effect=in_use):
            device = simulator.ColorLight()
            await self.start(device)
        device.change(state=True)
        before = self.reeve.states[LIGHT]["isOn"]

        await self.reeve.advance(15)

        self.assertFalse(before)
        self.assertTrue(self.reeve.states[LIGHT]["isOn"])

    async def test_without_pushes_a_command_shows_at_once_on_a_slow_device(self) -> None:
        self.enterContext(mock.patch.object(devices, "SETTLE_SECONDS", 0.2))
        with mock.patch.object(pywizlight.push_manager, "create_udp_socket", side_effect=OSError):
            device = simulator.ColorLight()
            light = await self.start(device)
        device.lag = 0.05

        await light.command(LIGHT, {"light.isOn": True})

        self.assertTrue(self.reeve.states[LIGHT]["isOn"])

    async def test_two_devices_share_the_port_for_pushes(self) -> None:
        lights = simulator.ColorLight("a8bb50000001"), simulator.ColorLight("a8bb50000002")
        first, _ = [await self.start(device) for device in lights]
        await first.stop()
        await self.reeve.until(lambda: lights[1].phone)

        lights[1].change(state=True)

        await self.reeve.until(lambda: self.reeve.states["a8bb50000002-light"]["isOn"])
        self.assertFalse(self.reeve.states["a8bb50000001-light"]["isOn"])

    async def test_a_device_without_power_is_offline_until_it_returns(self) -> None:
        device = simulator.ColorLight()
        light = await self.start(device)
        self.give_up_after(0.2)
        device.is_silent = True

        await self.reeve.advance(15)
        away, health = self.reeve.online[LIGHT], await light.call("health.get")
        device.is_silent = False
        await self.reeve.advance(15)

        self.assertFalse(away)
        self.assertEqual(health["status"], "Degraded")
        self.assertIn("WiZ color light 06033D cannot be reached: it does not answer", health["message"])
        self.assertTrue(self.reeve.online[LIGHT])
        self.assertEqual((await light.call("health.get"))["status"], "Healthy")

    async def test_a_push_brings_a_device_back_at_once(self) -> None:
        device = simulator.ColorLight()
        await self.start(device)
        with mock.patch.object(pywizlight.bulb, "TIMEOUT", 0.2):
            device.is_silent = True
            await self.reeve.advance(15)
        away = self.reeve.online[LIGHT]
        device.is_silent = False

        device.change(state=True)

        await self.reeve.until(lambda: self.reeve.online[LIGHT])
        self.assertFalse(away)
        self.assertTrue(self.reeve.states[LIGHT]["isOn"])

    async def test_a_command_to_a_device_without_power_fails(self) -> None:
        device = simulator.ColorLight()
        light = await self.start(device)
        self.give_up_after(0.2)
        device.is_silent = True

        with self.assertRaisesRegex(reeve.PluginError, "did not take the command: it does not answer"):
            await light.command(LIGHT, {"light.isOn": True})

    async def test_nothing_at_the_address_fails_the_start(self) -> None:
        device = simulator.ColorLight()
        address = await self.listen(device)
        device.close()
        await asyncio.sleep(0)

        with self.assertRaisesRegex(reeve.PluginError, "The WiZ device at 127.0.0.1 cannot be reached: .*refused"):
            await self.reeve.create(host=address).start()

    async def test_a_silent_device_fails_the_start(self) -> None:
        self.give_up_after(0.2)
        device = simulator.ColorLight()
        device.is_silent = True

        with self.assertRaisesRegex(reeve.PluginError, "at 127.0.0.1 cannot be reached: it does not answer"):
            await self.start(device)

    async def test_a_device_of_another_maker_fails_the_start(self) -> None:
        with self.assertRaisesRegex(reeve.PluginError, "does not answer like a WiZ device"):
            await self.start(Stranger())

    async def test_a_device_that_wants_signed_commands(self) -> None:
        device = simulator.ColorLight(key=KEY)
        light = await self.start(device, signing_key=KEY)

        await light.command(LIGHT, {"light.isOn": True})

        await self.reeve.until(lambda: self.reeve.states[LIGHT]["isOn"])
        self.assertEqual(device.commands, [{"state": True}])

    async def test_a_wrong_or_missing_signing_key_fails_the_command(self) -> None:
        for number, key in enumerate((None, "ff" * 16)):
            with self.subTest(key=key):
                mac = f"a8bb5000000{number}"
                device = simulator.ColorLight(mac, key=KEY)
                light = await self.start(device, signing_key=key)

                with self.assertRaisesRegex(reeve.PluginError, "did not take the command"):
                    await light.command(f"{mac}-light", {"light.isOn": True})

                self.assertFalse(device.pilot["state"])

    async def test_a_signing_key_that_is_not_one_fails_the_start(self) -> None:
        with self.assertRaisesRegex(reeve.PluginError, "The signing key is not a hexadecimal number"):
            await self.start(simulator.ColorLight(), signing_key="secret")

    async def test_a_motion_sensor_is_a_device_once_it_switched_the_light(self) -> None:
        device = simulator.ColorLight()
        await self.start(device)
        await self.reeve.until(lambda: device.phone)
        before = OCCUPANCY in self.reeve.devices

        device.change(state=True, src="pir")
        await self.reeve.until(lambda: self.reeve.states.get(OCCUPANCY, {}).get("occupancyDetected"))
        device.change(state=False, src="pir")
        await self.reeve.until(lambda: not self.reeve.states[OCCUPANCY]["occupancyDetected"])
        device.change(state=True, src="udp")
        await self.reeve.until(lambda: self.reeve.states[LIGHT]["isOn"])

        self.assertFalse(before)
        self.assertFalse(self.reeve.states[OCCUPANCY]["occupancyDetected"])

    async def test_a_scan_finds_what_no_instance_controls(self) -> None:
        new = simulator.ColorLight("d8a011000002")
        await self.listen(new)
        light = await self.start(simulator.ColorLight())

        first, second = await asyncio.gather(light.call("discovery.scan"), light.call("discovery.scan"))

        self.assertEqual(
            first["candidates"],
            [
                {
                    "type": "wiz",
                    "identifier": "d8a011000002",
                    "metadata": {
                        "name": "WiZ 000002",
                        "manufacturer": "WiZ",
                        "ip": "127.0.0.1",
                        "mac": "d8a011000002",
                        "oui": "D8A011",
                    },
                }
            ],
        )
        self.assertEqual(first, second)

    async def test_a_scan_leaves_out_a_device_that_has_an_instance(self) -> None:
        light = await self.start(simulator.ColorLight())

        self.assertEqual((await light.call("discovery.scan"))["candidates"], [])
