import pytest

from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError


class _BareDriver(DriverInterface):
    pass


_BareDriver.__abstractmethods__ = frozenset()


@pytest.mark.parametrize(("call", "capability"), [
    (lambda driver: driver.go_back(), "go_back"),
    (lambda driver: driver.long_press_element("Hold", 1000), "long_press_element"),
])
def test_an_optional_capability_a_driver_lacks_raises_e0105(call, capability):
    driver = _BareDriver()

    with pytest.raises(OpticsError) as excinfo:
        call(driver)

    assert excinfo.value.code == Code.E0105
    assert f"'{capability}' is not supported by the _BareDriver driver." in str(excinfo.value)
