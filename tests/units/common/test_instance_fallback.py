import pytest

from optics_framework.common import keyword_outcome
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback


class _FirstBackend:
    def fetch(self, key: str, *, suffix: str = "") -> str:
        raise RuntimeError(f"first failed on {key}{suffix}")


class _SecondBackend:
    def fetch(self, key: str, *, suffix: str = "") -> str:
        raise ValueError(f"second failed on {key}{suffix}")


class _WorkingBackend:
    def fetch(self, key: str, *, suffix: str = "") -> str:
        return f"ok:{key}{suffix}"


@pytest.mark.parametrize("via_call_with_instance", [True, False], ids=["call_with_instance", "getattr"])
def test_later_instance_answers_logs_warning_only(internal_log, via_call_with_instance):
    first, second = _FirstBackend(), _WorkingBackend()
    fallback = InstanceFallback([first, second])

    with keyword_outcome.capture() as outcome:
        if via_call_with_instance:
            answered, result = fallback.call_with_instance("fetch", "item", suffix="!")
            assert answered is second
        else:
            result = fallback.fetch("item", suffix="!")

    assert result == "ok:item!"
    assert fallback.current_instance is second
    assert outcome.errors == []
    assert [level for level, _ in internal_log] == ["WARNING"]
    assert "_FirstBackend" in internal_log[0][1]
    assert "object at 0x" not in internal_log[0][1]


@pytest.mark.parametrize("via_call_with_instance", [True, False], ids=["call_with_instance", "getattr"])
def test_all_instances_fail_warns_earlier_and_errors_last(internal_log, via_call_with_instance):
    fallback = InstanceFallback([_FirstBackend(), _SecondBackend()])
    invoke = (
        (lambda: fallback.call_with_instance("fetch", "item"))
        if via_call_with_instance
        else (lambda: fallback.fetch("item"))
    )

    with pytest.raises(ValueError, match="second failed on item"):
        invoke()

    assert fallback.current_instance is None
    assert [level for level, _ in internal_log] == ["WARNING", "ERROR"]
    assert "_FirstBackend" in internal_log[0][1]
    assert "_SecondBackend" in internal_log[1][1]
    assert all("object at 0x" not in msg for _, msg in internal_log)


@pytest.mark.parametrize("via_call_with_instance", [True, False], ids=["call_with_instance", "getattr"])
def test_single_instance_failure_logs_error_naming_class(internal_log, via_call_with_instance):
    fallback = InstanceFallback([_FirstBackend()])
    invoke = (
        (lambda: fallback.call_with_instance("fetch", "item"))
        if via_call_with_instance
        else (lambda: fallback.fetch("item"))
    )

    with pytest.raises(RuntimeError, match="first failed on item"):
        invoke()

    assert fallback.current_instance is None
    assert [level for level, _ in internal_log] == ["ERROR"]
    assert "_FirstBackend" in internal_log[0][1]
    assert "object at 0x" not in internal_log[0][1]


def test_empty_and_ended_session_behavior(internal_log):
    empty: InstanceFallback[_WorkingBackend] = InstanceFallback([])
    assert empty.call_with_instance("fetch", "item") == (None, None)
    assert empty.fetch("item") is None
    assert [level for level, _ in internal_log] == ["WARNING", "WARNING"]

    ended = InstanceFallback([_WorkingBackend()])
    ended.end_session()
    with pytest.raises(OpticsError) as exc_info:
        ended.call_with_instance("fetch", "item")
    assert exc_info.value.code is Code.E0106
    with pytest.raises(OpticsError) as exc_info:
        ended.fetch("item")
    assert exc_info.value.code is Code.E0106


def test_in_place_instances_mutation_keeps_snapshot_and_error_logging(internal_log):
    class _ClearingBackend:
        def fetch(self, key: str) -> str:
            fallback.instances.clear()
            raise RuntimeError(f"cleared on {key}")

    fallback: InstanceFallback[object] = InstanceFallback([_ClearingBackend(), _SecondBackend()])

    with pytest.raises(ValueError, match="second failed on item"):
        fallback.call_with_instance("fetch", "item")

    assert fallback.current_instance is None
    assert [level for level, _ in internal_log] == ["WARNING", "ERROR"]
    assert "_ClearingBackend" in internal_log[0][1]
    assert "_SecondBackend" in internal_log[1][1]


def test_session_ended_mid_fallback_stops_before_next_instance():
    called = []

    class _EndingBackend:
        def fetch(self, key: str) -> str:
            fallback.end_session()
            raise RuntimeError(f"ended on {key}")

    class _RecordingBackend:
        def fetch(self, key: str) -> str:
            called.append(key)
            return f"ok:{key}"

    fallback: InstanceFallback[object] = InstanceFallback([_EndingBackend(), _RecordingBackend()])

    with pytest.raises(OpticsError) as exc_info:
        fallback.call_with_instance("fetch", "item")

    assert exc_info.value.code is Code.E0106
    assert called == []
    assert fallback.current_instance is None
