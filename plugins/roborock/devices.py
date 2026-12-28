import asyncio
import logging
from abc import abstractmethod
from collections.abc import Awaitable, Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import Any, cast, override

import reeve.devices
from reeve import PluginError
from reeve.devices import Value, enum, number
from reeve.records import (
    CanonicalDevice,
    TypedDiscoveredDevice,
)
from roborock.data import (
    B01Props,
    DyadError,
    RoborockDockTypeCode,
    RoborockStateCode,
    ZeoDetergentType,
    ZeoDryingMode,
    ZeoError,
    ZeoMode,
    ZeoProgram,
    ZeoRinse,
    ZeoSoftenerType,
    ZeoSpin,
    ZeoState,
    ZeoTemperature,
)
from roborock.data.b01_q7 import (
    B01Fault,
    CleanPathPreferenceMapping,
    CleanRepeatMapping,
    CleanTypeMapping,
    SCWindMapping,
    WaterLevelMapping,
    WorkStatusMapping,
)
from roborock.data.b01_q10.b01_q10_code_mappings import B01_Q10_DP, YXCleanType, YXDeviceState, YXFanLevel, YXFault
from roborock.data.code_mappings import RoborockEnum
from roborock.data.v1.v1_clean_modes import CleaningMode, get_cleaning_mode_parameters
from roborock.data.v1.v1_code_mappings import CleanFluidStatus
from roborock.data.v1.v1_containers import StatusField, StatusV2
from roborock.devices.traits.a01 import (
    DYAD_PROTOCOL_ENTRIES,
    ZEO_PROTOCOL_ENTRIES,
    A01Api,
    DyadApi,
    ZeoApi,
)
from roborock.devices.traits.a01.device_feature import is_dryer
from roborock.devices.traits.b01 import Q7PropertiesApi, Q10PropertiesApi
from roborock.devices.traits.v1 import PropertiesApi
from roborock.exceptions import (
    RoborockDeviceBusy,
    RoborockException,
    RoborockInvalidStatus,
    RoborockUnsupportedFeature,
)
from roborock.roborock_message import RoborockB01Props, RoborockDyadDataProtocol, RoborockZeoProtocol
from roborock.roborock_typing import RoborockB01Q7Methods, RoborockCommand

from connection import HOME
from household import Appliance, Refused, Unconfirmed, confirm

type Reading = float | bool | str | datetime | None

ANSWER_SECONDS = 5
"""How long a Q10 has for a message after it was asked."""
SILENT_TURNS = 4
"""After how many turns of the plugin without an answer a device is offline. That is two minutes: around three in the
morning many vacuums leave the network for one."""

ACTIVITIES = {
    RoborockStateCode.starting: "idle",
    RoborockStateCode.attaching_the_mop: "docked",
    RoborockStateCode.charger_disconnected: "idle",
    RoborockStateCode.idle: "idle",
    RoborockStateCode.remote_control_active: "cleaning",
    RoborockStateCode.cleaning: "cleaning",
    RoborockStateCode.detaching_the_mop: "docked",
    RoborockStateCode.returning_home: "returning",
    RoborockStateCode.manual_mode: "cleaning",
    RoborockStateCode.charging: "docked",
    RoborockStateCode.charging_problem: "error",
    RoborockStateCode.paused: "paused",
    RoborockStateCode.spot_cleaning: "cleaning",
    RoborockStateCode.error: "error",
    RoborockStateCode.shutting_down: "idle",
    RoborockStateCode.updating: "docked",
    RoborockStateCode.docking: "returning",
    RoborockStateCode.going_to_target: "cleaning",
    RoborockStateCode.zoned_cleaning: "cleaning",
    RoborockStateCode.segment_cleaning: "cleaning",
    RoborockStateCode.emptying_the_bin: "docked",
    RoborockStateCode.washing_the_mop: "docked",
    RoborockStateCode.washing_the_mop_2: "docked",
    RoborockStateCode.going_to_wash_the_mop: "returning",
    RoborockStateCode.charging_complete: "docked",
    RoborockStateCode.device_offline: "error",
}
Q10_ACTIVITIES = {
    YXDeviceState.SLEEPING: "idle",
    YXDeviceState.IDLE: "idle",
    YXDeviceState.CLEANING: "cleaning",
    YXDeviceState.RETURNING_HOME: "returning",
    YXDeviceState.REMOTE_CONTROL_ACTIVE: "cleaning",
    YXDeviceState.CHARGING: "docked",
    YXDeviceState.PAUSED: "paused",
    YXDeviceState.ERROR: "error",
    YXDeviceState.UPDATING: "docked",
    YXDeviceState.EMPTYING_THE_BIN: "docked",
    YXDeviceState.MAPPING: "cleaning",
    YXDeviceState.RELOCATING: "cleaning",
    YXDeviceState.SWEEPING: "cleaning",
    YXDeviceState.MOPPING: "cleaning",
    YXDeviceState.SWEEP_AND_MOP: "cleaning",
    YXDeviceState.TRANSITIONING: "cleaning",
    YXDeviceState.WAITING_TO_CHARGE: "docked",
}
Q7_ACTIVITIES = {
    WorkStatusMapping.SLEEPING: "idle",
    WorkStatusMapping.WAITING_FOR_ORDERS: "idle",
    WorkStatusMapping.PAUSED: "paused",
    WorkStatusMapping.DOCKING: "returning",
    WorkStatusMapping.CHARGING: "docked",
    WorkStatusMapping.SWEEP_MOPING: "cleaning",
    WorkStatusMapping.SWEEP_MOPING_2: "cleaning",
    WorkStatusMapping.MOPING: "cleaning",
    WorkStatusMapping.UPDATING: "docked",
    WorkStatusMapping.MOP_CLEANING: "docked",
    WorkStatusMapping.MOP_AIRDRYING: "docked",
    WorkStatusMapping.WORKING_SLEEP: "paused",
}
Q7_FAULTS = {int(name.removeprefix("F_")): fault.value for name, fault in B01Fault.__members__.items()} | {0: "none"}
"""The words of the library for the codes. Its own reading gives nothing for a code that shares its word."""
Q7_HARDWARE = range(500, 700)
Q7_NOTICES = {502, 518, 533, 534, 612}
"""How the table of the library is split. The codes from 500 to 699 are faults of the vacuum itself: where they have a
text it asks people to clean, free, mount or move something. Not so for these five, which are about an empty battery, a
long sleep and a map that no longer fits. The other codes are notices about a cleaning, such as that it is complete or
did not reach a place."""
Q7_VALUES = [
    RoborockB01Props.STATUS,
    RoborockB01Props.FAULT,
    RoborockB01Props.QUANTITY,
    RoborockB01Props.WIND,
    RoborockB01Props.WATER,
    RoborockB01Props.MODE,
    RoborockB01Props.CLEAN_PATH_PREFERENCE,
    RoborockB01Props.REPEAT_STATE,
    RoborockB01Props.MAIN_BRUSH,
    RoborockB01Props.SIDE_BRUSH,
    RoborockB01Props.HYPA,
    RoborockB01Props.MOP_LIFE,
    RoborockB01Props.MAIN_SENSOR,
]
"""What a Q7 is asked for. `QUANTITY` is its battery and `HYPA` its filter."""
COMMANDS = {
    "pause": RoborockCommand.APP_PAUSE,
    "stop": RoborockCommand.APP_STOP,
    "return_to_base": RoborockCommand.APP_CHARGE,
    "locate": RoborockCommand.FIND_ME,
}
RESUMING = {
    1: RoborockCommand.APP_START,
    2: RoborockCommand.RESUME_ZONED_CLEAN,
    3: RoborockCommand.RESUME_SEGMENT_CLEAN,
}
"""What goes on with the cleaning that `in_cleaning` of the status names."""

