from collections.abc import Iterator, Mapping
from typing import Any, cast

import reeve
import reeve.devices
from homewizard_energy import HomeWizardEnergy, HomeWizardEnergyV2
from homewizard_energy.models import Device, ExternalDevice, Measurement
from reeve.devices import Value, channel_of, enum, number
from reeve.records import DiscoveredOutletDevice, DiscoveredSensorDevice, OutletDevice, PowerSpec, SensorDevice

from connection import asking

LABELS = {
    "power": "Power",
    "energy": "Energy",
    "voltage": "Voltage",
    "current": "Current",
    "flow": "Flow",
    "batteryLevel": "Battery level",
}

OUTLET_FEATURES = {
    "power": "powerWatts",
    "energy": "energyKWh",
    "voltage": "voltageVolts",
    "current": "currentAmperes",
}

VOLUME = "volume"
VOLUME_PROPERTY = {"key": VOLUME, "displayName": "Volume", "valueType": "Number", "unit": "m³"}
"""No device of Reeve has a member for cubic metres, so a sensor reports them as a property of the maker."""

EXTERNAL_METERS = {
    ExternalDevice.DeviceType.GAS_METER: "Gas meter",
    ExternalDevice.DeviceType.HEAT_METER: "Heat meter",
    ExternalDevice.DeviceType.WARM_WATER_METER: "Warm water meter",
    ExternalDevice.DeviceType.WATER_METER: "Water meter",
    ExternalDevice.DeviceType.INLET_HEAT_METER: "Inlet heat meter",
}

EXTERNAL_UNITS = {
    "m3": (VOLUME, 1),
    "kWh": ("energy", 1000),
    "GJ": ("energy", 1_000_000 / 3.6),
}

CUBIC_METRES_PER_HOUR = 0.06
"""One litre per minute."""

PHASES = (1, 2, 3)

type Readings = Mapping[str, float | None]
"""The values by the name of the member, `None` for one that is not measured or not known."""


class Meter:
    """One HomeWizard device and the Reeve devices that its measurements belong to."""

    def __init__(self, api: HomeWizardEnergy) -> None:
        self.api = api
        self.devices: dict[str, Metered] = {}

    async def refresh(self) -> None:
        """Gets the newest values. A device, and each member of it, is there from its first value on."""
        about = await self.api.device()
        if about.supports_state() and about.serial not in self.devices:
            self.devices[about.serial] = Outlet(about.serial, about.product_name, self.api)
        for source_id, name, readings in readings_of(about, await self.api.measurement()):
            if source_id not in self.devices and any(value is not None for value in readings.values()):
                self.devices[source_id] = Sensor(source_id, name)
            if source_id in self.devices:
                self.devices[source_id].measured(readings)
        for device in self.devices.values():
            if isinstance(device, Outlet):
                await device.refresh()


class Metered(reeve.devices.Device):
    def __init__(self, source_id: str, name: str) -> None:
        super().__init__(source_id, name)
        self.readings: Readings = {}

    def measured(self, readings: Readings) -> None:
        known = {member: value for member, value in readings.items() if value is not None}
        self.readings = dict.fromkeys(self.readings) | known


class Sensor(Metered):
    def description(self) -> DiscoveredSensorDevice:
        members: dict[str, Any] = {member: number(member, LABELS[member]) for member in self.readings.keys() - {VOLUME}}
        if VOLUME in self.readings:
            members["unmappedProperties"] = [VOLUME_PROPERTY | {"isControllable": False}]
        return cast("DiscoveredSensorDevice", {"deviceKind": "sensor", **self.identity, **members})

    def state(self) -> SensorDevice:
        members: dict[str, Any] = dict(self.readings)
        if VOLUME in members:
            volume = members.pop(VOLUME)
            members["unmappedProperties"] = [
                VOLUME_PROPERTY | {"currentValue": None if volume is None else str(volume)}
            ]
        return cast("SensorDevice", {"type": "Sensor", **self.identity, "online": True, **members})


