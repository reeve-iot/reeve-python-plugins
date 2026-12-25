import pytest
from reeve import PluginError

from devices import apps_of


def test_apps_have_the_names_that_a_person_gave_them() -> None:
    text = " Netflix = com.netflix.ninja \r\n\r\nClip=https://example.com/watch?v=1\n"
    assert apps_of(text) == {"Netflix": "com.netflix.ninja", "Clip": "https://example.com/watch?v=1"}
    assert apps_of(None) == apps_of("") == {}


@pytest.mark.parametrize("line", ["Netflix", "= com.netflix.ninja", "Netflix ="])
def test_a_line_that_names_no_app_is_refused(line: str) -> None:
    with pytest.raises(PluginError, match="is not a name, an equals sign"):
        apps_of(line)