WASHER_RESTS = {"null", "standby", "under_delay_start", "done", "updating", "cloth_ready", "waiting_for_drying"}

_log = logging.getLogger(__name__)


def _named(codes: type[RoborockEnum]) -> Callable[[Any], str]:
    """Reads a code. The library takes one that it does not know for the first of the list, which is wrong."""
    return lambda code: codes(code).name if code in codes.values() else "unknown"


DYAD_PROTOCOL_ENTRIES[RoborockDyadDataProtocol.ERROR] = _named(DyadError)
_ZEO_CODES: dict[RoborockZeoProtocol, type[RoborockEnum]] = {
    RoborockZeoProtocol.STATE: ZeoState,
    RoborockZeoProtocol.ERROR: ZeoError,
    RoborockZeoProtocol.MODE: ZeoMode,
    RoborockZeoProtocol.PROGRAM: ZeoProgram,
    RoborockZeoProtocol.TEMP: ZeoTemperature,
    RoborockZeoProtocol.RINSE_TIMES: ZeoRinse,
    RoborockZeoProtocol.SPIN_LEVEL: ZeoSpin,
    RoborockZeoProtocol.DRYING_MODE: ZeoDryingMode,
    RoborockZeoProtocol.DETERGENT_TYPE: ZeoDetergentType,
    RoborockZeoProtocol.SOFTENER_TYPE: ZeoSoftenerType,
}
ZEO_PROTOCOL_ENTRIES.update({protocol: _named(codes) for protocol, codes in _ZEO_CODES.items()})


@dataclass(frozen=True)
class Property[T]:
    """A value for which no device of Reeve has a member. One with `write` takes the words that `options` gives."""

    key: str
    name: str
    read: Callable[[T], Reading]
    kind: str = "Number"
    unit: str | None = None
    exists: Callable[[T], bool] = lambda _: True
    options: Callable[[T], Sequence[str]] | None = None
    write: Callable[[T, str], Awaitable[object]] | None = None

    def record(self, api: T) -> dict[str, Any]:
        options = None if self.options is None else list(self.options(api))
        return {
            "key": self.key,
            "displayName": self.name,
            "valueType": self.kind,
            "unit": self.unit,
            "allowedValues": options,
        }


def _setting[T](
    key: str,
    name: str,
    read: Callable[[T], str | None],
    options: Callable[[T], Sequence[str]],
    write: Callable[[T, str], Awaitable[object]],
) -> Property[T]:
    return Property(key, name, read, "Enum", exists=lambda api: bool(options(api)), options=options, write=write)


def _dock[T](key: str, name: str, field: StatusField, read: Callable[[PropertiesApi], Reading], kind: str = "Boolean"):
    return Property[PropertiesApi](
        key, name, read, kind, exists=lambda api: api.device_features.is_field_supported(StatusV2, field)
    )


def _has_mop(api: PropertiesApi) -> bool:
    return api.device_features.is_support_water_mode


def _hours(seconds: int | None) -> float | None:
    return None if seconds is None else round(seconds / 3600, 1)


def _minutes(seconds: int | None) -> float | None:
    return None if seconds is None else round(seconds / 60, 1)


def _minutes_in_hours(minutes: int | None) -> float | None:
    return None if minutes is None else round(minutes / 60, 1)


def _is_set(value: int | None) -> bool | None:
    return None if value is None else bool(value)


def _code(mapping: Mapping[int, str], name: str) -> int:
    return next(code for code, known in mapping.items() if known == name)


