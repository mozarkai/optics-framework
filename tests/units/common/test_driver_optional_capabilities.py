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


@pytest.mark.parametrize("pinch", [
    pytest.param(lambda driver: driver.pinch(10, 10, "out", 50), id="pinch at a point"),
    pytest.param(lambda driver: driver.pinch_element(object(), "out", 50), id="pinch an element"),
])
def test_a_driver_without_multi_touch_refuses_to_pinch(pinch):
    driver = _BareDriver()

    with pytest.raises(OpticsError) as excinfo:
        pinch(driver)

    assert excinfo.value.code == Code.E0105
    assert driver.supports("pinch") is False
    assert driver.supports("pinch_element") is False
