from enum import Enum
from typing import Never


class Image: ...


class Resampling(Enum):
    NEAREST = 0
    BILINEAR = 2


class Transpose(Enum):
    FLIP_TOP_BOTTOM = 1
    ROTATE_90 = 2
    ROTATE_180 = 3
    ROTATE_270 = 4


def frombytes(*_: object) -> Never:
    """Fails with an error of the device library, which then goes on without a picture."""
    from roborock.exceptions import RoborockException

    raise RoborockException("This plugin has no pictures of maps.")


new = frombytes