def _dock_error(api: PropertiesApi) -> str | None:
    error = api.status.dock_error_status
    return None if error is None or api.status.dock_type == RoborockDockTypeCode.o0_dock else error.name


def _fluid_is_empty(api: PropertiesApi) -> bool | None:
    fluid = api.status.clean_fluid_status
    return None if fluid is None else fluid == CleanFluidStatus.empty_not_installed


VACUUM: list[Property[PropertiesApi]] = [
    _setting(
        "cleaningMode",
        "Cleaning mode",
        lambda api: api.status.current_cleaning_mode_name,
        lambda api: api.status.cleaning_mode_options,
        lambda api, value: api.command.send(
            RoborockCommand.SET_CLEAN_MOTOR_MODE,
            get_cleaning_mode_parameters(CleaningMode(value), api.device_features),
        ),
    ),
    _setting(
        "mopIntensity",
        "Mop intensity",
        lambda api: api.status.water_mode_name,
        lambda api: list(api.status.water_mode_mapping.values()) if _has_mop(api) else [],
        lambda api, value: api.command.send(
            RoborockCommand.SET_WATER_BOX_CUSTOM_MODE, [_code(api.status.water_mode_mapping, value)]
        ),
    ),
    _setting(
        "mopRoute",
        "Mop route",
        lambda api: api.status.mop_route_name,
        lambda api: list(api.status.mop_route_mapping.values()),
        lambda api, value: api.command.send(RoborockCommand.SET_MOP_MODE, [_code(api.status.mop_route_mapping, value)]),
    ),
    Property("status", "Status", lambda api: api.status.state_name, "String"),
    Property("error", "Error", lambda api: api.status.error_code_name, "String"),
    _dock("dockError", "Dock error", StatusField.DOCK_ERROR_STATUS, _dock_error, "String"),
    Property("cleaningTime", "Cleaning time", lambda api: _minutes(api.status.clean_time), unit="min"),
    Property("cleaningArea", "Cleaning area", lambda api: api.status.square_meter_clean_area, unit="m²"),
    Property(
        "cleaningProgress",
        "Cleaning progress",
        lambda api: api.status.clean_percent,
        unit="%",
        exists=lambda api: api.device_features.is_support_clean_estimate,
    ),
    Property("mainBrushLeft", "Main brush left", lambda api: _hours(api.consumables.main_brush_time_left), unit="h"),
    Property("sideBrushLeft", "Side brush left", lambda api: _hours(api.consumables.side_brush_time_left), unit="h"),
    Property("filterLeft", "Filter left", lambda api: _hours(api.consumables.filter_time_left), unit="h"),
    Property("sensorsLeft", "Sensors left", lambda api: _hours(api.consumables.sensor_time_left), unit="h"),
    Property(
        "dockStrainerLeft",
        "Dock strainer left",
        lambda api: api.consumables.strainer_time_left,
        unit="h",
        exists=lambda api: api.wash_towel_mode is not None,
    ),
    Property(
        "dockBrushLeft",
        "Dock maintenance brush left",
        lambda api: api.consumables.cleaning_brush_time_left,
        unit="h",
        exists=lambda api: api.device_features.dock_features.is_cleaning_brush_supported,
    ),
    Property(
        "mopAttached",
        "Mop attached",
        lambda api: _is_set(api.status.water_box_carriage_status),
        "Boolean",
        exists=_has_mop,
    ),
    Property(
        "waterTankAttached",
        "Water tank attached",
        lambda api: _is_set(api.status.water_box_status),
        "Boolean",
        exists=_has_mop,
    ),
    Property(
        "waterShortage",
        "Water shortage",
        lambda api: _is_set(api.status.water_shortage_status),
        "Boolean",
        exists=_has_mop,
    ),
    _dock(
        "dirtyWaterTankFull",
        "Dirty water tank full",
        StatusField.DIRTY_WATER_BOX_STATUS,
        lambda api: _is_set(api.status.dirty_water_box_status),
    ),
    _dock(
        "cleanWaterTankEmpty",
        "Clean water tank empty",
        StatusField.CLEAR_WATER_BOX_STATUS,
        lambda api: _is_set(api.status.clear_water_box_status),
    ),
    _dock("cleaningFluidEmpty", "Cleaning fluid empty", StatusField.CLEAN_FLUID_STATUS, _fluid_is_empty),
    Property(
        "mopDryingLeft",
        "Mop drying left",
        lambda api: _hours(api.status.rdt),
        unit="h",
        exists=lambda api: api.device_features.is_supported_drying,
    ),
    Property("totalCleaningTime", "Total cleaning time", lambda api: _hours(api.clean_summary.clean_time), unit="h"),
    Property(
        "totalCleaningArea", "Total cleaning area", lambda api: api.clean_summary.square_meter_clean_area, unit="m²"
    ),
    Property("totalCleaningCount", "Total cleaning count", lambda api: api.clean_summary.clean_count),
    Property(
        "lastCleaningStart",
        "Last cleaning start",
        lambda api: record.begin_datetime if (record := api.clean_summary.last_clean_record) else None,
        "String",
    ),
    Property(
        "lastCleaningEnd",
        "Last cleaning end",
        lambda api: record.end_datetime if (record := api.clean_summary.last_clean_record) else None,
        "String",
    ),
]

