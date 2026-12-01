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


@pytest.mark.parametrize(
    "method,args",
    [
        ("get_clipboard_text", ()),
        ("set_clipboard_text", ("paste-me",)),
    ],
)
def test_clipboard_optional_capabilities_raise_e0105_by_default(method, args):
    driver = _BareDriver()

    with pytest.raises(OpticsError) as excinfo:
        getattr(driver, method)(*args)

    assert excinfo.value.code == Code.E0105
    assert f"'{method}' is not supported by the _BareDriver driver." in str(
        excinfo.value
    )
