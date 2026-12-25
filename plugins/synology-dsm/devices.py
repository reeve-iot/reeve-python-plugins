from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

import reeve.devices
from reeve.devices import number
from reeve.records import DiscoveredSensorDevice, SensorDevice
from synology_dsm.api import SynoBaseApi
from synology_dsm.api.storage.storage import SynoStorage
from synology_dsm.exceptions import SynologyDSMException, SynologyDSMNotLoggedInException

from connection import TIMEOUT_SECONDS, Nas

type Reading = float | bool | str | None


@dataclass(frozen=True)
class Property:
    """A value for which no device of Reeve has a member."""

    key: str
    name: str
    kind: str = "Number"
    unit: str | None = None

    @property
    def record(self) -> dict[str, Any]:
        return {"key": self.key, "displayName": self.name, "valueType": self.kind, "unit": self.unit}


STATUS = Property("status", "Status", "String")

NAS = [
    Property("cpuLoad", "Processor load", unit="%"),
    Property("loadAverage", "Load average of 15 minutes"),
    Property("memoryUsage", "Memory usage", unit="%"),
    Property("upload", "Upload", unit="kB/s"),
    Property("download", "Download", unit="kB/s"),
    Property("securityStatus", "Security Advisor", "String"),
    Property("version", "DSM version", "String"),
    Property("updateAvailable", "Update available", "Boolean"),
    Property("availableVersion", "Available version", "String"),
]
VOLUME = [
    STATUS,
    Property("usage", "Used", unit="%"),
    Property("usedSpace", "Used space", unit="TB"),
    Property("size", "Size", unit="TB"),
]
DISK = [
    STATUS,
    Property("smartStatus", "S.M.A.R.T. status", "String"),
    Property("tooManyBadSectors", "Too many bad sectors", "Boolean"),
    Property("worn", "Life nearly used up", "Boolean"),
]


class Sensor(reeve.devices.Device):
    def __init__(
        self,
        source_id: str,
        name: str,
        properties: Sequence[Property],
        readings: Mapping[str, Reading],
        temperature: float | None,
        *,
        has_temperature: bool = True,
    ) -> None:
        super().__init__(source_id, name)
        self.properties = properties
        self.readings = readings
        self.temperature = temperature
        self.has_temperature = has_temperature

    def description(self) -> DiscoveredSensorDevice:
        members: dict[str, Any] = {
            "unmappedProperties": [entry.record | {"isControllable": False} for entry in self.properties]
        }
        if self.has_temperature:
            members["temperature"] = number("temperature", "Temperature")
        return cast("DiscoveredSensorDevice", {"deviceKind": "sensor", **self.identity, **members})

    def state(self) -> SensorDevice:
        properties = [entry.record | {"currentValue": _text(self.readings.get(entry.key))} for entry in self.properties]
        return {
            "type": "Sensor",
            **self.identity,
            "online": True,
            "temperature": self.temperature,
            "unmappedProperties": cast("Any", properties),
        }


async def read(nas: Nas, *, code: str | None = None, seconds: float = TIMEOUT_SECONDS) -> list[Sensor]:
    """The NAS, its volumes and its disks with their newest values."""

    async def work() -> list[Sensor]:
        library = nas.library
        information, storage = library.information, library.storage
        await information.update()
        await storage.update()
        name = await _name(nas)
        readings = await _load(nas) | await _security(nas) | await _update(nas)
        serial, temperature = information.serial, information.temperature
        return [
            Sensor(
                serial,
                name,
                NAS,
                readings | {"version": information.version_string},
                temperature,
                has_temperature=temperature is not None,
            ),
            *(_volume(serial, name, storage, volume_id) for volume_id in storage.volumes_ids),
            *(_disk(serial, name, storage, disk_id) for disk_id in storage.disks_ids),
        ]

    return await nas.ask(work, code=code, seconds=seconds)


async def _name(nas: Nas) -> str:
    network = nas.library.network
    return network.hostname if await _is_known(network) else nas.library.information.model


async def _load(nas: Nas) -> dict[str, Reading]:
    load = nas.library.utilisation
    if not await _is_known(load):
        return {}
    return {
        "cpuLoad": load.cpu_total_load,
        "loadAverage": load.cpu_15min_load / 100,
        "memoryUsage": load.memory_real_usage,
        "upload": _in(1000, load.network_up()),
        "download": _in(1000, load.network_down()),
    }


async def _security(nas: Nas) -> dict[str, Reading]:
    security = nas.library.security
    return {"securityStatus": security.status} if await _is_known(security) else {}


async def _update(nas: Nas) -> dict[str, Reading]:
    upgrade = nas.library.upgrade
    if not await _is_known(upgrade):
        return {}
    is_available = upgrade.update_available
    return {"updateAvailable": is_available, "availableVersion": upgrade.available_version if is_available else None}


async def _is_known(part: SynoBaseApi[Any]) -> bool:
    """Asks for a part that a NAS may not have, or not at the moment. The rest is worth knowing without it."""
    try:
        await part.update()
    except SynologyDSMNotLoggedInException:
        raise
    except SynologyDSMException:
        return False
    return True


def _volume(serial: str, nas_name: str, storage: SynoStorage, volume_id: str) -> Sensor:
    size, used = _in(1e12, storage.volume_size_total(volume_id)), _in(1e12, storage.volume_size_used(volume_id))
    readings: dict[str, Reading] = {
        "status": storage.volume_status(volume_id),
        "usage": storage.volume_percentage_used(volume_id) if size else None,
        "usedSpace": used,
        "size": size,
    }
    name = f"{nas_name} {volume_id.replace('_', ' ').capitalize()}"
    return Sensor(f"{serial}-{volume_id}", name, VOLUME, readings, storage.volume_disk_temp_avg(volume_id))


def _disk(serial: str, nas_name: str, storage: SynoStorage, disk_id: str) -> Sensor:
    readings: dict[str, Reading] = {
        "status": storage.disk_status(disk_id),
        "smartStatus": storage.disk_smart_status(disk_id),
        "tooManyBadSectors": storage.disk_exceed_bad_sector_thr(disk_id),
        "worn": storage.disk_below_remain_life_thr(disk_id),
    }
    name = f"{nas_name} {storage.disk_name(disk_id)}"
    return Sensor(f"{serial}-{disk_id}", name, DISK, readings, storage.disk_temp(disk_id) or None)


def _in(factor: float, value: Any) -> float | None:
    return None if value is None else round(value / factor, 3)


def _text(value: Reading) -> str | None:
    if isinstance(value, bool):
        return str(value).lower()
    return None if value is None else str(value)
