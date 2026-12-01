import pytest

from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError


class _BareDriver(DriverInterface):
    pass


_BareDriver.__abstractmethods__ = frozenset()


def test_an_optional_capability_a_driver_lacks_raises_e0105():
    driver = _BareDriver()

    with pytest.raises(OpticsError) as excinfo:
        driver.go_back()

    assert excinfo.value.code == Code.E0105
    assert "'go_back' is not supported by the _BareDriver driver." in str(excinfo.value)


def test_get_clipboard_text_raises_e0105_by_default():
    driver = _BareDriver()

    with pytest.raises(OpticsError) as excinfo:
        driver.get_clipboard_text()

    assert excinfo.value.code == Code.E0105
    assert "'get_clipboard_text' is not supported by the _BareDriver driver." in str(
        excinfo.value
    )


def test_set_clipboard_text_raises_e0105_by_default():
    driver = _BareDriver()

    with pytest.raises(OpticsError) as excinfo:
        driver.set_clipboard_text("paste-me")

    assert excinfo.value.code == Code.E0105
    assert "'set_clipboard_text' is not supported by the _BareDriver driver." in str(
        excinfo.value
    )
