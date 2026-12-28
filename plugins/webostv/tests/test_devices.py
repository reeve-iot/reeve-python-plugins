import unittest
from typing import Any

import reeve
from reeve.testing import Harness, Instance

import simulator
from main import WebOsTv
from simulator import DEVICE_ID, INFO, LIVE_TV, Tv, magic_packet

POWER_ON, POWER_OFF = {"mediaplayer.isOn": True}, {"mediaplayer.isOn": False}
MACS = f"{simulator.WIRED_MAC},{simulator.WIFI_MAC}"


def source(name: str) -> dict[str, Any]:
    return {"mediaplayer.source": {"kind": "OpenEnum", "textValue": name}}


def playback(token: str) -> dict[str, Any]:
    return {"mediaplayer.command": {"kind": "Enum", "tokenValue": token}}


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reeve = await self.enterAsyncContext(Harness(WebOsTv, "reeve-plugin.json"))
        self.reeve.answer("host.info", INFO)
        self.reeve.answer("settings.config.get", {"config": {}})

    async def start(self, tv: Tv, *, is_on: bool = True, **configuration: Any) -> Instance:
        if is_on:
            await tv.switch_on()
        self.addAsyncCleanup(tv.switch_off)
        fields = {"host": "127.0.0.1", "clientKey": tv.key(), "deviceId": DEVICE_ID, "name": "LG webOS TV OLED"}
        fields["certificate"] = tv.certificate.fingerprint if tv.has_wss else ""
        instance = self.reeve.create(**(fields | configuration))
        await instance.start()
        return instance

    def values(self, *members: str) -> tuple[Any, ...]:
        return tuple(self.reeve.states[DEVICE_ID].get(member) for member in members)

    async def shows(self, member: str, value: Any) -> None:
        await self.reeve.until(lambda: self.values(member) == (value,))

    async def refused(self, instance: Instance, command: dict[str, Any], text: str, code: str) -> None:
        with self.assertRaisesRegex(reeve.PluginError, text) as failure:
            await instance.command(DEVICE_ID, command)
        self.assertEqual(failure.exception.code, code)

    async def test_a_tv_is_one_media_player(self) -> None:
        for has_wss in (True, False):
            with self.subTest(has_wss=has_wss):
                tv = Tv(has_wss=has_wss)
                instance = await self.start(tv)

                self.assertEqual(list(self.reeve.devices), [DEVICE_ID])
                device = self.reeve.devices[DEVICE_ID]
                self.assertEqual((device["deviceKind"], device["friendlyName"]), ("mediaPlayer", "LG webOS TV OLED"))
                self.assertEqual(
                    device["source"]["allowedValues"], ["HDMI 2", "Live TV", "Netflix", "PlayStation", "YouTube"]
                )
                self.assertEqual(
                    self.values("isOn", "state", "volume", "isMuted", "source", "mediaTitle"),
                    (True, "on", 12, False, "Netflix", None),
                )
                await instance.stop()
                await tv.switch_off()

    async def test_the_remote_control_shows_at_once(self) -> None:
        tv = Tv()
        await self.start(tv)

        await tv.change(simulator.VOLUME, volumeStatus={"volume": 30, "soundOutput": "tv_speaker"})
        await self.shows("volume", 30)
        await tv.change(simulator.MUTE, mute=True)
        await self.shows("isMuted", True)
        await tv.change(simulator.APP, appId="com.webos.app.hdmi1")
        await self.shows("source", "PlayStation")
        await tv.change(simulator.APP, appId="com.webos.app.home")
        await self.shows("source", None)
        await tv.change(simulator.POWER, state="Active Standby")
        await self.shows("state", "off")

        self.assertFalse(self.reeve.states[DEVICE_ID]["isOn"])
        self.assertTrue(self.reeve.online[DEVICE_ID])

    async def test_volume_and_mute(self) -> None:
        tv = Tv()
        instance = await self.start(tv)

        await instance.command(DEVICE_ID, {"mediaplayer.volume": 25.4})
        await instance.command(DEVICE_ID, {"mediaplayer.isMuted": True})
        await self.shows("isMuted", True)

        self.assertEqual(self.values("volume"), (25,))
        self.assertEqual(tv.commands, [("audio/setVolume", {"volume": 25}), ("audio/setMute", {"mute": True})])

    async def test_the_volume_that_a_sound_output_takes(self) -> None:
        for sound_output, status, can_mute, can_set in (
            ("tv_speaker", {"volume": 5, "soundOutput": "tv_speaker"}, True, True),
            ("external_arc", {"volume": 5, "soundOutput": "external_arc", "volumeSyncable": False}, True, False),
            ("external_arc", {"volume": 5, "soundOutput": "external_arc", "volumeSyncable": True}, True, True),
            ("bt_soundbar", {"volume": 5, "supportvolume": False}, True, False),
            ("external_speaker", {"volume": 5}, True, False),
            ("external_optical", {"volume": -1}, False, False),
            ("lineout", {"volume": 5}, False, False),
        ):
            with self.subTest(sound_output=sound_output, status=status):
                tv = Tv()
                tv.states[simulator.SOUND_OUTPUT] = {"soundOutput": sound_output}
                tv.states[simulator.VOLUME] = {"volumeStatus": status}
                instance = await self.start(tv)

                device = self.reeve.devices[DEVICE_ID]
                self.assertEqual(
                    (device["isMuted"]["isControllable"], device["volume"]["isControllable"]), (can_mute, can_set)
                )
                self.assertEqual(self.values("volume"), (5 if status["volume"] == 5 else None,))
                if not can_set:
                    await self.refused(instance, {"mediaplayer.volume": 9}, "cannot be set", "NOT_SUPPORTED")
                if not can_mute:
                    await self.refused(instance, {"mediaplayer.isMuted": True}, "cannot be set", "NOT_SUPPORTED")
                await instance.stop()
                await tv.switch_off()

    async def test_an_app_and_an_input_are_sources(self) -> None:
        tv = Tv()
        instance = await self.start(tv)

        await instance.command(DEVICE_ID, source("YouTube"))
        await self.shows("source", "YouTube")
        await instance.command(DEVICE_ID, source("HDMI 2"))
        await self.shows("source", "HDMI 2")

        self.assertEqual(
            tv.commands,
            [("system.launcher/launch", {"id": "youtube.leanback.v4"}), ("tv/switchInput", {"inputId": "HDMI_2"})],
        )
        await self.refused(instance, source("Betamax"), "cannot be set", "NOT_SUPPORTED")

    async def test_live_tv_is_a_source_also_when_the_tv_does_not_list_it(self) -> None:
        tv = Tv()
        tv.states[simulator.APPS] = {"launchPoints": simulator.APP_LIST[:2]}
        instance = await self.start(tv)

        await instance.command(DEVICE_ID, source("Live TV"))
        await self.shows("source", "Live TV")

        self.assertEqual(tv.commands, [("system.launcher/launch", {"id": LIVE_TV})])

    async def test_an_app_that_is_installed_becomes_a_source(self) -> None:
        tv = Tv()
        await self.start(tv)

        await tv.change(simulator.APPS, change="added", id="plex", title="Plex")
        await self.reeve.until(lambda: "Plex" in self.reeve.devices[DEVICE_ID]["source"]["allowedValues"])

    async def test_the_playback_of_an_app(self) -> None:
        tv = Tv()
        instance = await self.start(tv)

        for token, state in (("play", "playing"), ("pause", "paused"), ("stop", "idle")):
            await instance.command(DEVICE_ID, playback(token))
            await self.shows("state", state)
        await instance.command(DEVICE_ID, playback("next"))
        await instance.command(DEVICE_ID, playback("previous"))

        self.assertEqual(
            [uri for uri, _ in tv.commands],
            [f"media.controls/{name}" for name in ("play", "pause", "stop", "fastForward", "rewind")],
        )

    async def test_the_channels_of_live_tv(self) -> None:
        tv = Tv()
        tv.states[simulator.APP] = {"appId": LIVE_TV}
        instance = await self.start(tv)
        before = self.values("source", "mediaTitle")

        await instance.command(DEVICE_ID, playback("next"))
        await self.shows("mediaTitle", "Sport")
        await instance.command(DEVICE_ID, playback("previous"))
        await self.shows("mediaTitle", "News")

        self.assertEqual(before, ("Live TV", "News"))
        self.assertEqual([uri for uri, _ in tv.commands], ["tv/channelUp", "tv/channelDown"])

    async def test_a_tv_is_switched_off_and_on(self) -> None:
        tv = Tv()
        instance = await self.start(tv)
        described = self.reeve.devices[DEVICE_ID]

        await instance.command(DEVICE_ID, POWER_OFF)
        await self.shows("isOn", False)
        await tv.switch_off()
        await self.reeve.advance(10)
        await self.refused(instance, {"mediaplayer.volume": 5}, "is off", "INVALID_OPERATION")
        transport = await simulator.Network(tv).listen()
        self.addCleanup(transport.close)
        await instance.command(DEVICE_ID, POWER_ON)
        still_off = self.values("isOn", "state")
        await tv.switch_on()
        await self.reeve.advance(10)

        self.assertEqual(tv.commands, [("system/turnOff", {})])
        self.assertEqual(simulator.WOKEN, ["255.255.255.255"] * 6)
        self.assertEqual(tv.packets, [magic_packet(simulator.WIRED_MAC), magic_packet(simulator.WIFI_MAC)] * 3)
        self.assertEqual(still_off, (False, "off"))
        self.assertEqual(self.values("isOn", "source"), (True, "Netflix"))
        self.assertEqual(self.reeve.devices[DEVICE_ID], described)
        self.assertEqual(self.reeve.asked("device.availability"), [])

    async def test_a_tv_that_was_off_since_the_start_is_switched_on_with_what_the_pairing_told(self) -> None:
        tv = Tv()
        instance = await self.start(tv, is_on=False, mac=MACS, wakeAddress="192.0.2.255")
        transport = await simulator.Network(tv).listen()
        self.addCleanup(transport.close)

        await instance.command(DEVICE_ID, POWER_ON)

        self.assertEqual(set(simulator.WOKEN), {"192.0.2.255"})
        self.assertEqual(tv.packets, [magic_packet(simulator.WIRED_MAC), magic_packet(simulator.WIFI_MAC)] * 3)

    async def test_a_tv_that_told_no_hardware_address_cannot_be_switched_on(self) -> None:
        tv = Tv()
        tv.interfaces = {}
        instance = await self.start(tv)
        await tv.switch_off()
        await self.reeve.advance(10)

        await self.refused(instance, POWER_ON, "did not tell its hardware address", "NOT_SUPPORTED")

    async def test_a_tv_that_is_on_is_not_woken(self) -> None:
        tv = Tv()
        instance = await self.start(tv)

        await instance.command(DEVICE_ID, POWER_ON)

        self.assertEqual((simulator.WOKEN, tv.commands), ([], []))

    async def test_a_command_that_the_tv_refuses(self) -> None:
        tv = Tv()
        tv.refuses = {
            "media.controls/play": "500 Application error",
            "media.controls/pause": "404 no such service or method",
        }
        instance = await self.start(tv)

        await self.refused(instance, playback("play"), "did not take the command: 500 Application error$", "FAILED")
        await self.refused(instance, playback("pause"), "did not take the command: 404 no such service", "FAILED")
