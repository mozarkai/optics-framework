import pytest

from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError


class _BareDriver(DriverInterface):
    pass


_BareDriver.__abstractmethods__ = frozenset()


@pytest.mark.parametrize(("capability", "args"), [("go_back", ()), ("long_press", ((1, 2), 500)), ("drag", ((1, 2), (3, 4)))])
def test_an_optional_capability_a_driver_lacks_raises_e0105(capability, args):
    unsupported = getattr(_BareDriver(), capability)

    with pytest.raises(OpticsError) as excinfo:
        unsupported(*args)

    assert excinfo.value.code == Code.E0105
    assert f"'{capability}' is not supported by the _BareDriver driver." in str(excinfo.value)
