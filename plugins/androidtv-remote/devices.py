import asyncio
from collections.abc import Callable, Mapping

import reeve
import reeve.devices
from androidtvremote2 import AndroidTVRemote, VolumeInfo
from reeve.devices import Value, enum, number, toggle
from reeve.records import DiscoveredMediaPlayerDevice, MediaPlayerDevice

ANSWER_SECONDS = 5

KEYS = {
    "play": "MEDIA_PLAY",
    "pause": "MEDIA_PAUSE",
    "stop": "MEDIA_STOP",
    "next": "MEDIA_NEXT",
    "previous": "MEDIA_PREVIOUS",
}


class Tv(reeve.devices.Device):
    """An Android TV. There is no command for a volume or for on and off, only the keys of a remote control.

    So a command presses a key and waits until the TV reports what came of it.
    """

    remote: AndroidTVRemote

    def __init__(self, source_id: str, name: str, apps: Mapping[str, str]) -> None:
        super().__init__(source_id, name)
        self.apps = apps
        self.is_connected = False
        self.volume: VolumeInfo | None = None
        """What the TV said last. It says that again after each connection."""
        self._changed = asyncio.Event()
        self._one_command = asyncio.Lock()

    def use(self, remote: AndroidTVRemote) -> None:
        self.remote = remote
        remote.add_is_on_updated_callback(lambda _: self._changed.set())
        remote.add_volume_info_updated_callback(self._volume_changed)

    def _volume_changed(self, volume: VolumeInfo) -> None:
        self.volume = volume
        self._changed.set()

    def disconnected(self) -> None:
        self.is_connected = False
        self._changed.set()

    @property
    def has_volume(self) -> bool:
        """A TV that leaves the volume to an amplifier has none. One that said nothing yet mostly has."""
        return self.volume is None or self.volume["max"] > 0

    def description(self) -> DiscoveredMediaPlayerDevice:
        return {
            "deviceKind": "mediaPlayer",
            **self.identity,
            "isOn": toggle("power", "Power", controllable=True),
            "state": enum("state", "State", ["off", "on"]),
            "volume": number(
                "volume", "Volume", controllable=self.has_volume, minimum=0, maximum=100, step=1, unit="percent"
            ),
            "isMuted": toggle("muted", "Muted", controllable=self.has_volume),
            "source": enum("app", "App", sorted(self.apps, key=str.casefold), controllable=True),
            "command": enum("key", "Playback", list(KEYS), controllable=True),
        }

    def state(self) -> MediaPlayerDevice:
        is_on = bool(self.remote.is_on)
        state: MediaPlayerDevice = {
            "type": "MediaPlayer",
            **self.identity,
            "online": self.is_connected,
            "isOn": is_on,
            "state": "on" if is_on else "off",
        }
        if is_on:
            if self.volume is not None and self.has_volume:
                state["volume"] = round(100 * self.volume["level"] / self.volume["max"])
                state["isMuted"] = self.volume["muted"]
            app = self.remote.current_app
            state["source"] = next((name for name, id in self.apps.items() if id == app), app) or None
        return state

    async def command(self, values: Mapping[str, Value]) -> None:
        async with self._one_command:
            for key, value in values.items():
                if not self.is_connected:
                    raise reeve.PluginError(
                        f"{self.name} is not connected. Without its network not even switching on works.",
                        "INVALID_OPERATION",
                    )
                await self._set(key, value)

    async def _set(self, key: str, value: Value) -> None:
        match key, value:
            case "mediaplayer.isOn", bool():
                if self.remote.is_on != value:
                    await self._press("POWER", lambda: bool(self.remote.is_on) == value)
            case "mediaplayer.volume", int() | float() if self.has_volume:
                await self._set_volume(value)
            case "mediaplayer.isMuted", bool() if self.has_volume:
                if self._known_volume["muted"] != value:
                    await self._press("VOLUME_MUTE", lambda: self._known_volume["muted"] == value)
            case "mediaplayer.source", str() if value in self.apps or "." in value:
                self.remote.send_launch_app_command(self.apps.get(value, value))
            case "mediaplayer.command", str() if value in KEYS:
                self.remote.send_key_command(KEYS[value])
            case _:
                raise self.cannot_set(key)

    @property
    def _known_volume(self) -> VolumeInfo:
        if self.volume is None:
            raise reeve.PluginError(f"{self.name} did not tell its volume yet.", "INVALID_OPERATION")
        return self.volume

    async def _set_volume(self, percent: float) -> None:
        """Presses a key again and again, and goes no further than one step when a step of the TV is a large one."""
        volume = self._known_volume
        target = round(percent * volume["max"] / 100)
        key, way = ("VOLUME_UP", 1) if target > volume["level"] else ("VOLUME_DOWN", -1)

        def is_there(level: int) -> bool:
            return (level - target) * way >= 0

        while not is_there(before := self._known_volume["level"]):
            await self._press(key, lambda before=before: self._known_volume["level"] != before)

    async def _press(self, key: str, has_worked: Callable[[], bool]) -> None:
        self._changed.clear()
        self.remote.send_key_command(key)
        try:
            async with asyncio.timeout(ANSWER_SECONDS):
                while not has_worked():
                    await self._changed.wait()
                    self._changed.clear()
        except TimeoutError:
            raise reeve.PluginError(f"{self.name} did not react to the key {key}.") from None


def apps_of(text: str | None) -> dict[str, str]:
    """The apps by the names that a person gave them, one `name = id` in each line."""
    apps: dict[str, str] = {}
    for line in (text or "").splitlines():
        name, _, id = (part.strip() for part in line.partition("="))
        if name and id:
            apps[name] = id
        elif line.strip():
            raise reeve.PluginError(f"'{line.strip()}' is not a name, an equals sign and the id of an app.")
    return apps