Q10: list[Property[Q10PropertiesApi]] = [
    _setting(
        "cleaningMode",
        "Cleaning mode",
        lambda api: None if api.status.clean_mode == YXCleanType.UNKNOWN else api.status.clean_mode,
        lambda _: [mode for mode in YXCleanType if mode != YXCleanType.UNKNOWN],
        lambda api, value: api.vacuum.set_clean_mode(YXCleanType(value)),
    ),
    Property("status", "Status", lambda api: api.status.status, "String"),
    Property("cleaningTime", "Cleaning time", lambda api: _minutes(api.status.clean_time), unit="min"),
    Property("cleaningArea", "Cleaning area", lambda api: api.status.clean_area, unit="m²"),
    Property("cleaningProgress", "Cleaning progress", lambda api: api.status.cleaning_progress, unit="%"),
    Property("mainBrushUsed", "Main brush used", lambda api: api.consumable.main_brush_life, unit="h"),
    Property("sideBrushUsed", "Side brush used", lambda api: api.consumable.side_brush_life, unit="h"),
    Property("filterUsed", "Filter used", lambda api: api.consumable.filter_life, unit="h"),
    Property("sensorsUsed", "Sensors used", lambda api: api.consumable.sensor_life, unit="h"),
    Property(
        "totalCleaningTime",
        "Total cleaning time",
        lambda api: _minutes_in_hours(api.status.total_clean_time),
        unit="h",
    ),
    Property("totalCleaningArea", "Total cleaning area", lambda api: api.status.total_clean_area, unit="m²"),
    Property("totalCleaningCount", "Total cleaning count", lambda api: api.status.total_clean_count),
]


@dataclass
class Q7:
    """A Q7 and what it answered last. The library keeps no answer."""

    api: Q7PropertiesApi
    values: B01Props = field(default_factory=B01Props)
    fault: object = None
    """The code as the vacuum sends it."""

    @property
    def fault_name(self) -> str | None:
        """Never says that there is no fault unless the vacuum does."""
        if self.fault is None:
            return None
        known = Q7_FAULTS.get(self.fault) if isinstance(self.fault, int) else None
        return known or f"unknown ({self.fault})"

    @property
    def is_stuck(self) -> bool:
        return self.fault in Q7_HARDWARE and self.fault not in Q7_NOTICES


Q7_PROPERTIES: list[Property[Q7]] = [
    _setting(
        "cleaningMode",
        "Cleaning mode",
        lambda q7: q7.values.mode,
        lambda _: list(CleanTypeMapping),
        lambda q7, value: q7.api.set_mode(CleanTypeMapping(value)),
    ),
    _setting(
        "mopIntensity",
        "Mop intensity",
        lambda q7: q7.values.water,
        lambda _: list(WaterLevelMapping),
        lambda q7, value: q7.api.set_water_level(WaterLevelMapping(value)),
    ),
    _setting(
        "cleaningRoute",
        "Cleaning route",
        lambda q7: q7.values.clean_path_preference,
        lambda _: list(CleanPathPreferenceMapping),
        lambda q7, value: q7.api.set_clean_path_preference(CleanPathPreferenceMapping(value)),
    ),
    _setting(
        "cleaningCycles",
        "Cleaning cycles",
        lambda q7: q7.values.repeat_state,
        lambda _: list(CleanRepeatMapping),
        lambda q7, value: q7.api.set_repeat_state(CleanRepeatMapping(value)),
    ),
    Property("status", "Status", lambda q7: q7.values.status, "String"),
    Property("fault", "Fault or notice", lambda q7: q7.fault_name, "String"),
    Property(
        "mainBrushLeft", "Main brush left", lambda q7: _minutes_in_hours(q7.values.main_brush_time_left), unit="h"
    ),
    Property(
        "sideBrushLeft", "Side brush left", lambda q7: _minutes_in_hours(q7.values.side_brush_time_left), unit="h"
    ),
    Property("filterLeft", "Filter left", lambda q7: _minutes_in_hours(q7.values.filter_time_left), unit="h"),
    Property("mopLeft", "Mop left", lambda q7: _minutes_in_hours(q7.values.mop_life_time_left), unit="h"),
    Property("sensorsLeft", "Sensors left", lambda q7: _minutes_in_hours(q7.values.sensor_dirty_time_left), unit="h"),
]

type Reported = tuple[RoborockDyadDataProtocol | RoborockZeoProtocol, Property[A01Api[Any]]]


def _reported(
    protocol: RoborockDyadDataProtocol | RoborockZeoProtocol,
    key: str,
    name: str,
    kind: str = "Number",
    unit: str | None = None,
    convert: Callable[[Any], Reading] = lambda value: value,
) -> Reported:
    return protocol, Property(key, name, lambda api: convert(api.values.get(protocol)), kind, unit)


DYAD = [
    _reported(RoborockDyadDataProtocol.STATUS, "status", "Status", "String"),
    _reported(RoborockDyadDataProtocol.ERROR, "error", "Error", "String"),
    _reported(RoborockDyadDataProtocol.MESH_LEFT, "filterLeft", "Filter left", unit="h", convert=_hours),
    _reported(RoborockDyadDataProtocol.BRUSH_LEFT, "rollerLeft", "Roller left", unit="h", convert=_hours),
    _reported(RoborockDyadDataProtocol.TOTAL_RUN_TIME, "totalCleaningTime", "Total cleaning time", unit="min"),
]
ZEO = [
    _reported(RoborockZeoProtocol.MODE, "mode", "Operating mode", "String"),
    _reported(RoborockZeoProtocol.TEMP, "temperature", "Water temperature", "String"),
    _reported(RoborockZeoProtocol.RINSE_TIMES, "rinses", "Rinses", "String"),
    _reported(RoborockZeoProtocol.SPIN_LEVEL, "spinLevel", "Spin level", "String"),
    _reported(RoborockZeoProtocol.DRYING_MODE, "dryingMode", "Drying mode", "String"),
    _reported(RoborockZeoProtocol.DETERGENT_TYPE, "detergent", "Detergent", "String"),
    _reported(RoborockZeoProtocol.SOFTENER_TYPE, "softener", "Softener", "String"),
    _reported(RoborockZeoProtocol.COUNTDOWN, "startsIn", "Starts in", unit="min"),
    _reported(RoborockZeoProtocol.DETERGENT_EMPTY, "detergentEmpty", "Detergent empty", "Boolean"),
    _reported(RoborockZeoProtocol.SOFTENER_EMPTY, "softenerEmpty", "Softener empty", "Boolean"),
    _reported(RoborockZeoProtocol.TIMES_AFTER_CLEAN, "washesSinceCleaning", "Washes since the last cleaning"),
]
ZEO_MEMBERS = [
    RoborockZeoProtocol.STATE,
    RoborockZeoProtocol.PROGRAM,
    RoborockZeoProtocol.WASHING_LEFT,
    RoborockZeoProtocol.ERROR,
]


