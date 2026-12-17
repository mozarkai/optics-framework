"""A fallback skips a failed session, but a failed call can recover."""
from unittest.mock import Mock

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback


@pytest.mark.parametrize("code", [Code.E0102, Code.E0106])
def test_unavailable_instance_skipped_across_keywords_and_routes(code):
    unavailable, healthy = Mock(), Mock()
    unavailable.launch.side_effect = OpticsError(code)
    fallback = InstanceFallback([unavailable, healthy])

    assert fallback.launch() is healthy.launch.return_value
    assert fallback.read() is healthy.read.return_value
    assert fallback.active_instance is healthy
    unavailable.read.assert_not_called()
    with fallback.routed_to(unavailable), pytest.raises(OpticsError) as caught:
        fallback.read()
    assert caught.value.code == code
    assert fallback.active_instance is healthy
    assert fallback.read() is healthy.read.return_value
    unavailable.read.assert_not_called()

    fallback.end_session()
    with pytest.raises(OpticsError) as ended:
        fallback.read()
    assert ended.value.code == Code.E0106
    assert InstanceFallback([unavailable]).read() is unavailable.read.return_value


@pytest.mark.parametrize("error", [TimeoutError(), OpticsError(Code.E0201)])
def test_call_failure_is_retried(error):
    first, second = Mock(), Mock()
    first.read.side_effect = [error, "recovered"]
    fallback = InstanceFallback([first, second])
    assert fallback.read() is second.read.return_value
    assert fallback.read() == "recovered"


def test_all_unavailable_keeps_failing_without_reconnecting():
    driver = Mock()
    failure = OpticsError(Code.E0102)
    driver.launch.side_effect = failure
    fallback = InstanceFallback([driver])
    with pytest.raises(OpticsError) as first:
        fallback.launch()
    assert first.value is failure
    assert fallback.active_instance is None
    with pytest.raises(OpticsError) as later:
        fallback.launch()
    assert later.value.code == Code.E0102
    driver.launch.assert_called_once()


def test_driver_recognizes_its_own_session_failure():
    class Driver:
        @staticmethod
        def is_dead_session_error(error):
            return isinstance(error, ConnectionError)

        def read(self):
            raise ConnectionError

    healthy = Mock()
    fallback = InstanceFallback([Driver(), healthy])
    assert fallback.read() is healthy.read.return_value
    assert fallback.launch() is healthy.launch.return_value
    with fallback.routed_to(fallback.instances[0]), pytest.raises(OpticsError) as caught:
        fallback.read()
    assert caught.value.code == Code.E0106
