"""Minimum conduit length (5 m): no very short last stretch, warnings on export."""

import pytest

from SWMM_Sewer_Builder.network_rules import MIN_CONDUIT_LENGTH_M, manhole_chainages, short_conduits
from test_inp_export import _layers


def test_minimum_is_five_metres():
    assert MIN_CONDUIT_LENGTH_M == 5.0


def test_short_last_stretch_is_merged_into_the_previous_one():
    """Bug 7: 500.1 m at 50 m spacing created a last manhole 0.1 m away."""
    d = manhole_chainages(500.1, 50.0)
    assert d[:-1] == [50.0 * i for i in range(10)]
    assert d[-1] == 500.1
    steps = [b - a for a, b in zip(d, d[1:])]
    assert min(steps) >= MIN_CONDUIT_LENGTH_M
    assert abs(steps[-1] - 50.1) < 1e-9


@pytest.mark.parametrize("length,interval,expected", [
    (500.0, 50.0, [50.0 * i for i in range(11)]),       # exact multiple: unchanged
    (504.9, 50.0, [50.0 * i for i in range(10)] + [504.9]),
    (505.0, 50.0, [50.0 * i for i in range(11)] + [505.0]),  # exactly 5 m is allowed
    (30.0, 50.0, [0.0, 30.0]),
    (52.0, 50.0, [0.0, 52.0]),
])
def test_chainages(length, interval, expected):
    assert manhole_chainages(length, interval) == pytest.approx(expected)


def test_short_conduits_are_listed():
    conduits = [{"cond_id": "A", "length": 50.0}, {"cond_id": "B", "length": 0.1},
                {"cond_id": "C", "length": 4.99}, {"cond_id": "D", "length": 5.0}]
    assert short_conduits(conduits) == [("B", 0.1), ("C", 4.99)]


def test_export_warns_about_short_conduits(fake):
    node_layer, cond_layer, nodes = _layers(
        {"1": (0.0, 0.0), "2": (50.0, 0.0), "3": (50.1, 0.0)},
        [("COND_1_2", "1", "2", [(0.0, 0.0), (50.0, 0.0)]),
         ("COND_2_3", "2", "3", [(50.0, 0.0), (50.1, 0.0)])])
    dlg = fake()
    conduits = dlg.read_conduits(cond_layer, node_layer, nodes)
    assert len(conduits) == 2
    warnings = [m for m in dlg.messages if "shorter than 5 m" in m]
    assert len(warnings) == 1 and "COND_2_3 (0.10 m)" in warnings[0] and "COND_1_2" not in warnings[0]
