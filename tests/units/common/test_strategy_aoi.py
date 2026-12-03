import pytest

import optics_framework.common.strategies as strategies_module
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.strategies import StrategyManager


@pytest.fixture
def strategy_manager():
    # These methods do not require StrategyManager's full initialization.
    return object.__new__(StrategyManager)


def test_validate_aoi_returns_false_when_no_parameters_are_provided(strategy_manager):
    assert strategy_manager._validate_aoi(None, None, None, None) is False


def test_validate_aoi_returns_true_when_all_parameters_are_provided(strategy_manager):
    assert strategy_manager._validate_aoi(10, 20, 30, 40) is True


@pytest.mark.parametrize(
    "params",
    [
        (10, None, None, None),
        (None, 20, None, None),
        (None, None, 30, None),
        (None, None, None, 40),
    ],
)
def test_validate_aoi_rejects_incomplete_parameters(strategy_manager, params):
    with pytest.raises(OpticsError) as exc_info:
        strategy_manager._validate_aoi(*params)

    assert exc_info.value.code == Code.E0205


@pytest.fixture
def window_size(monkeypatch):
    monkeypatch.setattr(
        strategies_module.utils,
        "_window_size_from_source",
        lambda source: (1000, 500),
    )


def test_within_aoi_accepts_point_inside_region(strategy_manager, window_size):
    strategy = type("FakeStrategy", (), {"element_source": object()})()

    assert strategy_manager._within_aoi(strategy, (250, 150), 20, 20, 30, 40) is True


def test_within_aoi_rejects_point_outside_region(strategy_manager, window_size):
    strategy = type("FakeStrategy", (), {"element_source": object()})()

    assert strategy_manager._within_aoi(strategy, (700, 150), 20, 20, 30, 40) is False


def test_within_aoi_includes_points_on_aoi_boundary(strategy_manager, window_size):
    strategy = type("FakeStrategy", (), {"element_source": object()})()

    assert strategy_manager._within_aoi(strategy, (200, 100), 20, 20, 30, 40) is True


def test_within_aoi_uses_element_bbox_centre(strategy_manager, window_size):
    class FakeElementSource:
        def get_bbox_for_element(self, element):
            return ((200, 100), (300, 200))

    strategy = type(
        "FakeStrategy",
        (),
        {"element_source": FakeElementSource()},
    )()

    assert strategy_manager._within_aoi(strategy, object(), 20, 20, 30, 40) is True


def test_within_aoi_fails_open_when_bbox_is_unavailable(strategy_manager, window_size):
    class FakeElementSource:
        def get_bbox_for_element(self, element):
            return None

    strategy = type(
        "FakeStrategy",
        (),
        {"element_source": FakeElementSource()},
    )()

    assert strategy_manager._within_aoi(strategy, object(), 20, 20, 30, 40) is True


def test_within_aoi_fails_open_when_window_size_is_unavailable(
    strategy_manager, monkeypatch
):
    monkeypatch.setattr(
        strategies_module.utils,
        "_window_size_from_source",
        lambda source: None,
    )
    strategy = type("FakeStrategy", (), {"element_source": object()})()

    assert strategy_manager._within_aoi(strategy, (250, 150), 20, 20, 30, 40) is True