class Unit[T](reeve.devices.Device):
    """A device of the account, which is ready when this is made: what it can do is known then."""

    def __init__(self, device: Appliance, api: T, properties: Sequence[Property[T]]) -> None:
        super().__init__(device.duid, device.name)
        self.device = device
        self.api = api
        self.properties = [entry for entry in properties if entry.exists(api)]
        self._waited: float = 0
        self._silent: float = SILENT_TURNS
        self.trouble: str | None = None
        """Why the last reading failed."""
        self.is_odd = False
        """Whether the device said something from which no state can be made."""
        self.is_missed = False
        self.hurry()

    @property
    def turns(self) -> int:
        """How many turns of the plugin lie between two readings. The cloud is asked every second time."""
        return 2

    @property
    def is_online(self) -> bool:
        return self._silent < SILENT_TURNS

    def hurry(self) -> None:
        """Has the next turn read the device in any case."""
        self._waited = float("inf")

    def heard(self) -> None:
        self._silent = 0

    async def refresh(self) -> None:
        self._waited += 1
        if self._waited < self.turns:
            return
        self._waited = 0
        try:
            await self.read()
            _ = self.description(), self.state()
        except RoborockException:
            self._fail(self.silence)
        except Exception as error:
            _log.debug("What %s says cannot be read: %s", self.name, type(error).__name__)
            self._fail("gave an answer that the plugin does not understand", is_odd=True)
        else:
            self.heard()
            self.trouble, self.is_odd = None, False
        self._tell_loss()

    @property
    def silence(self) -> str:
        return "does not answer"

    def _fail(self, trouble: str, *, is_odd: bool = False) -> None:
        self._silent += self.turns
        self.trouble, self.is_odd = trouble, is_odd

    def _tell_loss(self) -> None:
        is_missed = self.is_odd or not self.is_online
        if is_missed and not self.is_missed:
            _log.warning("%s %s.", self.name, self.trouble)
        elif self.is_missed and not is_missed:
            _log.info("%s can be reached again.", self.name)
        self.is_missed = is_missed

    @abstractmethod
    async def read(self) -> None: ...

    def follow(self, report: Callable[[], None]) -> None:
        """Calls `report` when the device says something by itself."""

    @abstractmethod
    def members(self) -> dict[str, Any]:
        """What the description has besides the properties."""

    @abstractmethod
    def values(self) -> dict[str, Any]:
        """What the state has besides the properties."""

    @override
    def description(self) -> TypedDiscoveredDevice:
        properties = [entry.record(self.api) | {"isControllable": entry.write is not None} for entry in self.properties]
        return cast("TypedDiscoveredDevice", {**self.identity, **self.members(), "unmappedProperties": properties})

    @override
    def state(self) -> CanonicalDevice:
        properties = [
            entry.record(self.api) | {"writable": entry.write is not None, "currentValue": _text(entry.read(self.api))}
            for entry in self.properties
        ]
        record = {**self.identity, "online": self.is_online, **self.values(), "unmappedProperties": properties}
        return cast("CanonicalDevice", record)

    @override
    async def command(self, values: Mapping[str, Value]) -> None:
        """Sets everything else before the verb, so that a start goes by the new settings."""
        with _explaining(self.name):
            for key in sorted(values, key=lambda key: key.endswith(".command")):
                await self.set(key, values[key])
        self.hurry()

    @abstractmethod
    async def set(self, key: str, value: Value) -> None: ...

    async def tell(self, order: Awaitable[object], is_done: Callable[[], bool]) -> None:
        """Gives the device an order. `is_done` says whether the state shows it, for one that answers nothing."""
        await order

    async def write(self, values: Mapping[str, Any]) -> None:
        """Sets properties for which Reeve has no member."""
        with _explaining(self.name):
            for key, value in values.items():
                entry = next((entry for entry in self.properties if entry.key == key), None)
                if entry is None or entry.write is None or entry.options is None:
                    raise self.cannot_set(key)
                if value not in (options := entry.options(self.api)):
                    raise PluginError(f"{entry.name} of {self.name} is one of {', '.join(options)}.")
                await self.tell(entry.write(self.api, value), partial(self._has, entry, value))
        self.hurry()

    def _has(self, entry: Property[T], value: str) -> bool:
        return entry.read(self.api) == value


