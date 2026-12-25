from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

import reeve
import reeve.devices
from aiowebostv import WebOsClient, WebOsTvState
from aiowebostv.exceptions import WebOsTvResponseTypeError
from reeve.devices import Value, enum, number, toggle
from reeve.records import DiscoveredMediaPlayerDevice, MediaPlayerDevice

LIVE_TV = "com.webos.app.livetv"

PLAYBACK = {"playing": "playing", "paused": "paused", "unloaded": "idle"}
"""What webOS says about the media of an app, and the state in Reeve."""


class Source(NamedTuple):
    id: str
    is_input: bool


class VolumeControl(NamedTuple):
    can_mute: bool
    can_set: bool


class Tv(reeve.devices.Device):
    """A webOS TV. While it is off it is reachable for Reeve, which would send it no command to switch on otherwise."""

    def __init__(
        self, source_id: str, name: str, client: WebOsClient, mac_addresses: Sequence[str], wake_address: str
    ) -> None:
        super().__init__(source_id, name)
        self.client = client
        self.mac_addresses = mac_addresses
        self.wake_address = wake_address
        self.is_let_in = True
        self.sources: dict[str, Source] = {}
        self.volume_control = VolumeControl(can_mute=True, can_set=True)

    def seen(self, state: WebOsTvState) -> None:
        """Keeps what the TV can do, because it does not tell that while it is off."""
        if state.is_on:
            self.sources = _sources(state)
            self.volume_control = _volume_control(state)

    def description(self) -> DiscoveredMediaPlayerDevice:
        volume = self.volume_control
        return {
            "deviceKind": "mediaPlayer",
            **self.identity,
            "isOn": toggle("power", "Power", controllable=True),
            "state": enum("playState", "State", ["off", "idle", "playing", "paused", "on"]),
            "volume": number(
                "volume", "Volume", controllable=volume.can_set, minimum=0, maximum=100, step=1, unit="percent"
            ),
            "isMuted": toggle("mute", "Muted", controllable=volume.can_mute),
            "source": enum("source", "Source", sorted(self.sources, key=str.casefold), controllable=True),
            "mediaTitle": {"stateKey": "channelName", "displayName": "Channel", "isControllable": False},
            "command": enum("command", "Playback", ["play", "pause", "stop", "next", "previous"], controllable=True),
        }

    def state(self) -> MediaPlayerDevice:
        tv = self.client.tv_state
        state: MediaPlayerDevice = {
            "type": "MediaPlayer",
            **self.identity,
            "online": self.is_let_in,
            "isOn": tv.is_on,
            "state": "off",
        }
        if tv.is_on:
            state["state"] = _playback(tv)
            state["volume"] = None if tv.volume is None or tv.volume < 0 else tv.volume
            state["isMuted"] = tv.muted
            state["source"] = _source(tv)
            state["mediaTitle"] = (tv.current_channel or {}).get("channelName")
        return state

    async def command(self, values: Mapping[str, Value]) -> None:
        try:
            for key, value in values.items():
                await self._set(key, value)
        except WebOsTvResponseTypeError as refused:
            answer: Any = refused.args[0]
            reason = answer if isinstance(answer, str) else answer["error"]
            raise reeve.PluginError(f"{self.name} did not take the command: {reason}") from refused

    async def _set(self, key: str, value: Value) -> None:
        client = self.client
        if key != "mediaplayer.isOn" and not client.tv_state.is_on:
            raise reeve.PluginError(f"{self.name} is off.", "INVALID_OPERATION")
        match key, value:
            case "mediaplayer.isOn", True:
                await self._wake()
            case "mediaplayer.isOn", False:
                await client.power_off()
            case "mediaplayer.volume", int() | float() if self.volume_control.can_set:
                await client.set_volume(round(value))
            case "mediaplayer.isMuted", bool() if self.volume_control.can_mute:
                await client.set_mute(value)
            case "mediaplayer.source", str() if source := self.sources.get(value):
                await (client.set_input(source.id) if source.is_input else client.launch_app(source.id))
            case "mediaplayer.command", "play":
                await client.play()
            case "mediaplayer.command", "pause":
                await client.pause()
            case "mediaplayer.command", "stop":
                await client.stop()
            case "mediaplayer.command", "next":
                await (client.channel_up() if self._shows_channels else client.fast_forward())
            case "mediaplayer.command", "previous":
                await (client.channel_down() if self._shows_channels else client.rewind())
            case _:
                raise self.cannot_set(key)

    @property
    def _shows_channels(self) -> bool:
        return self.client.tv_state.current_app_id == LIVE_TV

    async def _wake(self) -> None:
        if self.client.tv_state.is_on:
            return
        mac_addresses = list(self.client.mac_addresses.values()) or self.mac_addresses
        if not mac_addresses:
            raise reeve.PluginError(
                f"{self.name} did not tell its hardware address, so it cannot be switched on over the network.",
                "NOT_SUPPORTED",
            )
        await self.client.turn_on(mac_addresses, broadcast_address=self.wake_address)


def _sources(tv: WebOsTvState) -> dict[str, Source]:
    """The apps and the inputs by their names. An input wins over an app with the same name."""
    sources = {app["title"]: Source(app["id"], is_input=False) for app in tv.apps.values()}
    sources |= {source["label"]: Source(source["id"], is_input=True) for source in tv.inputs.values()}
    if LIVE_TV not in tv.apps and LIVE_TV not in tv.inputs:
        sources["Live TV"] = Source(LIVE_TV, is_input=False)
    return sources


def _source(tv: WebOsTvState) -> str | None:
    current = tv.current_app_id
    if current in tv.inputs:
        return tv.inputs[current]["label"]
    if current in tv.apps:
        return tv.apps[current]["title"]
    return "Live TV" if current == LIVE_TV else None


def _volume_control(tv: WebOsTvState) -> VolumeControl:
    """What the sound output takes. The speaker of the TV takes a volume always, others say it in their own ways."""
    status = tv.volume_status
    if tv.sound_output == "external_speaker":
        return VolumeControl(can_mute=True, can_set=False)
    if tv.sound_output == "lineout" or tv.volume == -1:
        return VolumeControl(can_mute=False, can_set=False)
    is_tv_speaker = status.get("soundOutput", "").startswith("tv_")
    can_set = is_tv_speaker or status.get("volumeSyncable", status.get("supportvolume", True))
    return VolumeControl(can_mute=True, can_set=bool(can_set))


def _playback(tv: WebOsTvState) -> str:
    """The state of the media in the foreground, or `on` when the app does not say it."""
    states = [PLAYBACK[state] for media in tv.media_state if (state := media.get("playState")) in PLAYBACK]
    return states[-1] if states else "on"
