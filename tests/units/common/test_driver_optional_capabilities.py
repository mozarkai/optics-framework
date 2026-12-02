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


@pytest.mark.parametrize(("name", "args"), [
    pytest.param("long_press_coordinates", (5, 5), id="long press"),
    pytest.param("drag_coordinates", (1, 1, 5, 5), id="drag"),
    pytest.param("pinch_coordinates", (5, 5, "out", 2.0), id="pinch"),
])
def test_a_driver_without_an_element_gesture_refuses_it_and_does_not_support_it(name, args):
    driver = _BareDriver()
    gesture = getattr(driver, name)

    with pytest.raises(OpticsError) as excinfo:
        gesture(*args)

    assert (excinfo.value.code, driver.supports(name)) == (Code.E0105, False)
