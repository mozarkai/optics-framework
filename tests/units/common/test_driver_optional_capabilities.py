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
        ("long_press_coordinates", (10, 20, 500)),
        ("drag_coordinates", (10, 20, 30, 40, 500)),
        ("pinch_coordinates", (50, 50, "in", 80)),
    ],
)
def test_gesture_capabilities_default_to_unsupported_e0105(method, args):
    driver = _BareDriver()
    assert not driver.supports(method)
    fn = getattr(driver, method)
    with pytest.raises(OpticsError) as excinfo:
        fn(*args)
    assert excinfo.value.code == Code.E0105
