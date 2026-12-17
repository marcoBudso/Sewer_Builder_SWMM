"""Shared fixtures for the SWMM Sewer Builder tests.

The tests run against a real PyQGIS (QGIS 3.34 LTR) and the real EPA SWMM 5.2
engine from ``swmm-toolkit``.  On Ubuntu 24.04:

    sudo apt-get install qgis python3-qgis
    python3 -m pip install swmm-toolkit pytest
    QT_QPA_PLATFORM=offscreen python3 -m pytest tests

Dialog methods are called on light "fake" objects that borrow the real
methods from ``SewerSWMMBuilderDialog``, so no QGIS main window is needed.
"""

import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.append("/usr/share/qgis/python/plugins")  # QGIS "processing" package
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

qgis_core = pytest.importorskip("qgis.core")
solver = pytest.importorskip("swmm.toolkit.solver")

from qgis.core import QgsApplication  # noqa: E402

_APP = QgsApplication([], False)
_APP.initQgis()

from SWMM_Sewer_Builder import plugin  # noqa: E402

D = plugin.SewerSWMMBuilderDialog


class Value:
    """Minimal stand-in for a Qt spin box / combo box / line edit."""

    def __init__(self, v):
        self.v = v

    def value(self):
        return self.v

    def currentText(self):
        return self.v

    def currentIndex(self):
        return self.v

    def text(self):
        return self.v

    def isChecked(self):
        return bool(self.v)


BORROWED = [
    "_format_swmm_time", "_idf", "_storm_type", "_storm_duration_min", "_rain_timeseries", "_rain_gage_interval_min", "_rain_blocks_to_series",
    "build_inp", "_ponding_settings", "parse_swmm_rpt_results", "attr", "attr_float", "read_conduits",
    "first_polyline", "nearest_node_id", "CONDUIT_SNAP_TOLERANCE_M", "_refresh_weir_table",
    "_add_weir_definition",
]


class FakeDialog:
    def __init__(self, rain_type="Chicago", duration=60, step=5):
        self.cmb_rain_type = Value(rain_type)
        self.spn_duration = Value(duration)
        self.spn_rain_step = Value(step)
        self.spn_ch_a = Value(45.0)
        self.spn_ch_n = Value(0.35)
        self.spn_ch_r = Value(0.4)
        self.spn_rain = Value(45.0)
        self.spn_post_rain_hours = Value(2.0)
        self.cmb_pervious_runoff = Value(0)
        self.spn_cn_drying_days = Value(7)
        self.spn_curve_number = Value(80)
        self.cmb_main_outfall_mode = Value("FREE")
        self.txt_outfall_fixed_stage = Value("")
        self.spn_roughness = Value(0.013)
        self.weir_definitions = []
        self.orifice_definitions = []
        self.pump_definitions = []
        self.messages = []

    def log_msg(self, msg):
        self.messages.append(str(msg))

    def _refresh_additional_previews(self):
        pass


for _name in BORROWED:
    setattr(FakeDialog, _name, D.__dict__[_name])


class _P:
    def __init__(self, x, y):
        self._x, self._y = x, y

    def x(self):
        return self._x

    def y(self):
        return self._y


class _Polygon:
    def __init__(self, ring):
        self.ring = [_P(*p) for p in ring]

    def asPolygon(self):
        return [self.ring]

    def isMultipart(self):
        return False

    def centroid(self):
        xs = [p.x() for p in self.ring]
        ys = [p.y() for p in self.ring]
        return types.SimpleNamespace(asPoint=lambda: _P(sum(xs) / len(xs), sum(ys) / len(ys)))


def branch_network(diameter=0.4):
    """4 conduits of 80 m between 5 manholes, outfall N5, 4 x 0.8 ha."""
    nodes = {}
    for i, (x, z, g) in enumerate([(0, 100.0, 102.5), (80, 99.6, 102.2), (160, 99.2, 101.9),
                                   (240, 98.8, 101.5), (320, 98.4, 101.0)]):
        nid = "N{}".format(i + 1)
        nodes[nid] = dict(node_id=nid, x=x, y=0.0, quota_terr=g, quota_fondo=z, max_depth=g - z)
    conduits = []
    for i in range(4):
        a, b = "N{}".format(i + 1), "N{}".format(i + 2)
        conduits.append(dict(cond_id="C{}".format(i + 1), from_node=a, to_node=b, length=80.0,
                             roughness=0.013, in_offset=0.0, out_offset=0.0, shape="CIRCULAR",
                             geom1=diameter, diam_m=diameter,
                             vertices=[(nodes[a]["x"], 0), (nodes[b]["x"], 0)]))
    subs = []
    for i in range(4):
        x0 = i * 80
        subs.append(dict(sub_id="S{}".format(i + 1), outlet="N{}".format(i + 1), area_ha=0.8,
                         imperv=60.0, width=100.0, slope=0.01,
                         geometry=_Polygon([(x0, -50), (x0 + 80, -50), (x0 + 80, 50), (x0, 50), (x0, -50)])))
    basin = _Polygon([(0, -50), (320, -50), (320, 50), (0, 50)])
    return nodes, conduits, subs, basin


def run_swmm(inp_text, folder, name):
    inp = os.path.join(str(folder), name + ".inp")
    rpt = inp[:-4] + ".rpt"
    out = inp[:-4] + ".out"
    with open(inp, "w") as handle:
        handle.write(inp_text)
    error = None
    try:
        solver.swmm_run(inp, rpt, out)
    except Exception as exc:  # SWMM raises on input errors
        error = str(exc)
    return inp, rpt, out, error


@pytest.fixture
def fake():
    return FakeDialog


@pytest.fixture(scope="session")
def flooded_model(tmp_path_factory):
    """DN400 branch under a 45 mm Chicago storm: 4 manholes flood."""
    folder = tmp_path_factory.mktemp("flooded")
    nodes, conduits, subs, basin = branch_network(0.4)
    text = FakeDialog().build_inp(nodes, conduits, subs, basin, "N5")
    inp, rpt, out, error = run_swmm(text, folder, "flooded")
    assert error is None, error
    return inp, rpt


@pytest.fixture(scope="session")
def dry_model(tmp_path_factory):
    """Same branch with DN800 pipes: SWMM writes "No nodes were flooded"."""
    folder = tmp_path_factory.mktemp("dry")
    nodes, conduits, subs, basin = branch_network(0.8)
    text = FakeDialog().build_inp(nodes, conduits, subs, basin, "N5")
    inp, rpt, out, error = run_swmm(text, folder, "dry")
    assert error is None, error
    with open(rpt) as handle:
        assert "No nodes were flooded" in handle.read()
    return inp, rpt