class Outlet(Metered):
    def __init__(self, source_id: str, name: str, api: HomeWizardEnergy) -> None:
        super().__init__(source_id, name)
        self.api = api
        self.is_on = False
        self.is_locked = False

    async def refresh(self) -> None:
        api = self.api
        state = await (api.system() if isinstance(api, HomeWizardEnergyV2) else api.state())
        self.is_on, self.is_locked = bool(state.power_on), bool(state.switch_lock)

    def description(self) -> DiscoveredOutletDevice:
        members = {
            feature: number(member, LABELS[member])
            for member, feature in OUTLET_FEATURES.items()
            if member in self.readings
        }
        description = {
            "deviceKind": "outlet",
            **self.identity,
            "channels": [{"index": 0, "name": self.name, "stateKey": "power_on", "isControllable": True}],
            "childLock": enum("switch_lock", "Child lock", ["locked", "unlocked"], controllable=True),
            **members,
        }
        return cast("DiscoveredOutletDevice", description)

    def state(self) -> OutletDevice:
        return {
            "type": "Outlet",
            **self.identity,
            "online": True,
            "channels": [{"index": 0, "isOn": self.is_on, "label": self.name}],
            "power": cast("PowerSpec", {member: self.readings.get(member) for member in OUTLET_FEATURES}),
            "childLock": "locked" if self.is_locked else "unlocked",
        }

    async def command(self, values: Mapping[str, Value]) -> None:
        for key, value in values.items():
            match channel_of(key), value:
                case ("outlet.childLock", None), "locked" | "unlocked":
                    async with asking(self.api.host):
                        await self.api.system(switch_lock=value == "locked")
                    self.is_locked = value == "locked"
                case ("outlet.channels[].isOn", 0), bool(is_on):
                    if self.is_locked:
                        raise reeve.PluginError(
                            f"{self.name} has its child lock on and stays on. Unlock it to switch it.",
                            "INVALID_OPERATION",
                        )
                    async with asking(self.api.host):
                        await self.api.system(power_on=is_on)
                case _:
                    raise self.cannot_set(key)


def readings_of(about: Device, measurement: Measurement) -> Iterator[tuple[str, str, Readings]]:
    """The id, the name and the values of each device that the measurements of one HomeWizard device belong to."""
    serial, name = about.serial, about.product_name
    phases = {phase: _of_phase(measurement, phase) for phase in PHASES}
    phases = {phase: readings for phase, readings in phases.items() if set(readings.values()) != {None}}
    whole: dict[str, float | None] = {
        "power": measurement.power_w,
        "energy": _scaled(measurement.energy_import_kwh, 1000),
        "voltage": measurement.voltage_v,
        "current": measurement.current_a,
        "flow": _scaled(measurement.active_liter_lpm, CUBIC_METRES_PER_HOUR),
        "batteryLevel": measurement.state_of_charge_pct,
        VOLUME: measurement.total_liter_m3,
    }
    if len(phases) == 1:
        [only] = phases.values()
        whole |= {member: value for member, value in only.items() if whole[member] is None}
    yield serial, name, whole
    if measurement.energy_export_kwh:
        power = measurement.power_w
        yield (
            f"{serial}-export",
            f"{name} export",
            {
                "power": None if power is None else max(0, -power),
                "energy": _scaled(measurement.energy_export_kwh, 1000),
            },
        )
    if len(phases) > 1:
        for phase, readings in phases.items():
            yield f"{serial}-phase{phase}", f"{name} phase {phase}", readings
    for key, meter in (measurement.external_devices or {}).items():
        if meter.type and meter.unit in EXTERNAL_UNITS:
            member, factor = EXTERNAL_UNITS[meter.unit]
            yield key, EXTERNAL_METERS[meter.type], {member: _scaled(meter.value, factor)}


def _of_phase(measurement: Measurement, phase: int) -> Readings:
    return {
        "power": getattr(measurement, f"power_l{phase}_w"),
        "voltage": getattr(measurement, f"voltage_l{phase}_v"),
        "current": getattr(measurement, f"current_l{phase}_a"),
    }


def _scaled(value: float | None, factor: float) -> float | None:
    return None if value is None else round(value * factor, 3)