class Vacuum(Unit[PropertiesApi]):
    def __init__(self, device: Appliance, api: PropertiesApi) -> None:
        super().__init__(device, api, VACUUM)
        self.rooms: dict[str, int] = {}
        """The segment of each room on the map in use."""
        self.selected: list[str] = []
        self._has_new_selection = False
        self._rooms_read_in: tuple[int | None, RoborockStateCode | None] | None = None
        self._is_cloud_known = False

    @property
    @override
    def turns(self) -> int:
        return 1 if self.device.is_local_connected or self.api.status.in_cleaning else 2

    @override
    def follow(self, report: Callable[[], None]) -> None:
        self.api.status.add_update_listener(report)
        self.api.consumables.add_update_listener(report)

    @override
    async def read(self) -> None:
        api = self.api
        await api.status.refresh()
        await api.consumables.refresh()
        await api.clean_summary.refresh()
        if (now := (api.status.current_map, api.status.state)) != self._rooms_read_in:
            self._rooms_read_in = now
            await self._read_rooms()
        if not self.device.is_local_connected and not self._is_cloud_known:
            _log.warning("%s cannot be reached in the home network, so the cloud is used.", self.name)
        self._is_cloud_known = not self.device.is_local_connected

    def name_rooms(self, places: Collection[str]) -> None:
        """Has the next reading ask again for the names of rooms when they are missing for the place of the vacuum.

        The library asks once for each room and does not do it again.
        """
        rooms = self.api.rooms
        if (rooms._shared_device_uid or HOME) in places:  # pyright: ignore[reportPrivateUsage]
            rooms._discovered_iot_ids.clear()  # pyright: ignore[reportPrivateUsage]
            self._rooms_read_in = None
            self.hurry()

    async def _read_rooms(self) -> None:
        try:
            await self.api.rooms.refresh()
        except RoborockException as error:
            _log.debug("%s does not tell its rooms: %s", self.name, type(error).__name__)
            return
        rooms = self.api.rooms.rooms or []
        names = [room.name for room in rooms]
        self.rooms = {
            room.name if names.count(room.name) == 1 else f"{room.name} ({room.segment_id})": room.segment_id
            for room in rooms
        }
        self.selected = [room for room in self.selected if room in self.rooms]

    @property
    def _speeds(self) -> dict[str, int]:
        return {_label(mode): mode.code for mode in self.api.status.fan_speed_options}

    @override
    def members(self) -> dict[str, Any]:
        members = _vacuum_members(list(self._speeds))
        if self.rooms:
            members["selectedAreas"] = {
                "stateKey": "rooms",
                "displayName": "Rooms",
                "isControllable": True,
                "allowedValues": list(self.rooms),
                "options": [{"token": room, "sourceId": str(segment)} for room, segment in self.rooms.items()],
            }
        return members

    @override
    def values(self) -> dict[str, Any]:
        status = self.api.status
        speed = status.fan_speed_name
        return {
            "type": "Vacuum",
            "activity": None if status.state is None else ACTIVITIES.get(status.state),
            "fanSpeed": None if speed is None else _label(speed),
            "batteryLevel": status.battery,
            "selectedAreas": self.selected if self.rooms else None,
        }

    @override
    async def set(self, key: str, value: Value) -> None:
        match key, value:
            case "vacuum.command", "start":
                await self._start()
            case "vacuum.command", str(verb) if verb in COMMANDS:
                await self._send(COMMANDS[verb])
            case "vacuum.fanSpeed", str(speed) if speed in self._speeds:
                await self._send(RoborockCommand.SET_CUSTOM_MODE, [self._speeds[speed]])
            case "vacuum.selectedAreas", list(rooms) if set(rooms) <= self.rooms.keys():
                self._has_new_selection |= rooms != self.selected
                self.selected = rooms
            case _:
                raise self.cannot_set(key)

    @override
    async def tell(self, order: Awaitable[object], is_done: Callable[[], bool]) -> None:
        confirm(await order)

    async def _send(self, command: RoborockCommand, params: list[Any] | None = None) -> None:
        confirm(await self.api.command.send(command, params))

    async def _start(self) -> None:
        """Goes on with a cleaning that was interrupted, unless other rooms were chosen since."""
        status, send = self.api.status, self._send
        if status.in_returning == 1 and not self._has_new_selection:
            await send(RoborockCommand.APP_CHARGE)
        elif status.in_cleaning in RESUMING and not self._has_new_selection:
            await send(RESUMING[status.in_cleaning])
        elif self.selected:
            await send(RoborockCommand.APP_SEGMENT_CLEAN, [{"segments": [self.rooms[room] for room in self.selected]}])
        else:
            await send(RoborockCommand.APP_START)
        self._has_new_selection = False


