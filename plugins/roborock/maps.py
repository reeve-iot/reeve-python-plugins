"""Takes the place of `roborock.map`, the part of the device library that reads and draws maps.

It is not in the package. The library imports names from it when it is loaded, so this module is imported before the
library. A question for a map fails with an error of the library, and a map that a vacuum sends is passed over.
"""

import sys
from types import ModuleType
from typing import Any, Never


class Nothing:
    """Whatever the library would find on a map."""

    def __init__(self, *_: object, **__: object) -> None: ...


class Kind(Nothing):
    CURRENT = SAVED_MAP_DETAIL = CLEAN_RECORD_DETAIL = TRACE = "map"

    @classmethod
    def from_payload(cls, _: bytes) -> None:
        """Says that the message is of no kind that the library reads."""


def fail(*_: object) -> Never:
    from roborock.exceptions import RoborockException

    raise RoborockException("This plugin reads no maps.")


def find_nothing(*_: object) -> list[Any]:
    return []


class Parser(Nothing):
    parse = fail


STAND_INS: dict[str, dict[str, object]] = {
    "map_parser": {"MapParser": Parser, "MapParserConfig": Nothing},
    "b01_map_parser": {"B01MapParser": Parser, "B01MapParserConfig": Nothing, "parse_map_type": fail},
    "b01_q10_map_parser": {
        "Q10MapPacketKind": Kind,
        "Q10CleanRecordDetail": Nothing,
        "Q10HistoricalTracePacket": Nothing,
        "Q10MapPacket": Nothing,
        "Q10Point": Nothing,
        "Q10Room": Nothing,
        "Q10TracePacket": Nothing,
        "parse_clean_record_detail": fail,
        "parse_map_packet": fail,
        "parse_trace_packet": fail,
    },
    "b01_q10_overlays": {
        "Q10RestrictedZone": Nothing,
        "Q10VirtualWall": Nothing,
        "parse_virtual_wall_blob": find_nothing,
        "parse_zone_blob": find_nothing,
    },
    "b01_q10_render": {"Q10MapOverlays": Nothing, "render_q10_map": fail, "resolve_q10_current_room": fail},
}

if "roborock" in sys.modules:
    raise ImportError("The device library was loaded before the module that takes the place of its maps.")
package = ModuleType("roborock.map")
package.__path__ = []
sys.modules[package.__name__] = package
for name, members in STAND_INS.items():
    module = ModuleType(f"roborock.map.{name}")
    vars(module).update(members)
    sys.modules[module.__name__] = module
