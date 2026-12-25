import pytest
from blebox_uniapi.box import Box


def has_no_recent_data(box: Box) -> bool:
    return False


@pytest.fixture(autouse=True)
def every_refresh_asks_the_box(monkeypatch: pytest.MonkeyPatch) -> None:
    """The library skips a refresh within two seconds of the last one, and the tests let no real time pass."""
    monkeypatch.setattr(Box, "_has_recent_data", has_no_recent_data)