class Q10Vacuum(Unit[Q10PropertiesApi]):
    """A vacuum of the series Q10.

    It answers no question and no order, it only reports what changed or all when it is asked to. So it counts as
    reached when it said something after a question, and an order as taken when its state shows it.
    """

    def __init__(self, device: Appliance, api: Q10PropertiesApi) -> None:
        self._fault: str | None = None
        fault = Property[Q10PropertiesApi]("fault", "Fault or notice", lambda _: self._fault, "String")
        super().__init__(device, api, [*Q10, fault])
        self.speeds = {_label(level): level for level in YXFanLevel if level != YXFanLevel.UNKNOWN}
        self._news = asyncio.Event()

    @property
    @override
    def is_online(self) -> bool:
        return super().is_online and self.api.status.status is not None

    @override
    def follow(self, report: Callable[[], None]) -> None:
        update = self.api.status.update_from_dps

        def updated(decoded_dps: dict[B01_Q10_DP, Any]) -> None:
            """The library calls it for each message with values, also when they are the same as before."""
            update(decoded_dps)
            self._forget_old_values(decoded_dps)
            self.heard()
            self._news.set()
            report()

        self.api.status.update_from_dps = updated
        self.api.consumable.add_update_listener(report)

    def _forget_old_values(self, codes: Mapping[B01_Q10_DP, Any]) -> None:
        """The library keeps the last value when it does not know a code."""
        status = self.api.status
        if B01_Q10_DP.STATUS in codes and YXDeviceState.from_code_optional(codes[B01_Q10_DP.STATUS]) is None:
            status.status = YXDeviceState.UNKNOWN
        if B01_Q10_DP.FAN_LEVEL in codes and YXFanLevel.from_code_optional(codes[B01_Q10_DP.FAN_LEVEL]) is None:
            status.fan_level = YXFanLevel.UNKNOWN
        if B01_Q10_DP.CLEAN_MODE in codes and YXCleanType.from_code_optional(codes[B01_Q10_DP.CLEAN_MODE]) is None:
            status.clean_mode = YXCleanType.UNKNOWN
        if B01_Q10_DP.FAULT in codes:
            code = codes[B01_Q10_DP.FAULT]
            self._fault = YXFault.from_code_optional(code) or f"unknown ({code})"

    @override
    async def read(self) -> None:
        await self._ask(lambda: self._activity is not None)

    async def _ask(self, is_so: Callable[[], bool]) -> None:
        """Asks for the state and waits for a message after which `is_so`."""
        self._news.clear()
        await self.api.refresh()
        try:
            async with asyncio.timeout(ANSWER_SECONDS):
                await self._news.wait()
                while not is_so():
                    self._news.clear()
                    await self._news.wait()
        except TimeoutError:
            raise RoborockException("The vacuum said nothing") from None

    @override
    async def tell(self, order: Awaitable[object], is_done: Callable[[], bool]) -> None:
        await order
        with suppress(RoborockException):
            return await self._ask(is_done)
        try:
            await self._ask(is_done)
        except RoborockException:
            raise Unconfirmed("The state does not show it") from None

    @property
    def _activity(self) -> str | None:
        status = self.api.status.status
        return None if status is None else Q10_ACTIVITIES.get(status, "unknown")

    @override
    def members(self) -> dict[str, Any]:
        return _vacuum_members(list(self.speeds))

    @override
    def values(self) -> dict[str, Any]:
        status = self.api.status
        level = status.fan_level
        return {
            "type": "Vacuum",
            "activity": None if status.status is None else Q10_ACTIVITIES.get(status.status),
            "fanSpeed": None if level in (None, YXFanLevel.UNKNOWN) else _label(level),
            "batteryLevel": status.battery,
        }

    @override
    async def set(self, key: str, value: Value) -> None:
        vacuum = self.api.vacuum
        match key, value:
            case "vacuum.command", "start":
                await self.tell(vacuum.start_clean(), lambda: self._activity == "cleaning")
            case "vacuum.command", "pause":
                await self.tell(vacuum.pause_clean(), lambda: self._activity == "paused")
            case "vacuum.command", "stop":
                await self.tell(vacuum.stop_clean(), lambda: self._activity in ("idle", "docked"))
            case "vacuum.command", "return_to_base":
                await self.tell(vacuum.return_to_dock(), lambda: self._activity in ("returning", "docked"))
            case "vacuum.command", "locate":
                await self.tell(self.api.command.send(B01_Q10_DP.SEEK), lambda: True)
            case "vacuum.fanSpeed", str(speed) if speed in self.speeds:
                level = self.speeds[speed]
                await self.tell(vacuum.set_fan_level(level), lambda: self.api.status.fan_level == level)
            case _:
                raise self.cannot_set(key)


class Q7Vacuum(Unit[Q7]):
    """A vacuum of the series Q7 with the protocol B01. It answers each question and each command."""

    def __init__(self, device: Appliance, api: Q7PropertiesApi) -> None:
        super().__init__(device, Q7(api), Q7_PROPERTIES)
        self.speeds = {_label(speed): speed for speed in SCWindMapping}
        self._asked: list[RoborockB01Props] = Q7_VALUES

    @override
    async def read(self) -> None:
        try:
            answer = await self._ask(self._asked)
        except Refused:
            answer = await self._ask_one_by_one()
        self.api.fault = answer.pop("fault", None)
        self.api.values = B01Props.from_dict(answer)

    async def _ask(self, values: Sequence[RoborockB01Props]) -> dict[str, Any]:
        return await self.api.api.send(RoborockB01Q7Methods.GET_PROP, {"property": values})

    async def _ask_one_by_one(self) -> dict[str, Any]:
        """Finds the values that the model does not know, for which it refuses a whole question. All know the status."""
        first, *others = self._asked
        answer, known = await self._ask([first]), [first]
        for value in others:
            with suppress(Refused):
                answer |= await self._ask([value])
                known.append(value)
        self._asked = known
        return answer

    @property
    @override
    def silence(self) -> str:
        if self.api.values.status is not None:
            return super().silence
        return "never answered the question for its state. It may be switched off"

    @property
    def _activity(self) -> str | None:
        """A fault shows while the vacuum stands. It can still name one that no longer keeps it from its work."""
        status = self.api.values.status
        activity = None if status is None else Q7_ACTIVITIES.get(status)
        return "error" if activity in ("idle", "paused") and self.api.is_stuck else activity

    @override
    def members(self) -> dict[str, Any]:
        return _vacuum_members(list(self.speeds))

    @override
    def values(self) -> dict[str, Any]:
        values = self.api.values
        return {
            "type": "Vacuum",
            "activity": self._activity,
            "fanSpeed": None if values.wind is None else _label(values.wind),
            "batteryLevel": values.battery,
        }

    @override
    async def set(self, key: str, value: Value) -> None:
        api = self.api.api
        match key, value:
            case "vacuum.command", "start":
                await api.start_clean()
            case "vacuum.command", "pause":
                await api.pause_clean()
            case "vacuum.command", "stop":
                await api.stop_clean()
            case "vacuum.command", "return_to_base":
                await api.return_to_dock()
            case "vacuum.command", "locate":
                await api.find_me()
            case "vacuum.fanSpeed", str(speed) if speed in self.speeds:
                await api.set_fan_speed(self.speeds[speed])
            case _:
                raise self.cannot_set(key)


class CloudUnit(Unit[A01Api[Any]]):
    """A device that only reports: numbered values, not all of which each model knows.

    The simulators of the library cannot show that such a device obeys, so it is not told anything.
    """

    def __init__(
        self,
        device: Appliance,
        api: DyadApi | ZeoApi,
        members: Sequence[RoborockDyadDataProtocol | RoborockZeoProtocol],
        reported: Sequence[Reported],
    ) -> None:
        known = device.product.supported_schema_ids
        asked = [*members, *(protocol for protocol, _ in reported)]
        self.protocols = [protocol for protocol in asked if not known or protocol in known]
        super().__init__(device, api, [entry for protocol, entry in reported if protocol in self.protocols])

    @override
    def follow(self, report: Callable[[], None]) -> None:
        def heard() -> None:
            self.heard()
            report()

        self.api.add_update_listener(heard)

    @override
    async def read(self) -> None:
        await cast("Any", self.api).query_values(self.protocols)

    @override
    async def set(self, key: str, value: Value) -> None:
        raise self.cannot_set(key)


class WetDryVacuum(CloudUnit):
    def __init__(self, device: Appliance, api: DyadApi) -> None:
        super().__init__(device, api, [RoborockDyadDataProtocol.POWER], DYAD)

    @override
    def members(self) -> dict[str, Any]:
        return {"deviceKind": "sensor", "batteryLevel": number("POWER", "Battery", unit="percent")}

    @override
    def values(self) -> dict[str, Any]:
        return {"type": "Sensor", "batteryLevel": self.api.values.get(RoborockDyadDataProtocol.POWER)}


class Washer(CloudUnit):
    """A washing machine or a dryer."""

    def __init__(self, device: Appliance, api: ZeoApi) -> None:
        self.kind = "laundry_dryer" if is_dryer(device.product.model) else "laundry_washer"
        super().__init__(device, api, ZEO_MEMBERS, ZEO)

    @override
    def members(self) -> dict[str, Any]:
        return {
            "deviceKind": "appliance",
            "deviceClass": enum("category", "Kind", [self.kind]),
            "operationalState": enum("STATE", "State", ["stopped", "running", "error"]),
            "mode": enum("PROGRAM", "Program", [program for program in ZeoProgram.as_dict() if program != "null"]),
            "phase": {"stateKey": "STATE", "displayName": "Phase", "isControllable": False},
            "remainingTime": number("WASHING_LEFT", "Time left", unit="second"),
            "error": {"stateKey": "ERROR", "displayName": "Error", "isControllable": False},
        }

    @override
    def values(self) -> dict[str, Any]:
        read = self.api.values.get
        state, error = read(RoborockZeoProtocol.STATE), read(RoborockZeoProtocol.ERROR)
        left, program = read(RoborockZeoProtocol.WASHING_LEFT), read(RoborockZeoProtocol.PROGRAM)
        has_error = error is not None and error != ZeoError.none.name
        operation = None if state in (None, "unknown") else "stopped" if state in WASHER_RESTS else "running"
        return {
            "type": "Appliance",
            "deviceClass": self.kind,
            "operationalState": "error" if has_error else operation,
            "mode": None if program in (ZeoProgram.null.name, "unknown") else program,
            "phase": None if state == ZeoState.null.name else state,
            "remainingTime": None if left is None else left * 60,
            "error": error if has_error else None,
        }


def unit_of(device: Appliance) -> Unit[Any]:
    """What a device that is ready is in Reeve."""
    if device.v1_properties is not None:
        return Vacuum(device, device.v1_properties)
    if device.b01_q10_properties is not None:
        return Q10Vacuum(device, device.b01_q10_properties)
    if device.b01_q7_properties is not None:
        return Q7Vacuum(device, device.b01_q7_properties)
    if device.dyad is not None:
        return WetDryVacuum(device, device.dyad)
    assert device.zeo is not None
    return Washer(device, device.zeo)


def _vacuum_members(speeds: Sequence[str]) -> dict[str, Any]:
    return {
        "deviceKind": "vacuum",
        "activity": enum("state", "Activity", ["cleaning", "docked", "idle", "paused", "returning", "error"]),
        "command": enum("command", "Command", ["start", *COMMANDS], controllable=True),
        "fanSpeed": enum("fan_power", "Fan speed", speeds, controllable=True),
        "batteryLevel": number("battery", "Battery", unit="percent"),
    }


def _label(word: str) -> str:
    return word.replace("_", " ").capitalize()


def _text(value: Reading) -> str | None:
    match value:
        case None:
            return None
        case bool():
            return str(value).lower()
        case datetime():
            return value.isoformat()
        case _:
            return str(value)


@contextmanager
def _explaining(name: str) -> Generator[None]:
    """Gives a command that the device does not take a text for people."""
    try:
        yield
    except RoborockInvalidStatus, RoborockDeviceBusy:
        raise PluginError(f"{name} cannot do that at the moment.") from None
    except RoborockUnsupportedFeature:
        raise PluginError(f"{name} does not support that.", "NOT_SUPPORTED") from None
    except Unconfirmed:
        raise PluginError(f"{name} did not confirm the command. It may still follow it.") from None
    except RoborockException:
        raise PluginError(f"{name} did not take the command.") from None
