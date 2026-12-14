"""Coordinated sizing of the network structures.

The single-element tools size one structure at a time on the network as it is:
an overflow weir from its activation flow (Chicago storm), a storage with its
flow-limited orifice (rectangular storms of several durations), a pump station
(Chicago storm, start-ups per hour).  Every structure changes the hydrographs
downstream of it, and a storage can push water back up to a weir upstream, so
sizing them one after the other on a fixed network does not guarantee that the
final set works together.

This module sizes them together:

1. The structures are ordered from upstream to downstream (a structure with
   more of the network below it comes first), so every structure is sized
   with the hydrographs of the structures above it already sized.
2. Each structure is sized with its own family of design storms, always on a
   whole-network SWMM run that contains every other structure at its current
   size:
     - overflow weirs, standalone flow-limited orifices and pump stations with
       the Chicago hyetograph (peak flows);
     - storages (and the QMAX orifices at their outlet) with the rectangular
       storms of several durations, one single size for every duration
       (volumes, critical duration).  A storage emptied by pumps (role
       "pumped_storage") is sized the same way: its pumps are the outlet,
       their curves are scaled together so that the flow of all of them
       running (the sum of the largest flows of their curves) is the entered
       limit Qlim, like a QMAX orifice; the number of pumps and their
       start/stop levels stay as entered.
3. A storage downstream of an overflow weir may not fill above the weir crest:
   it would push water back to the weir and spill it.  Optionally the storage
   volume is sized below the crest elevation (its useful depth is limited to
   the crest) so the two structures stay consistent.
4. When the conduits are sized too (the "conduits" item), at the end of
   every pass the circular conduit diameters of the whole network are
   chosen from the catalogue with the Chicago storm, by the same search as
   the conduit optimizer (critical conduits enlarged together, then reduced
   again while the limits hold), on the network with every structure at its
   current size: the pipes carry the flows that the weirs pass on, the
   storages let out and the pumps deliver.  The diameters entered by the
   user are the smallest allowed; a later pass may shrink a conduit that an
   earlier pass enlarged.  The next pass sizes the structures again with the
   new pipes (e.g. a weir crest depends on the pipe downstream of it).
5. The whole pass is repeated, starting from the sizes of the previous pass,
   until no structure changes any more (within tolerances) or the pass limit
   is reached.  A final verification runs the Chicago storm and every
   rectangular storm with the final sizes and lists what still does not hold.

The module works on INP text (see ``optimizer.InpDocument``) and runs SWMM
through a callback, so it has no QGIS imports and is tested with plain Python.
"""
from __future__ import annotations

import copy
import math
import os
import re
import shutil

from . import pump_station as stations
from . import storage_verification as sv
from . import weir_sizing as ws
from .out_series import read_series, thin_series
from .velocity_checks import velocity_warnings, status as velocity_status
from .optimizer import (InpDocument, OptimizerSettings, STABLE_INSTABILITY_INDEX, _Network, _next_size,
                        conduit_depth_limits, flow_instability, hydraulic_metrics, optimize, parse_report)

CHICAGO = "chicago"
RECTANGULAR = "rectangular"
MAX_PASSES = 4
MANIFEST = "coordinated_sizing.json"
CONDUITS_KEY = "conduits:network"
CREST_TOLERANCE_M = 0.005
LENGTH_TOLERANCE = 0.03
DIAMETER_TOLERANCE = 0.02
VOLUME_TOLERANCE = 0.03
ORIFICE_ROUNDS = 6
STORAGE_ROUNDS = 12
_QMAX = re.compile(r"QMAX_LPS\s*=\s*([0-9.eE+-]+)", re.IGNORECASE)
_LINKS = ("CONDUITS", "PUMPS", "ORIFICES", "WEIRS", "OUTLETS")
_NODES = ("JUNCTIONS", "OUTFALLS", "STORAGE", "DIVIDERS")


# ------------------------------------------------------------------ storms --

class Storm:
    """The storm-dependent parts of an INP: end of the simulation, rain gage
    and rain time series.  ``kind`` is CHICAGO or RECTANGULAR."""

    def __init__(self, kind, duration_min, end_date, end_time, raingages, timeseries, depth_mm=None):
        self.kind = kind
        self.duration_min = int(duration_min)
        self.end_date = end_date
        self.end_time = end_time
        self.raingages = list(raingages)
        self.timeseries = list(timeseries)
        self.depth_mm = depth_mm

    @classmethod
    def from_inp(cls, text, kind, duration_min, depth_mm=None):
        doc = text if isinstance(text, InpDocument) else InpDocument(text)
        options = {t[0].upper(): t[1] for _i, t, _c in doc.rows("OPTIONS") if len(t) >= 2}
        return cls(kind, duration_min, options.get("END_DATE"), options.get("END_TIME"),
                   doc.body("RAINGAGES") or [], doc.body("TIMESERIES") or [], depth_mm)

    @property
    def label(self):
        if self.kind == CHICAGO:
            return "Chicago {} min".format(self.duration_min)
        return "rectangular D {}".format(sv.hours_label(self.duration_min))

    def apply(self, doc):
        if self.end_date:
            doc.set_option("END_DATE", self.end_date)
        if self.end_time:
            doc.set_option("END_TIME", self.end_time)
        for name, lines in (("RAINGAGES", self.raingages), ("TIMESERIES", self.timeseries)):
            body = doc.body(name)
            if body is not None:
                body[:] = list(lines)
        return doc


# ---------------------------------------------------------------- topology --

def link_ends(doc):
    """{link: (from, to, section)} of every link."""
    return {t[0]: (t[1], t[2], section) for section in _LINKS
            for _i, t, _c in doc.rows(section) if len(t) >= 3}


def downstream_nodes(links, node):
    found, todo = set(), [node]
    while todo:
        current = todo.pop()
        for start, end, _section in links.values():
            if start == current and end not in found:
                found.add(end)
                todo.append(end)
    found.discard(node)
    return found


def gravity_upstream(links, node):
    """Nodes that drain to ``node`` without passing through a pump."""
    found, todo = set(), [node]
    while todo:
        current = todo.pop()
        for start, end, section in links.values():
            if end == current and section != "PUMPS" and start not in found and start != node:
                found.add(start)
                todo.append(start)
    return found


def upstream_nodes(links, node):
    found, todo = set(), [node]
    while todo:
        current = todo.pop()
        for start, end, _section in links.values():
            if end == current and start not in found and start != node:
                found.add(start)
                todo.append(start)
    return found


def node_table(doc):
    """{node: {"invert": m, "depth": m (0 for outfalls), "section": ...}}."""
    nodes = {}
    for section in _NODES:
        for _i, t, _c in doc.rows(section):
            if len(t) < 2:
                continue
            depth = 0.0
            if section in ("JUNCTIONS", "STORAGE", "DIVIDERS") and len(t) >= 3:
                depth = _float(t[2], 0.0)
            nodes[t[0]] = {"invert": _float(t[1], 0.0), "depth": depth, "section": section}
    return nodes


def _float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def qmax_orifices(doc):
    """{orifice: Qlim [L/s]} of the circular orifices tagged QMAX_LPS."""
    shapes = {t[0]: t[1].upper() for _i, t, _c in doc.rows("XSECTIONS") if len(t) >= 2}
    limits = {}
    for _i, t, comment in doc.rows("ORIFICES"):
        match = _QMAX.search(comment or "")
        if t and match and float(match.group(1)) > 0 and shapes.get(t[0]) == "CIRCULAR":
            limits[t[0]] = float(match.group(1))
    return limits


def storage_curves(doc):
    """{storage: (curve name, [(depth, area)])} of the TABULAR storages."""
    points = {}
    for _i, t, _c in doc.rows("CURVES"):
        if len(t) >= 3:
            values = t[-2:]
            try:
                points.setdefault(t[0], []).append((float(values[0]), float(values[1])))
            except ValueError:
                continue
    result = {}
    for _i, t, _c in doc.rows("STORAGE"):
        if len(t) > 5 and t[4].upper() == "TABULAR" and t[5] in points:
            result[t[0]] = (t[5], points[t[5]])
    return result


def find_structures(doc, storage_roles=None, include=None):
    """Structures that the coordinated sizing can size, upstream first.

    storage_roles: {storage: "storage" | "wet_well" | "pumped_storage"}.  By
    default a storage with a pump leaving it is the wet well of a pump
    station (sized with the pump), any other storage is a detention storage
    (sized on volume).  A "pumped_storage" is a detention storage emptied by
    the pumps leaving it: the storage item lists them under "pumps" and they
    are sized with it (see Coordinator.size_storage), not as a station.
    include: optional set of structure keys ("weir:W1", ...) to keep.
    Every structure is a dict with kind, id, node, rain and key.
    """
    storage_roles = dict(storage_roles or {})
    links = link_ends(doc)
    limits = qmax_orifices(doc)
    curves = storage_curves(doc)
    pumps_from = {}
    for link, (start, _end, section) in links.items():
        if section == "PUMPS":
            pumps_from.setdefault(start, []).append(link)
    curve_names = {t[0] for _i, t, _c in doc.rows("CURVES") if t}
    # Pumps with a curve: the only ones whose capacity can be sized.
    curve_pumps = {t[0] for _i, t, _c in doc.rows("PUMPS") if len(t) >= 4 and t[3] != "*" and t[3] in curve_names}
    structures = []
    detention = set()
    for storage in curves:
        role = storage_roles.get(storage) or ("wet_well" if storage in pumps_from else "storage")
        if role not in ("storage", "pumped_storage"):
            continue
        detention.add(storage)
        outlets = sorted(o for o in limits if links.get(o, ("",))[0] == storage)
        pumps = sorted(p for p in pumps_from.get(storage, []) if p in curve_pumps) \
            if role == "pumped_storage" else []
        structures.append({"kind": "storage", "id": storage, "node": storage, "rain": RECTANGULAR,
                           "outlets": outlets, "limits": {o: limits[o] for o in outlets}, "pumps": pumps})
    for _i, t, _c in doc.rows("WEIRS"):
        if len(t) >= 3:
            structures.append({"kind": "weir", "id": t[0], "node": t[1], "rain": CHICAGO})
    sized_outlets = {o for s in structures if s["kind"] == "storage" for o in s["outlets"]}
    for orifice, qlim in sorted(limits.items()):
        if orifice not in sized_outlets:
            structures.append({"kind": "orifice", "id": orifice, "node": links[orifice][0],
                               "rain": CHICAGO, "qmax_lps": qlim})
    for _i, t, _c in doc.rows("PUMPS"):
        # A pump draining a detention storage is its fixed outlet; ideal
        # pumps have nothing to size.
        if len(t) >= 4 and t[1] not in detention and t[3] != "*" and t[3] in curve_names:
            structures.append({"kind": "pump", "id": t[0], "node": t[1], "rain": CHICAGO})
    for item in structures:
        item["key"] = "{}:{}".format(item["kind"], item["id"])
        item["below"] = len(downstream_nodes(links, item["node"]))
    if include is not None:
        structures = [s for s in structures if s["key"] in include]
    # Upstream first: more network below = further upstream. At the same
    # node a weir comes before the storage/orifice/pump it protects.
    rank = {"weir": 0, "orifice": 1, "storage": 2, "pump": 3}
    structures.sort(key=lambda s: (-s["below"], rank[s["kind"]], s["id"]))
    return structures


# ------------------------------------------------------------------- state --

def initial_state(doc):
    """Current sizes of every structure in the INP."""
    xs = {t[0]: t for _i, t, _c in doc.rows("XSECTIONS") if len(t) >= 3}
    weirs = {}
    for _i, t, _c in doc.rows("WEIRS"):
        if len(t) >= 6:
            x = xs.get(t[0])
            weirs[t[0]] = {"type": t[3], "offset": _float(t[4], 0.0), "coeff": _float(t[5], 1.8),
                           "height": _float(x[2], 1.0) if x else 1.0,
                           "width": _float(x[3], 1.0) if x and len(x) > 3 else 1.0}
    orifices = {o: _float(xs[o][2], 0.1) for o in qmax_orifices(doc) if o in xs}
    storages = {s: [tuple(p) for p in points] for s, (_name, points) in storage_curves(doc).items()}
    return {"weirs": weirs, "orifices": orifices, "storages": storages, "pumps": {},
            "conduits": circular_conduits(doc)}


def circular_conduits(doc):
    """{conduit: diameter [m]} of the circular conduits."""
    conduits = {t[0] for _i, t, _c in doc.rows("CONDUITS") if t}
    return {t[0]: _float(t[2], 0.3) for _i, t, _c in doc.rows("XSECTIONS")
            if len(t) >= 3 and t[0] in conduits and t[1].upper() == "CIRCULAR"}


def compose(base, state, storm=None, settings=None, skip_pump=None):
    """INP document of ``base`` with every structure at its size in ``state``."""
    doc = base.clone()
    plain = set(state.get("plain_pumps") or ())
    skips = {skip_pump} if isinstance(skip_pump, str) else set(skip_pump or ())
    for index, t, comment in list(doc.rows("WEIRS")):
        weir = state["weirs"].get(t[0])
        if weir and len(t) >= 6:
            tokens = list(t)
            tokens[3] = weir["type"]
            tokens[4] = "{:.4f}".format(weir["offset"])
            tokens[5] = "{:.4f}".format(weir["coeff"])
            doc.set_tokens("WEIRS", index, tokens, comment)
    conduits = state.get("conduits") or {}
    for index, t, comment in list(doc.rows("XSECTIONS")):
        if t[0] in state["weirs"] and len(t) >= 4:
            weir = state["weirs"][t[0]]
            tokens = list(t)
            tokens[1] = "RECT_OPEN"
            tokens[2] = "{:.4f}".format(weir["height"])
            tokens[3] = "{:.4f}".format(weir["width"])
            doc.set_tokens("XSECTIONS", index, tokens, comment)
        elif t[0] in state["orifices"] and len(t) >= 3:
            tokens = list(t)
            tokens[2] = "{:.6f}".format(state["orifices"][t[0]])
            doc.set_tokens("XSECTIONS", index, tokens, comment)
        elif t[0] in conduits and len(t) >= 3 and t[1].upper() == "CIRCULAR" and \
                abs(_float(t[2], 0.0) - conduits[t[0]]) > 1e-9:
            tokens = list(t)
            tokens[2] = "{:.3f}".format(conduits[t[0]])
            doc.set_tokens("XSECTIONS", index, tokens, comment)
    curves = storage_curves(doc)
    for storage, points in state["storages"].items():
        if storage not in curves:
            continue
        name = curves[storage][0]
        rows = [(i, t, c) for i, t, c in doc.rows("CURVES") if t and t[0] == name]
        for (index, t, comment), (depth, area) in zip(rows, points):
            tokens = list(t)
            tokens[-2], tokens[-1] = "{:.3f}".format(depth), "{:.3f}".format(area)
            doc.set_tokens("CURVES", index, tokens, comment)
    # Pump stations last: they may enlarge a wet well written above.
    # Pumps sharing one wet well: the well is enlarged once, by the largest
    # area factor of its pumps (not once per pump).
    wells = {t[0]: t[1] for _i, t, _c in base.rows("PUMPS") if len(t) >= 2}
    largest = {}
    for pump, design in state["pumps"].items():
        if pump not in skips and design and (pump + "#a") in design and pump in wells:
            well = wells[pump]
            if well not in largest or design[pump + "#a"] > state["pumps"][largest[well]][largest[well] + "#a"]:
                largest[well] = pump
    for pump, design in state["pumps"].items():
        if pump in skips or not design:
            continue
        if (pump + "#a") in design and largest.get(wells.get(pump)) != pump:
            design = dict(design, **{pump + "#a": 1.0})
        network = _Network(doc, with_pumps=True, settings=_pump_settings(settings, pump, pump in plain))
        if pump in network.pumps:
            doc = network.document(design)
    if storm is not None:
        storm.apply(doc)
    return doc


def _pump_settings(settings, pump, plain=False, conduits_sized=False):
    """Settings of the optimizer for one pump.  ``plain``: only the flows of
    the pump curve are scaled (pumps of a storage emptied by pumps): the
    number of pumps and the start/stop levels stay as entered."""
    settings = copy.copy(settings or OptimizerSettings())
    settings.optimize_conduits = False
    settings.optimize_pumps = True
    settings.pump_ids = (pump,) if pump is not None else ()
    if conduits_sized:
        settings.downstream_conduits_sized = True
    if plain:
        settings.max_starts_per_hour = 0.0
    return settings


def pumped_peak(out, pumps, each=False):
    """Peak of the total flow [L/s] of ``pumps`` (summed at every time step);
    with ``each`` also {pump: its own peak}."""
    series = read_series(out, links=list(pumps), max_points=10 ** 9)
    if series and series.get("links"):
        total = max((sum(values) for values in zip(*series["links"].values())), default=0.0)
        peaks = {p: max(series["links"].get(p) or [0.0]) for p in pumps}
    else:
        from .flow_direction import peak_forward_flows

        found = peak_forward_flows(out)
        peaks = {p: found.get(p.casefold(), 0.0) for p in pumps}
        total = sum(peaks.values())
    return (total, peaks) if each else total


def curve_volume(points, depth):
    return sv.tabular_volume(list(points), depth)


def _scaled(points, factor):
    """Areas scaled by ``factor``, never below a manhole's (no near-zero area)."""
    return sv.floored_curve([(float(d), float(a) * factor) for d, a in points])


# ------------------------------------------------------------- coordinator --

class Coordinator:
    """Size the selected structures together (see the module docstring).

    base_inp: INP of the network with the Chicago design storm.
    chicago: Storm; rectangular: [Storm] (one per duration).
    params: {"weirs": {weir: {"q_att_lps", "max_head_m", "kind", "cd",
    "q_design_lps", "q_down_max_lps", "width_m"}}, "count_overflow": bool,
    "limit_storage_to_crest": bool, "limit_storage_to_inlet": bool, "max_passes": int, "storage_roles": {}}
    run_solver(inp, rpt, out) runs SWMM; progress(text) may raise
    InterruptedError to cancel; log(text) records a line.
    """

    def __init__(self, base_inp, workdir, chicago, rectangular, params, run_solver,
                 settings=None, progress=None, log=None, include=None, run_many=None):
        self.base = InpDocument.read(base_inp) if isinstance(base_inp, str) else base_inp
        self.workdir = str(workdir)
        self.chicago = chicago
        self.rectangular = sorted(rectangular or [], key=lambda s: s.duration_min)
        self.params = dict(params or {})
        self.run_solver = run_solver
        # run_many([(inp, rpt, out), ...]) runs independent simulations at
        # once (parallel_runs.SwmmPool); without it they run one by one.
        self.run_many = run_many
        self.settings = settings or OptimizerSettings()
        self.progress = progress or (lambda text: None)
        self.log = log or (lambda text: None)
        self.structures = find_structures(self.base, self.params.get("storage_roles"), include)
        self.state = initial_state(self.base)
        # Storages emptied by pumps: the pumps are scaled to the entered Qlim
        # (0 = pumps kept as entered, only the volume is sized).
        qlims = self.params.get("pump_qlim") or {}
        network = _Network(self.base, with_pumps=True, settings=_pump_settings(self.settings, None, True))
        self.pump_capacity = {p: info["max_flow"] * network.flow_to_cms * 1000.0
                              for p, info in network.pumps.items()}
        for item in self.structures:
            if item["kind"] == "storage" and item.get("pumps"):
                item["pump_qlim_lps"] = float(qlims.get(item["id"]) or 0.0)
                if item["pump_qlim_lps"] > 0:
                    # Every pump running (a cascade at its highest level)
                    # delivers Qlim: one factor for all, so the pumps keep
                    # their proportions.
                    total = sum(self.pump_capacity.get(p, 0.0) for p in item["pumps"])
                    factor = round(item["pump_qlim_lps"] / total, 4) if total > 0 else 1.0
                    for pump in item["pumps"]:
                        self.state["pumps"][pump] = {pump: factor}
        self.state["plain_pumps"] = sorted(p for s in self.structures if s.get("pump_qlim_lps")
                                           for p in s["pumps"])
        self.input_diameters = dict(self.state["conduits"])
        # Smallest diameters allowed by the structures (the pipe that carries
        # Qatt on from a weir), on top of the ones entered by the user.
        self.min_diameters = {}
        if self.params.get("size_conduits") or (include is not None and CONDUITS_KEY in include):
            if not self.input_diameters:
                raise ValueError("The model has no circular conduit to size.")
            # Last in every pass: the pipes are sized for the flows that the
            # structures above them, already sized, let through.
            self.structures.append({"kind": "conduits", "id": "network", "node": None, "rain": CHICAGO,
                                    "key": CONDUITS_KEY, "below": 0, "count": len(self.input_diameters)})
        self.links = link_ends(self.base)
        self.nodes = node_table(self.base)
        self.simulations = 0
        self.passes = []
        self.details = {}
        os.makedirs(self.workdir, exist_ok=True)
        if any(s["kind"] == "storage" for s in self.structures) and not self.rectangular:
            raise ValueError("Storages are sized with rectangular storms: give at least one duration.")

    # ----------------------------------------------------------- running --
    def simulate(self, doc, folder, name="modello_swmm"):
        os.makedirs(folder, exist_ok=True)
        inp = os.path.join(folder, name + ".inp")
        rpt, out = inp[:-4] + ".rpt", inp[:-4] + ".out"
        doc.write(inp)
        self.run_solver(inp, rpt, out)
        self.simulations += 1
        return inp, rpt, out

    def simulate_many(self, items, name="modello_swmm"):
        """Write and run independent models [(doc, folder)] together (in
        parallel with ``run_many``); return their (inp, rpt, out) in order."""
        paths = []
        for doc, folder in items:
            os.makedirs(folder, exist_ok=True)
            inp = os.path.join(folder, name + ".inp")
            doc.write(inp)
            paths.append((inp, inp[:-4] + ".rpt", inp[:-4] + ".out"))
        if self.run_many is not None and len(paths) > 1:
            self.run_many(paths)
        else:
            for inp, rpt, out in paths:
                self.run_solver(inp, rpt, out)
        self.simulations += len(paths)
        return paths

    def _folder(self, *parts):
        return os.path.join(self.workdir, *[str(p) for p in parts])

    # ------------------------------------------------------------ weirs --
    def weir_context(self, weir_id):
        """Downstream conduit, node and downstream storage of a weir."""
        start = self.links[weir_id][0]
        others = [(link, a, b) for link, (a, b, section) in self.links.items()
                  if section != "WEIRS"]
        down = ws.downstream_link({"link_id": weir_id, "from_node": start}, others)
        if down is None or self.links[down][2] != "CONDUITS":
            raise ValueError("Weir {}: node {} needs a downstream conduit (the pipe that carries Qatt on)."
                             .format(weir_id, start))
        conduit = next(t for _i, t, _c in self.base.rows("CONDUITS") if t[0] == down)
        xs = next(t for _i, t, _c in self.base.rows("XSECTIONS") if t[0] == down)
        a, b = self.nodes[conduit[1]], self.nodes[conduit[2]]
        length = max(_float(conduit[3], 1.0), 1e-6)
        drop = a["invert"] + _float(conduit[5], 0.0) - b["invert"] - _float(conduit[6], 0.0)
        # The pipe as it is now: the conduit sizing may have changed it.
        pipe = {"shape": xs[1].upper(), "geom1": self.state["conduits"].get(down, _float(xs[2], 0.3)), "geom2": _float(xs[3], 0.0) if len(xs) > 3 else 0.0,
                "slope": max(drop / length, ws.MIN_SLOPE), "n": _float(conduit[4], 0.013), "id": down,
                "length": length}
        incoming = [self.state["conduits"].get(t[0], _float(t[2], 0.0)) for _i, t, _c in self.base.rows("XSECTIONS")
                    if t[0] in self.links and self.links[t[0]][1] == start and self.links[t[0]][2] == "CONDUITS"]
        inlets = [t for _i, t, _c in self.base.rows("CONDUITS")
                  if t[0] in self.links and self.links[t[0]][1] == start and self.links[t[0]][2] == "CONDUITS"]
        incoming_pipe = None
        if inlets:
            sections = {t[0]: t for _i, t, _c in self.base.rows("XSECTIONS")}
            inlet = max(inlets, key=lambda t: self.state["conduits"].get(t[0], _float(sections[t[0]][2], 0.0)))
            up, xi = self.nodes[inlet[1]], sections[inlet[0]]
            fall = up["invert"] + _float(inlet[5], 0.0) - self.nodes[start]["invert"] - _float(inlet[6], 0.0)
            incoming_pipe = {"shape": xi[1].upper(), "geom1": self.state["conduits"].get(inlet[0], _float(xi[2], 0.3)),
                             "geom2": _float(xi[3], 0.0) if len(xi) > 3 else 0.0,
                             "slope": max(fall / max(_float(inlet[3], 1.0), 1e-6), ws.MIN_SLOPE),
                             "n": _float(inlet[4], 0.013), "id": inlet[0]}
        storage = None
        curves = storage_curves(self.base)
        if conduit[2] in curves:
            storage = {"node_id": conduit[2], "invert": self.nodes[conduit[2]]["invert"],
                       "max_depth": max(d for d, _a in curves[conduit[2]][1])}
        return {"node": start, "down": down, "pipe": pipe, "invert": self.nodes[start]["invert"],
                "node_depth": self.nodes[start]["depth"], "incoming": max(incoming, default=pipe["geom1"]),
                "storage": storage, "incoming_pipe": incoming_pipe}

    def size_weir(self, item, pass_no):
        weir_id = item["id"]
        p = dict(ws_defaults(), **(self.params.get("weirs", {}).get(weir_id) or {}))
        if not p.get("q_att_lps") or p["q_att_lps"] <= 0:
            raise ValueError("Weir {}: enter the activation flow Qatt.".format(weir_id))
        ctx = self.weir_context(weir_id)
        folder = self._folder("pass_{}".format(pass_no), item["key"].replace(":", "_"))
        weir = self.state["weirs"][weir_id]
        q_att = float(p["q_att_lps"])
        self.fit_weir_pipe(weir_id, ctx, q_att, pass_no)

        def run(label, crest, length, target):
            trial = copy.deepcopy(self.state)
            trial["weirs"][weir_id] = self._weir_values(ctx, crest, length, target and dict(target, coeff=coeff),
                                                        weir)
            _inp, _rpt, out = self.simulate(compose(self.base, trial, self.chicago, self.settings),
                                            os.path.join(folder, label))
            return ws.simulated(out, ctx["node"], weir_id, ctx["down"], crest)

        q_design = float(p.get("q_design_lps") or 0.0)
        if q_design <= 0:
            self.progress("Pass {} · weir {}: design inflow".format(pass_no, weir_id))
            q_design = run("inflow", ws.normal_depth(ctx["pipe"], q_att / 1000.0), 50.0, None)["max_inflow_lps"]
        target = ws.design(ctx["pipe"], q_att, q_design, float(p["max_head_m"]), p["kind"], p.get("cd"),
                           float(p.get("width_m") or 0.0) or ctx["incoming"], p.get("q_down_max_lps") or None,
                           ctx["node_depth"], ctx["incoming_pipe"])
        record = self.details.setdefault(item["key"], {"rounds": []})
        coeff = target["coeff"]
        if pass_no == 1 or not record.get("sized") or not record.get("converged"):
            crest, length = target["crest_m"], target["length_m"]
        else:
            # Later passes start from the size found before: only the effect
            # of the structures around it is left to correct.
            crest, length = weir["offset"], weir["width"]
            if ws.length_held(target) and weir.get("type") == target["swmm_type"]:
                length, coeff = target["length_m"], weir["coeff"]
        history, final, rounds = [], None, []
        backwater = False
        for round_no in range(1, ws.MAX_ROUNDS + 1):
            self.progress("Pass {} · weir {} round {}: crest {:.3f} m, length {:.2f} m".format(
                pass_no, weir_id, round_no, crest, length))
            result = run("round_{}".format(round_no), crest, length, target)
            history.append((crest, result["activation_lps"]))
            flow_ok, head_ok = ws.check(result, target, q_att, length)
            rounds.append({"pass": pass_no, "round": round_no, "crest_m": crest, "length_m": length,
                           "activation_lps": result["activation_lps"], "max_head_m": result["max_head_m"],
                           "max_backflow_lps": result["max_backflow_lps"], "spilled_m3": result["spilled_m3"],
                           "flow_ok": flow_ok, "head_ok": head_ok})
            final = result
            if flow_ok and head_ok:
                break
            new_crest, new_length = ws.corrected(ctx["pipe"], {"crest_m": crest, "length_m": length},
                                                 result, target, history)
            # The uniform-flow crest is only corrected for local effects. A
            # crest that would have to rise by more than the design head is
            # chasing backwater from downstream (a storage or a pump station
            # too small to take the flow passed on): keep the design crest and
            # let the structures downstream be sized first.
            if ws.backwater_held(new_crest, target):
                crest = target["crest_m"]
                length, coeff = ws.hold_length(target, length, new_length, coeff)
                backwater = True
                self.log("Pass {} - weir {}: the activation is held down by backwater from downstream; "
                         "the design crest is kept until the structures downstream are sized.".format(
                             pass_no, weir_id))
                break
            new_crest = max(new_crest, 0.5 * target["crest_m"])
            new_length, new_coeff = ws.hold_length(target, length, new_length, coeff)
            if abs(new_crest - crest) < 1e-4 and abs(new_length - length) < 1e-3 and \
                    abs(new_coeff - coeff) < 1e-4 * coeff:
                break
            crest, length, coeff = new_crest, new_length, new_coeff
        self.state["weirs"][weir_id] = self._weir_values(ctx, crest, length, dict(target, coeff=coeff), weir)
        converged = bool(rounds and rounds[-1]["flow_ok"] and rounds[-1]["head_ok"])
        record.update(sized=True, design=target, converged=converged, node=ctx["node"], backwater=backwater,
                      crest_elevation=ctx["invert"] + crest, downstream=ctx["down"],
                      activation_lps=final["activation_lps"] if final else None,
                      max_head_m=final["max_head_m"] if final else None)
        record["rounds"].extend(rounds)
        self.log("Pass {} - weir {}: crest {:.3f} m (elevation {:.2f} m), length {:.2f} m, activation {} "
                 "(Qatt {:.1f} L/s), head {:.3f} m (design {:.3f}){}.".format(
                     pass_no, weir_id, crest, ctx["invert"] + crest, length,
                     "never" if not final or final["activation_lps"] is None else "{:.1f} L/s".format(
                         final["activation_lps"]),
                     q_att, final["max_head_m"] if final else 0.0, target["head_m"],
                     "" if converged else " - NOT converged"))
        shutil.rmtree(folder, ignore_errors=True)

    def sizes_conduits(self):
        return any(s["kind"] == "conduits" for s in self.structures)

    def fit_weir_pipe(self, weir_id, ctx, q_att, pass_no):
        """When the conduits are sized too, the pipe downstream of a weir must
        at least carry Qatt within the filling limit (the crest is set on that
        flow): it is enlarged along the catalogue if needed, and it is never
        made smaller than that by the conduit sizing."""
        down, pipe = ctx["down"], ctx["pipe"]
        if not self.sizes_conduits() or down not in self.state["conduits"] or pipe["shape"] != "CIRCULAR":
            return
        limit = min(max(self.settings.max_fill_pct / 100.0, 0.05), 0.938)
        sizes = sorted(float(d) for d in self.settings.diameters_m)
        diameter = pipe["geom1"]
        while ws.manning_flow(dict(pipe, geom1=diameter), limit * diameter) * 1000.0 < q_att:
            bigger = next((d for d in sizes if d > diameter + 1e-9), None)
            if bigger is None:
                break
            diameter = bigger
        self.min_diameters[down] = max(diameter, self.min_diameters.get(down, 0.0))
        if diameter > pipe["geom1"] + 1e-9:
            self.log("Pass {} - weir {}: conduit {} enlarged from Ø {:.2f} to {:.2f} m to carry Qatt {:.1f} L/s "
                     "within the {:g} % filling limit.".format(pass_no, weir_id, down, pipe["geom1"], diameter,
                                                               q_att, self.settings.max_fill_pct))
            self.state["conduits"][down] = diameter
            pipe["geom1"] = diameter

    @staticmethod
    def _weir_values(ctx, crest, length, target, old):
        head = target["head_m"] if target else 0.3
        return {"type": target["swmm_type"] if target else old["type"],
                "coeff": target["coeff"] if target else old["coeff"],
                "offset": crest, "width": length,
                "height": max(ctx["node_depth"] - crest, 1.5 * head)}

    # --------------------------------------------------------- orifices --
    def size_orifice(self, item, pass_no):
        """Standalone flow-limited orifice, Chicago storm."""
        from .flow_direction import peak_forward_flows

        orifice, qlim = item["id"], item["qmax_lps"]
        folder = self._folder("pass_{}".format(pass_no), item["key"].replace(":", "_"))
        peak = None
        for round_no in range(1, ORIFICE_ROUNDS + 1):
            self.progress("Pass {} · orifice {} round {}".format(pass_no, orifice, round_no))
            _inp, _rpt, out = self.simulate(compose(self.base, self.state, self.chicago, self.settings),
                                            os.path.join(folder, "round_{}".format(round_no)))
            peak = peak_forward_flows(out).get(orifice.casefold(), 0.0)
            if peak <= 0 or abs(peak - qlim) / qlim <= sv.ORIFICE_TOLERANCE:
                break
            self.state["orifices"][orifice] = _next_diameter(self.state["orifices"][orifice], qlim, peak)
        self.details[item["key"]] = {"diameter_m": self.state["orifices"][orifice], "peak_lps": peak,
                                     "qmax_lps": qlim}
        self.log("Pass {} - orifice {}: Ø {:.3f} m, peak {:.1f} L/s (Qlim {:g}).".format(
            pass_no, orifice, self.state["orifices"][orifice], peak or 0.0, qlim))
        shutil.rmtree(folder, ignore_errors=True)

    # --------------------------------------------------------- storages --
    def crest_limit(self, storage):
        """(useful depth [m], weir) when a weir upstream of the storage has its
        crest below the top of the storage, else (None, None)."""
        if not self.params.get("limit_storage_to_crest", True):
            return None, None
        upstream = upstream_nodes(self.links, storage)
        invert = self.nodes[storage]["invert"]
        best = (None, None)
        for weir_id, values in self.state["weirs"].items():
            start, end, _section = self.links[weir_id]
            if start not in upstream or end in upstream or end == storage:
                continue
            depth = self.nodes[start]["invert"] + values["offset"] - invert
            if best[0] is None or depth < best[0]:
                best = (depth, weir_id)
        top = max(d for d, _a in self.state["storages"][storage])
        if best[0] is None or best[0] >= top - 1e-3:
            return None, None
        if best[0] <= 0.05:
            self.log("Warning: the crest of weir {} is at or below the invert of storage {}: "
                     "the storage cannot be kept below it.".format(best[1], storage))
            return None, None
        return best

    def inlet_limit(self, storage):
        """(useful depth [m], conduit) when a sewer entering the storage would
        be filled above the filling limit before the storage is full, else
        (None, None).  The storage level is the water level at the outlet of
        the incoming sewers: above their filling limit they are backed up and
        hold the volume that the storage should hold (a large sewer upstream
        of a small storage makes the storage look unnecessary and then
        sloshes with it)."""
        if not self.params.get("limit_storage_to_inlet", True):
            return None, None
        fill = float(self.settings.max_fill_pct or 0.0) / 100.0
        if fill <= 0:
            return None, None
        heights = {t[0]: _float(t[2], 0.0) for _i, t, _c in self.base.rows("XSECTIONS") if len(t) >= 3}
        options = {t[0].upper(): t[1].upper() for _i, t, _c in self.base.rows("OPTIONS") if len(t) >= 2}
        elevation = options.get("LINK_OFFSETS", "DEPTH") == "ELEVATION"
        invert = self.nodes[storage]["invert"]
        best = (None, None)
        for _i, t, _c in self.base.rows("CONDUITS"):
            if len(t) < 7 or t[2] != storage:
                continue
            height = self.state["conduits"].get(t[0], heights.get(t[0], 0.0))
            if not height:
                continue
            offset = 0.0 if t[6] == "*" else _float(t[6], 0.0)
            if elevation and t[6] != "*":
                offset -= invert
            depth = max(0.0, offset) + fill * height
            if best[0] is None or depth < best[0]:
                best = (depth, t[0])
        top = max(d for d, _a in self.state["storages"][storage])
        if best[0] is None or best[0] >= top - 1e-3 or best[0] <= 0.05:
            return None, None
        return best

    def run_durations(self, folder, label):
        from .flow_direction import peak_forward_flows

        runs = []
        self.progress("{} · {} rectangular storms".format(label, len(self.rectangular)))
        paths = self.simulate_many([(compose(self.base, self.state, storm, self.settings),
                                     os.path.join(folder, "D{}".format(storm.duration_min)))
                                    for storm in self.rectangular])
        for storm, (inp, rpt, out) in zip(self.rectangular, paths):
            runs.append({"duration_min": storm.duration_min, "inp": inp, "rpt": rpt, "out": out,
                         "peaks": peak_forward_flows(out), "storages": sv.storage_maxima(inp, out)})
        return runs

    def size_storage(self, item, pass_no):
        storage = item["id"]
        limits = item["limits"]
        count_overflow = bool(self.params.get("count_overflow", False))
        folder = self._folder("pass_{}".format(pass_no), item["key"].replace(":", "_"))
        depth_limit, weir = self.crest_limit(storage)
        inlet_depth, inlet = self.inlet_limit(storage)
        starts = [_float(t[5], 0.0) for _i, t, _c in self.base.rows("PUMPS")
                  if len(t) > 5 and t[0] in (item.get("pumps") or ())]
        if inlet_depth is not None and starts and max(starts) > inlet_depth:
            # The user's pump levels come first: a storage emptied by pumps
            # that start higher must fill up to them.
            self.log("Pass {} - storage {}: its pumps start at {:.2f} m, above the filling limit of the incoming "
                     "sewer {} ({:.2f} m): the sewer is backed up when they run.".format(
                         pass_no, storage, max(starts), inlet, inlet_depth))
            inlet_depth, inlet = None, None
        if inlet_depth is not None and (depth_limit is None or inlet_depth < depth_limit):
            depth_limit, weir = inlet_depth, None
        else:
            inlet = None
        curve = self.state["storages"][storage]
        top = max(d for d, _a in curve)
        useful = depth_limit if depth_limit is not None else top
        if weir is not None:
            self.log("Pass {} - storage {}: useful depth limited to {:.2f} m of {:.2f} m, below the crest of "
                     "weir {} upstream.".format(pass_no, storage, depth_limit, top, weir))
        if inlet is not None:
            self.log("Pass {} - storage {}: useful depth limited to {:.2f} m of {:.2f} m, the filling limit of "
                     "the incoming sewer {}.".format(pass_no, storage, depth_limit, top, inlet))
        pumps, pump_qlim = item.get("pumps") or [], float(item.get("pump_qlim_lps") or 0.0)
        weir_flow = self.pump_limit_check(item, pass_no) if pumps and pump_qlim > 0 else None
        history, record, runs, orifice_rounds, pump_rounds = [], None, [], [], []
        rounds = STORAGE_ROUNDS
        for storage_round in range(1, rounds + 1):
            # One single orifice for every duration: sized on the duration
            # with the largest discharge (highest level in the storage).
            # The pumps of a storage emptied by pumps are its outlet too:
            # they are already scaled to Qlim (see __init__), only their
            # largest pumped flow is recorded.
            for orifice_round in range(1, sv.MAX_SIZING_ROUNDS + 1):
                runs = self.run_durations(
                    os.path.join(folder, "s{}_o{}".format(storage_round, orifice_round)),
                    "Pass {} · storage {} round {}".format(pass_no, storage, storage_round))
                pumped = self.pumped_flow(pumps, runs) if pumps else None
                if pumped:
                    pump_rounds.append({"factor": self.pump_factor(pumps), "peak_lps": pumped[1],
                                        "governing_duration_min": pumped[0]["duration_min"]})
                if not limits:
                    break
                governing = sv.governing_runs(runs, limits) if limits else {}
                off = {o: (run, peak) for o, (run, peak) in governing.items()
                       if peak > 0 and abs(peak - limits[o]) / limits[o] > sv.ORIFICE_TOLERANCE}
                if limits:
                    orifice_rounds.append({o: {"diameter_m": self.state["orifices"][o], "peak_lps": peak,
                                               "governing_duration_min": run["duration_min"]}
                                           for o, (run, peak) in governing.items()})
                if not off or orifice_round == sv.MAX_SIZING_ROUNDS:
                    break
                for o, (run, peak) in off.items():
                    self._size_on_storm(o, limits[o], run["duration_min"], peak,
                                        os.path.join(folder, "orifice_{}".format(o)))
            required, governing = sv.required_volume(runs, storage, count_overflow)
            if required is None:
                break
            values = governing["storages"][storage]
            capacity = curve_volume(self.state["storages"][storage], useful)
            lost = max(sv.lost_volume(r["storages"].get(storage) or {}, count_overflow) for r in runs)
            flooding = max((r["storages"].get(storage) or {}).get("flooding_m3", 0.0) for r in runs)
            max_level = max((r["storages"].get(storage) or {}).get("max_depth_m", 0.0) for r in runs)
            history.append((capacity, required))
            ok = sv.storage_converged(capacity, required, lost)
            if depth_limit is not None:
                # Above the useful depth the storage does not flood, it fills
                # towards the weir: the volume must also not be exceeded.
                ok = ok and required <= 1.005 * capacity
            # No volume needed (the outlet alone keeps Qlim): the storage
            # becomes a manhole instead of shrinking towards a zero area.
            current = self.state["storages"][storage]
            not_needed = sv.storage_not_needed(current, useful, required, lost)
            manhole = not_needed and sv.is_manhole(current)
            ok = ok or manhole
            record = {"volume_m3": capacity, "full_volume_m3": curve_volume(self.state["storages"][storage], top),
                      "required_m3": required, "flooding_m3": flooding, "max_depth_m": max_level,
                      "useful_depth_m": useful, "limited_by_weir": weir,
                      "limited_by_inlet": inlet,
                      "critical_duration_min": governing["duration_min"], "converged": ok,
                      "not_needed": manhole, "max_volume_m3": values["max_volume_m3"],
                      "rounds": [{"volume_m3": v, "required_m3": r} for v, r in history],
                      "orifices": {o: {"diameter_m": self.state["orifices"][o], "qmax_lps": q}
                                   for o, q in limits.items()},
                      "orifice_rounds": orifice_rounds}
            if pumps:
                last = pump_rounds[-1] if pump_rounds else {}
                factor = self.pump_factor(pumps)
                record["pumps"] = {"ids": list(pumps), "qlim_lps": pump_qlim or None, "factor": factor,
                                   "flow_lps": {p: self.pump_capacity.get(p, 0.0) * factor for p in pumps},
                                   "peak_lps": last.get("peak_lps"),
                                   "governing_duration_min": last.get("governing_duration_min"),
                                   "weir_flow_lps": weir_flow, "rounds": pump_rounds}
            self.log("Pass {} - storage {} round {}: volume {:.1f} m³ (to {:.2f} m), required {:.1f} m³ at D {}{}."
                     .format(pass_no, storage, storage_round, capacity, useful, required,
                             sv.hours_label(governing["duration_min"]), " - converged" if ok else ""))
            if ok or storage_round == rounds:
                break
            if not_needed:
                self.log("Pass {} - storage {}: no volume needed, kept as a manhole of {:g} m².".format(
                    pass_no, storage, sv.MIN_STORAGE_AREA_M2))
                self.state["storages"][storage] = sv.manhole_curve(current)
                continue
            target = next_volume(history)
            self.state["storages"][storage] = _scaled(self.state["storages"][storage], target / capacity)
        if record is not None:
            if limits and orifice_rounds:
                last = orifice_rounds[-1]
                for o in limits:
                    record["orifices"][o].update(peak_lps=last[o]["peak_lps"],
                                                 governing_duration_min=last[o]["governing_duration_min"])
            record["curve"] = [list(p) for p in self.state["storages"][storage]]
            self.details[item["key"]] = record
        shutil.rmtree(folder, ignore_errors=True)

    def pumped_flow(self, pumps, runs):
        """(run, peak [L/s]) of the duration with the largest total flow of
        ``pumps``, or None when no run could be read."""
        best = None
        for run in runs:
            peak = pumped_peak(run["out"], pumps)
            if best is None or peak > best[1]:
                best = (run, peak)
        return best

    def pump_factor(self, pumps):
        """Factor applied to the curve flows of the pumps of a storage (one
        for all of them, so they keep their proportions)."""
        pump = pumps[0]
        return float((self.state["pumps"].get(pump) or {}).get(pump, 1.0))

    def pump_limit_check(self, item, pass_no):
        """The flow passed on by the overflow weirs upstream (L/s), logged
        when the pumps' Qlim is below it: the storage then fills up to the
        weir crest and the weir spills before Qatt.  Qlim is not changed."""
        minimum, weirs = self.passed_on_flow(item)
        qlim = float(item.get("pump_qlim_lps") or 0.0)
        if minimum > 0 and qlim < minimum * (1 - sv.ORIFICE_TOLERANCE):
            self.log("Pass {} - storage {}: the pumps' Qlim {:g} L/s is below the {:.1f} L/s passed on by "
                     "weir(s) {}: the storage backs water up to the weir.".format(
                         pass_no, item["id"], qlim, minimum, ", ".join(weirs)))
        return minimum or None

    def _size_on_storm(self, orifice, qlim, duration, peak, folder):
        """Resize one orifice on its governing rectangular storm."""
        from .flow_direction import peak_forward_flows

        storm = next(s for s in self.rectangular if s.duration_min == duration)
        for round_no in range(1, ORIFICE_ROUNDS + 1):
            self.state["orifices"][orifice] = _next_diameter(self.state["orifices"][orifice], qlim, peak)
            _inp, _rpt, out = self.simulate(compose(self.base, self.state, storm, self.settings),
                                            os.path.join(folder, str(round_no)))
            peak = peak_forward_flows(out).get(orifice.casefold(), 0.0)
            if peak <= 0 or abs(peak - qlim) / qlim <= sv.ORIFICE_TOLERANCE:
                return

    # ------------------------------------------------------------ pumps --
    def station_group(self, pump):
        """Pumps sized in the loop that leave the same wet well as ``pump``
        (structure order): they are one station, sized together."""
        well = self.links[pump][0]
        plain = set(self.state.get("plain_pumps") or ())
        return [s["id"] for s in self.structures
                if s["kind"] == "pump" and s["id"] not in plain and self.links[s["id"]][0] == well]

    def size_pump(self, item, pass_no):
        pump = item["id"]
        group = self.station_group(pump) or [pump]
        if group[0] != pump:
            # Already sized with the first pump of its wet well.
            return
        folder = self._folder("pass_{}".format(pass_no), item["key"].replace(":", "_"))
        self.progress("Pass {} · pump station {}".format(pass_no, pump))
        # With the conduits sized in the loop, the sewers draining to the wet
        # well are sized here together with the station, every pass from the
        # entered diameters: the station grows first (then its wet well), the
        # sewers only for what they carry. Sized apart, sewers enlarged in one
        # pass hold the volume and let the station shrink in the next one, and
        # the backed-up sewers slosh with the wet well.
        feeders = self.feeder_conduits(pump)
        state = self.state
        if feeders:
            state = copy.deepcopy(self.state)
            for link in feeders:
                state["conduits"][link] = max(self.input_diameters[link], self.min_diameters.get(link, 0.0))
        base = compose(self.base, state, self.chicago, self.settings, skip_pump=group)
        inp, rpt, _out = self.simulate(base, os.path.join(folder, "base"))
        settings = _pump_settings(self.settings, pump, conduits_sized=self.sizes_conduits())
        settings.pump_ids = tuple(group)
        if feeders:
            settings.optimize_conduits = True
            settings.conduit_ids = tuple(sorted(feeders))
        minimum, weirs = self.passed_on_flow(item)
        if minimum > 0 and self.params.get("pump_takes_weir_flow", True):
            settings.pump_min_flow = {pump: minimum}
            self.log("Pass {} - pump station {}: pumps at least the {:.1f} L/s passed on by weir(s) {}.".format(
                pass_no, pump, minimum, ", ".join(weirs)))
        progress = self.progress

        def step(run, action, metrics):
            progress("Pass {} · pump station {} · run {}: {}".format(pass_no, pump, run, action))

        try:
            result = optimize(inp, rpt, os.path.join(folder, "trials"), settings, self._counted_solver, step)
        except ValueError as error:
            # E.g. an unstable run while the structures upstream are still far
            # from their size: keep the station and try again next pass.
            self.log("Pass {} - pump station {} not sized in this pass: {}".format(pass_no, pump, error))
            for member in group:
                self.details.setdefault("pump:" + member, {})["error"] = str(error)
            shutil.rmtree(folder, ignore_errors=True)
            return
        for link in feeders:
            self.state["conduits"][link] = float(result.design.get(link, state["conduits"][link]))
        for member in group:
            key = "pump:" + member
            self.state["pumps"][member] = {k: v for k, v in result.design.items()
                                           if k == member or k.startswith(member + "#")}
            info = result.pumps.get(member, {})
            history = (self.details.get(key) or {}).get("history") or []
            self.details[key] = dict(info, feasible=result.feasible, trials=result.simulations,
                                     history=history + _trial_history(result.trials, pass_no))
            if info:
                self.log("Pass {} - pump station {}: {} duty pump(s) of {:.1f}, total x{:.2f}, wet well x{:.2f}, "
                         "start-ups {}/h{}.".format(
                             pass_no, member, info.get("duty_pumps", 1), info.get("flow_per_pump") or 0.0,
                             info.get("factor") or 1.0, info.get("wet_well_area_factor") or 1.0,
                             info.get("starts_per_hour"),
                             "" if info.get("starts_ok") in (None, True) else " - LIMIT EXCEEDED"))
        shutil.rmtree(folder, ignore_errors=True)

    def fed_conduits(self):
        fed = set()
        for item in self.structures:
            if item["kind"] == "pump":
                fed |= self.feeder_conduits(item["id"])
        return fed

    def feeder_conduits(self, pump):
        """Circular conduits draining to the wet well of a pump station sized
        in the loop (none when the conduits are not sized here)."""
        if not self.sizes_conduits() or pump in set(self.state.get("plain_pumps") or ()):
            return set()
        nodes = gravity_upstream(self.links, self.links[pump][0]) | {self.links[pump][0]}
        return {link for link in self.input_diameters
                if self.links[link][0] in nodes and self.links[link][1] in nodes}

    def passed_on_flow(self, item):
        """(flow [L/s], weirs): the design flow that the sized overflow weirs
        upstream of a pump station pass on downstream.  The station must pump
        at least that much, or its wet well backs water up to the weir crest
        and the weir spills before Qatt.  Only the last weir on each path
        counts (a weir further up is already included in it), and a weir
        whose water reaches the station through a detention storage does not
        count: that storage's outlet limits what goes on downstream."""
        detention = {s["node"] for s in self.structures if s["kind"] == "storage" and s["node"] != item["node"]}
        reach = {}
        for weir_id in self.state["weirs"]:
            detail = self.details.get("weir:" + weir_id) or {}
            design = detail.get("design")
            if not design:
                continue
            node = self.links[weir_id][0]
            below = downstream_nodes(self.links, node)
            if item["node"] in below and not any(
                    d in below and item["node"] in downstream_nodes(self.links, d) for d in detention):
                reach[weir_id] = (node, below, float(design.get("q_down_design_lps") or 0.0))
        last = [w for w, (_node, _below, _q) in reach.items()
                if not any(other != w and reach[other][0] in reach[w][1] for other in reach)]
        return sum(reach[w][2] for w in last), sorted(last)

    def _counted_solver(self, inp, rpt, out):
        self.run_solver(inp, rpt, out)
        self.simulations += 1

    # --------------------------------------------------------- conduits --
    def conduit_settings(self):
        settings = copy.copy(self.settings)
        settings.optimize_conduits = True
        settings.optimize_pumps = False
        settings.pump_ids = ()
        settings.pump_min_flow = {}
        settings.start_diameters = dict(self.state["conduits"])
        # The sewers draining to a pump station are sized with the station.
        fed = self.fed_conduits()
        if fed:
            settings.conduit_ids = tuple(sorted(set(self.input_diameters) - fed))
        if self.params.get("conduit_max_simulations"):
            settings.max_simulations = int(self.params["conduit_max_simulations"])
        return settings

    def size_conduits(self, item, pass_no):
        """Circular conduit diameters of the whole network, Chicago storm,
        every structure at its current size (see the module docstring)."""
        folder = self._folder("pass_{}".format(pass_no), "conduits")
        os.makedirs(folder, exist_ok=True)
        # The diameters entered by the user are the smallest allowed.
        floor = copy.deepcopy(self.state)
        fed = self.fed_conduits()
        floor["conduits"] = {link: (self.state["conduits"][link] if link in fed
                                    else max(d, self.min_diameters.get(link, 0.0)))
                             for link, d in self.input_diameters.items()}
        base_inp = os.path.join(folder, "input_diameters.inp")
        compose(self.base, floor, self.chicago, self.settings).write(base_inp)
        self.progress("Pass {} · conduits: network with the Chicago storm".format(pass_no))
        _inp, rpt, _out = self.simulate(compose(self.base, self.state, self.chicago, self.settings),
                                        os.path.join(folder, "start"))
        progress = self.progress

        def step(run, action, metrics):
            progress("Pass {} · conduits · run {}: {}".format(pass_no, run, action))

        before = dict(self.state["conduits"])
        try:
            result = optimize(base_inp, rpt, os.path.join(folder, "trials"), self.conduit_settings(),
                              self._counted_solver, step)
        except ValueError as error:
            # E.g. an unstable run while the structures are still far from
            # their size: keep the pipes and try again next pass.
            self.log("Pass {} - conduits not sized in this pass: {}".format(pass_no, error))
            self.details.setdefault(item["key"], {})["error"] = str(error)
            shutil.rmtree(folder, ignore_errors=True)
            return
        for link in self.state["conduits"]:
            if link in result.design:
                self.state["conduits"][link] = float(result.design[link])
        final = hydraulic_metrics(result.best_rpt, self.settings, set(self.links_of("CONDUITS")))
        changed = sorted(link for link, d in self.state["conduits"].items() if abs(d - before[link]) > 1e-9)
        enlarged = sorted(link for link, d in self.state["conduits"].items()
                          if d > self.input_diameters[link] + 1e-9)
        record = self.details.setdefault(item["key"], {"rounds": []})
        record.pop("error", None)
        record.update(feasible=result.feasible, enlarged=len(enlarged), count=len(self.input_diameters),
                      flood_m3=final["flood_m3"], overload_pct=final["overload_pct"],
                      critical_links=final["critical_links"], flooded_nodes=final["flooded_nodes"],
                      catalogue_m=sorted(float(d) for d in self.settings.diameters_m))
        record["rounds"].append({"pass": pass_no, "trials": result.simulations, "changed": changed,
                                 "enlarged": len(enlarged), "feasible": result.feasible,
                                 "flood_m3": final["flood_m3"], "overload_pct": final["overload_pct"],
                                 "history": _trial_history(result.trials, pass_no)})
        self.log("Pass {} - conduits: {} of {} enlarged above the input diameter, {} changed in this pass, "
                 "{} trial runs{}.".format(pass_no, len(enlarged), len(self.input_diameters), len(changed),
                                          result.simulations, "" if result.feasible else " - limits NOT met"))
        shutil.rmtree(folder, ignore_errors=True)

    def links_of(self, section):
        return [link for link, (_a, _b, s) in self.links.items() if s == section]

    def conduit_table(self, velocity=None):
        """[{id, length_m, input_m, final_m, changed, v_max_ms}] of the circular
        conduits (v_max_ms: Chicago storm, final sizes, when ``velocity`` is
        given)."""
        lengths = {t[0]: _float(t[3], 0.0) for _i, t, _c in self.base.rows("CONDUITS") if len(t) >= 4}
        speeds = (velocity or {}).get("velocities") or {}
        return [{"id": link, "length_m": lengths.get(link), "input_m": self.input_diameters[link],
                 "final_m": d, "changed": abs(d - self.input_diameters[link]) > 1e-9,
                 "v_max_ms": speeds.get(link)}
                for link, d in self.state["conduits"].items()]

    # ------------------------------------------------------------ passes --
    def snapshot(self):
        return copy.deepcopy(self.state)

    def changes(self, before):
        """Structures whose size changed beyond the tolerances since ``before``."""
        changed = []
        for item in self.structures:
            key, sid = item["key"], item["id"]
            if item["kind"] == "weir":
                old, new = before["weirs"][sid], self.state["weirs"][sid]
                if abs(old["offset"] - new["offset"]) > CREST_TOLERANCE_M or \
                        abs(old["width"] - new["width"]) > LENGTH_TOLERANCE * max(old["width"], 1e-6):
                    changed.append(key)
            elif item["kind"] == "orifice":
                if _relative(before["orifices"][sid], self.state["orifices"][sid]) > DIAMETER_TOLERANCE:
                    changed.append(key)
            elif item["kind"] == "storage":
                old = curve_volume(before["storages"][sid], max(d for d, _a in before["storages"][sid]))
                new = curve_volume(self.state["storages"][sid], max(d for d, _a in self.state["storages"][sid]))
                pumps = item.get("pumps") or []
                if _relative(old, new) > VOLUME_TOLERANCE or any(
                        _relative(before["orifices"][o], self.state["orifices"][o]) > DIAMETER_TOLERANCE
                        for o in item["outlets"]) or any(
                        _relative((before["pumps"].get(p) or {}).get(p, 1.0),
                                  (self.state["pumps"].get(p) or {}).get(p, 1.0)) > DIAMETER_TOLERANCE
                        for p in pumps):
                    changed.append(key)
            elif item["kind"] == "pump":
                if _pump_design(before["pumps"].get(sid), sid) != _pump_design(self.state["pumps"].get(sid), sid):
                    changed.append(key)
            elif item["kind"] == "conduits":
                if any(abs(d - before["conduits"].get(link, d)) > 1e-9 for link, d in self.state["conduits"].items()):
                    changed.append(key)
        return changed

    def summary(self):
        """{key: short values} of every structure in the current state."""
        values = {}
        for item in self.structures:
            sid = item["id"]
            if item["kind"] == "weir":
                w = self.state["weirs"][sid]
                values[item["key"]] = {"crest_m": w["offset"], "length_m": w["width"],
                                       "crest_elevation": self.nodes[item["node"]]["invert"] + w["offset"]}
            elif item["kind"] == "orifice":
                values[item["key"]] = {"diameter_m": self.state["orifices"][sid]}
            elif item["kind"] == "storage":
                curve = self.state["storages"][sid]
                values[item["key"]] = {"volume_m3": curve_volume(curve, max(d for d, _a in curve)),
                                       "orifices": {o: self.state["orifices"][o] for o in item["outlets"]}}
                detail = self.details.get(item["key"]) or {}
                if detail.get("useful_depth_m") is not None:
                    values[item["key"]]["useful_volume_m3"] = detail["volume_m3"]
                    values[item["key"]]["useful_depth_m"] = detail["useful_depth_m"]
                if item.get("pumps"):
                    factor = self.pump_factor(item["pumps"])
                    values[item["key"]]["pumps"] = {
                        "factor": factor, "qlim_lps": item.get("pump_qlim_lps") or None,
                        "flow_lps": sum(self.pump_capacity.get(p, 0.0) for p in item["pumps"]) * factor}
            elif item["kind"] == "pump":
                d = self.details.get(item["key"]) or {}
                values[item["key"]] = {"factor": d.get("factor", 1.0), "duty_pumps": d.get("duty_pumps", 1),
                                       "flow_per_pump": d.get("flow_per_pump"),
                                       "starts_per_hour": d.get("starts_per_hour")}
            elif item["kind"] == "conduits":
                values[item["key"]] = conduit_values(self.input_diameters, self.state["conduits"])
        return values

    def run(self):
        if not self.structures:
            raise ValueError("There is no weir, storage, flow-limited orifice, pump station or conduit to size.")
        self.log("Coordinated sizing, upstream to downstream: " + ", ".join(
            "{} ({})".format(s["key"], "Chicago" if s["rain"] == CHICAGO else "rectangular storms")
            for s in self.structures))
        max_passes = max(1, int(self.params.get("max_passes") or MAX_PASSES))
        sizers = {"weir": self.size_weir, "orifice": self.size_orifice,
                  "storage": self.size_storage, "pump": self.size_pump, "conduits": self.size_conduits}
        converged = False
        for pass_no in range(1, max_passes + 1):
            before = self.snapshot()
            start = self.simulations
            for item in self.structures:
                sizers[item["kind"]](item, pass_no)
            changed = self.changes(before)
            self.passes.append({"pass": pass_no, "changed": changed, "values": self.summary(),
                                "simulations": self.simulations - start})
            self.log("Pass {} complete: {} simulations, {}.".format(
                pass_no, self.simulations - start,
                "changed: " + ", ".join(changed) if changed else "no structure changed"))
            # One structure alone cannot be disturbed by another one: a
            # single pass is enough. Otherwise a pass with no change confirms
            # that the sizes are consistent with each other.
            if not changed or (pass_no == 1 and len(self.structures) == 1):
                converged = True
                break
        self.converged = converged
        return self.verify()

    # ------------------------------------------------------ verification --
    def verify(self):
        """Run the Chicago storm and every rectangular storm with the final
        sizes; return the result record (JSON-serialisable)."""
        from .flow_direction import peak_forward_flows

        final = self._folder("final")
        shutil.rmtree(final, ignore_errors=True)
        storages = [s for s in self.structures if s["kind"] == "storage"]
        rectangular = self.rectangular if storages else []
        self.progress("Final verification · {}{}".format(
            self.chicago.label, " + {} rectangular storms".format(len(rectangular)) if rectangular else ""))
        chicago_doc = compose(self.base, self.state, self.chicago, self.settings)
        emptying_limit = float(self.params.get("emptying_limit_h", sv.DEFAULT_EMPTYING_LIMIT_H) or 0.0)
        rect_docs = []
        for storm in rectangular:
            # Run on after the rain long enough to see the storages empty.
            doc = compose(self.base, self.state, storm, self.settings)
            sv.extend_after_rain(doc, sv.emptying_window_hours(emptying_limit))
            rect_docs.append((doc, os.path.join(final, "D{}".format(storm.duration_min))))
        # The Chicago storm and the rectangular storms are independent runs.
        paths = self.simulate_many([(chicago_doc, os.path.join(final, "chicago"))] + rect_docs)
        inp, rpt, out = paths[0]
        metrics = hydraulic_metrics(rpt, self.settings, {t[0] for _i, t, _c in self.base.rows("CONDUITS")})
        peaks = peak_forward_flows(out)
        checks, warnings = {}, []
        for item in self.structures:
            key, sid = item["key"], item["id"]
            if item["kind"] == "weir":
                w = self.state["weirs"][sid]
                down = (self.details.get(key) or {}).get("downstream")
                q_att = float((self.params.get("weirs", {}).get(sid) or {}).get("q_att_lps") or 0.0)
                res = ws.simulated(out, item["node"], sid, down, w["offset"]) if down else None
                if res:
                    checks[key] = {k: res[k] for k in ("activation_lps", "max_head_m", "max_inflow_lps",
                                                       "max_down_lps", "max_weir_lps", "spilled_m3",
                                                       "max_backflow_lps")}
                    checks[key]["q_att_lps"] = q_att
                    checks[key]["series"] = thin_series(res.get("series"))
                    if res["activation_lps"] is not None and q_att and \
                            abs(res["activation_lps"] - q_att) > ws.FLOW_TOLERANCE * q_att:
                        warnings.append("Weir {}: activation {:.1f} L/s instead of Qatt {:.1f} L/s with the "
                                        "Chicago storm.".format(sid, res["activation_lps"], q_att))
            elif item["kind"] == "orifice":
                peak = peaks.get(sid.casefold(), 0.0)
                checks[key] = {"peak_lps": peak, "qmax_lps": item["qmax_lps"],
                               "series": read_series(out, nodes=[item["node"]], links=[sid])}
                if peak > item["qmax_lps"] * (1 + sv.ORIFICE_TOLERANCE):
                    warnings.append("Orifice {}: {:.1f} L/s above its limit {:g} L/s.".format(
                        sid, peak, item["qmax_lps"]))
            elif item["kind"] == "pump":
                ids = [p for p in self._pump_ids(chicago_doc, sid)]
                starts = stations.startups_per_hour(rpt, out, ids)
                wet_well = self.links[sid][0]
                # Every pump leaving the wet well (other stations sharing it
                # included): the filling of the well against all it pumps.
                well_ids = [t[0] for _i, t, _c in chicago_doc.rows("PUMPS") if len(t) >= 4 and t[1] == wet_well]
                units = {t[0].upper(): t[1].upper() for _i, t, _c in chicago_doc.rows("OPTIONS")
                         if len(t) >= 2}.get("FLOW_UNITS", "LPS")
                curve_max = {}
                for _i, t, _c in chicago_doc.rows("CURVES"):
                    value = _float(t[-1]) if len(t) >= 3 else None
                    if value is not None:
                        curve_max[t[0]] = max(curve_max.get(t[0], 0.0), value)
                well_capacity = sum(curve_max.get(t[3], 0.0) for _i, t, _c in chicago_doc.rows("PUMPS")
                                    if len(t) >= 4 and t[1] == wet_well) * stations.FLOW_TO_CMS.get(units, 0.001) * 1000
                well_area = stations.WetWell(chicago_doc, wet_well, units)
                checks[key] = {"starts_per_hour": max((starts.get(i, 0) for i in ids), default=0),
                               "pump_ids": ids, "wet_well": wet_well,
                               "wet_well_depth_m": self.nodes.get(wet_well, {}).get("depth"),
                               "well_pump_ids": well_ids, "well_capacity_lps": well_capacity,
                               "wet_well_area_m2": well_area.area(0.0) if well_area.storage_row is not None else None,
                               "series": read_series(out, nodes=[wet_well], links=sorted(set(ids) | set(well_ids)))}
                limit = self.settings.max_starts_per_hour
                if limit and checks[key]["starts_per_hour"] > limit:
                    warnings.append("Pump station {}: {} start-ups per hour (limit {:g}).".format(
                        sid, checks[key]["starts_per_hour"], limit))
        if any(item["kind"] in ("pump", "storage") for item in self.structures):
            warnings.extend(stations.dead_band_warnings(chicago_doc))
            if self.settings.max_starts_per_hour and getattr(self.settings, "optimize_levels", True):
                sized = set()
                for item in self.structures:
                    if item["kind"] == "pump":
                        sized.update(self._pump_ids(chicago_doc, item["id"]))
                warnings.extend(stations.level_band_warnings(
                    chicago_doc, getattr(self.settings, "min_level_differential_m", 0.0), sized))
        conduit_item = next((s for s in self.structures if s["kind"] == "conduits"), None)
        if conduit_item is not None:
            fills = parse_report(rpt)[0]
            circular = self.state["conduits"]
            largest = max(float(d) for d in self.settings.diameters_m) if self.settings.diameters_m else None
            checks[CONDUITS_KEY] = {
                "max_fill_pct": max(((fills.get(c) or {}).get("fill_ratio") or 0.0) * 100.0 for c in circular),
                "fill_limit_pct": self.settings.max_fill_pct, "critical_links": metrics["critical_links"],
                "flooded_nodes": metrics["flooded_nodes"], "flood_m3": metrics["flood_m3"],
                "feasible": metrics["feasible"], **conduit_values(self.input_diameters, circular),
                "fills": {c: round(((fills.get(c) or {}).get("fill_ratio") or 0.0) * 100.0, 2) for c in circular},
                "slow_links": metrics.get("slow_links") or [], "fast_links": metrics.get("fast_links") or []}
            if metrics["critical_links"]:
                warnings.append("Conduits above the {:g} % filling limit with the Chicago storm: {}.".format(
                    self.settings.max_fill_pct, ", ".join(metrics["critical_links"])))
            at_top = sorted(c for c in metrics["critical_links"]
                            if largest is not None and circular.get(c, 0.0) >= largest - 1e-9)
            if at_top:
                warnings.append("Conduits already at the largest diameter of the catalogue ({:.2f} m): {}.".format(
                    largest, ", ".join(at_top)))
            room = conduit_depth_limits(self.base)
            boxed = sorted(c for c in metrics["critical_links"] if c not in at_top and c in room and
                           _next_size(sorted(self.settings.diameters_m), circular.get(c, 0.0)) is not None and
                           _next_size(sorted(self.settings.diameters_m), circular.get(c, 0.0)) > room[c] + 1e-9)
            if boxed:
                warnings.append("Conduits that cannot be enlarged further because a larger pipe would not fit in the "
                                "depth of the manholes at their ends: {}. Deepen those manholes or lower the "
                                "pipes.".format(", ".join("{} (max {:.2f} m)".format(c, room[c]) for c in boxed)))
            if (self.details.get(CONDUITS_KEY) or {}).get("error"):
                warnings.append("Conduits not sized in the last pass: {}".format(self.details[CONDUITS_KEY]["error"]))
        unstable = {k: v for k, v in flow_instability(rpt, {t[0].casefold() for _i, t, _c in
                                                            self.base.rows("CONDUITS") if t}).items()
                    if v >= STABLE_INSTABILITY_INDEX}
        if unstable:
            warnings.append("Chicago storm: the flow still oscillates in {} (SWMM flow instability index {}) "
                            "after the automatic repetition with a 5 s step and full inertial damping: look for sewers backed up by a "
                            "storage or wet well and check the hydrographs before using the results.".format(
                                ", ".join(sorted(unstable)), ", ".join("{:g} %".format(v) for _k, v in
                                                                       sorted(unstable.items()))))
        if metrics["flooded_nodes"]:
            warnings.append("Chicago storm: flooding {:.1f} m³ at {}.".format(
                metrics["flood_m3"], ", ".join(metrics["flooded_nodes"])))
        # Conduit velocities with the Chicago storm (warnings only: they
        # depend on the slope, not on the sizes chosen here).
        velocity = metrics.get("velocity")
        warnings.extend(velocity_warnings(velocity, "the Chicago storm"))
        files = {"chicago": {"inp": inp, "rpt": rpt, "out": out}, "rectangular": []}
        rect_runs = []
        if storages:
            for storm, (r_inp, r_rpt, r_out) in zip(rectangular, paths[1:]):
                maxima = sv.storage_maxima(r_inp, r_out)
                rect_peaks = peak_forward_flows(r_out)
                rect_runs.append({"duration_min": storm.duration_min, "depth_mm": storm.depth_mm,
                                  "storages": maxima, "peaks": {k: v for k, v in rect_peaks.items()}})
                files["rectangular"].append({"duration_min": storm.duration_min, "inp": r_inp,
                                             "rpt": r_rpt, "out": r_out})
        for item in storages:
            sid, key = item["id"], item["key"]
            series = [{"duration_min": r["duration_min"], **(r["storages"].get(sid) or {})} for r in rect_runs]
            critical = max(series, key=lambda v: v.get("max_volume_m3", 0.0)) if series else {}
            detail = self.details.get(key) or {}
            invert = self.nodes[sid]["invert"]
            level = invert + max((v.get("max_depth_m", 0.0) for v in series), default=0.0)
            checks[key] = {"durations": series, "critical_duration_min": critical.get("duration_min"),
                           "max_volume_m3": critical.get("max_volume_m3"),
                           "max_level": level, "flooding_m3": max((v.get("flooding_m3", 0.0) for v in series),
                                                                  default=0.0),
                           "orifices": {o: max(r["peaks"].get(o.casefold(), 0.0) for r in rect_runs)
                                        for o in item["outlets"]}}
            # Stored volume in time with every duration: which one fills the
            # storage most, and when.
            volumes = []
            for f in files["rectangular"]:
                ts = read_series(f["out"], nodes=[sid], max_points=300)
                node_ts = ((ts or {}).get("nodes") or {}).get(sid) or {}
                if node_ts.get("volume_m3"):
                    volumes.append({"duration_min": f["duration_min"], "t_h": ts["t_h"],
                                    "volume_m3": node_ts["volume_m3"]})
            if volumes:
                checks[key]["volume_series"] = volumes
            # Level and outflow in time with the critical duration.
            run = next((f for f in files["rectangular"] if f["duration_min"] == critical.get("duration_min")), None)
            if run is not None:
                leaving = sorted(set(item["outlets"]) | {link for link, (a, _b, _s) in self.links.items() if a == sid})
                checks[key]["series"] = read_series(run["out"], nodes=[sid], links=leaving)
                if checks[key]["series"] is not None:
                    checks[key]["series"]["duration_min"] = run["duration_min"]
            for o, peak in checks[key]["orifices"].items():
                if peak > item["limits"][o] * (1 + sv.ORIFICE_TOLERANCE):
                    warnings.append("Orifice {} at storage {}: {:.1f} L/s above its limit {:g} L/s.".format(
                        o, sid, peak, item["limits"][o]))
            if item.get("pumps"):
                checks[key]["pumps"] = self.verify_pumps(item, files["rectangular"], warnings)
            slowest, slowest_duration = sv.slowest_emptying(rect_runs, sid)
            if slowest is not None:
                checks[key]["emptying"] = {"duration_min": slowest_duration, "limit_h": emptying_limit,
                                           **{k: slowest.get(k) for k in ("emptying_h", "emptied", "residual_m3",
                                                                          "after_rain_h")}}
                warnings.extend(sv.emptying_warnings(sid, slowest, slowest_duration, emptying_limit))
            if checks[key]["flooding_m3"] > 0.01:
                warnings.append("Storage {} floods {:.1f} m³.".format(sid, checks[key]["flooding_m3"]))
            # Consistency with the weirs upstream: the storage level must stay
            # below their crest, or it pushes water back and spills it.
            for weir_id, w in self.state["weirs"].items():
                start, end, _s = self.links[weir_id]
                if start in upstream_nodes(self.links, sid) and end not in upstream_nodes(self.links, sid) \
                        and end != sid:
                    crest = self.nodes[start]["invert"] + w["offset"]
                    checks[key].setdefault("weirs_upstream", {})[weir_id] = crest
                    if level > crest + 0.02:
                        warnings.append(
                            "Storage {} reaches {:.2f} m, above the crest of weir {} ({:.2f} m): the storage "
                            "pushes water back to the weir.".format(sid, level, weir_id, crest))
            if detail and detail.get("not_needed"):
                warnings.append(sv.not_needed_warning(sid, detail.get("required_m3")))
            if detail and not detail.get("converged", True):
                warnings.append("Storage {}: volume not converged.".format(sid))
            durations = [r["duration_min"] for r in rect_runs]
            if len(durations) > 1 and checks[key]["critical_duration_min"] in (durations[0], durations[-1]):
                warnings.append("Storage {}: the critical duration is the {} one tested ({}): add {} durations "
                                "to be sure it is the real maximum.".format(
                                    sid, "longest" if checks[key]["critical_duration_min"] == durations[-1]
                                    else "shortest", sv.hours_label(checks[key]["critical_duration_min"]),
                                    "longer" if checks[key]["critical_duration_min"] == durations[-1]
                                    else "shorter"))
        for item in self.structures:
            detail = self.details.get(item["key"]) or {}
            if item["kind"] == "weir" and detail and not detail.get("converged", True):
                warnings.append("Weir {}: crest and length not converged.".format(item["id"]))
            regime = (detail.get("design") or {}).get("regime") if item["kind"] == "weir" else None
            if regime and regime != "subcritical":
                # The approach regime of a lateral weir (supercritical inflow).
                warnings.extend("Weir {}: {}".format(item["id"], text) for text in detail["design"]["warnings"]
                                if "supercritical" in text)
        if not self.converged:
            warnings.append("The sizes still changed in the last pass ({}): run again or allow more passes."
                            .format(", ".join(self.passes[-1]["changed"]) if self.passes else ""))
        return {
            "pump_stations": self.pump_stations(),
            "structures": [{k: v for k, v in s.items()} for s in self.structures],
            "state": _jsonable(self.state), "passes": _jsonable(self.passes),
            "details": _jsonable(self.details), "checks": _jsonable(checks),
            "metrics": {k: metrics[k] for k in ("flood_m3", "flooded_nodes", "critical_links", "feasible",
                                                "continuity_error_pct")},
            "warnings": warnings, "converged": self.converged, "simulations": self.simulations,
            "files": files, "chicago": {"duration_min": self.chicago.duration_min},
            "durations": [s.duration_min for s in self.rectangular],
            "conduits": self.conduit_table(velocity) if conduit_item is not None else [],
            "velocity": _jsonable(velocity),
        }

    def verify_pumps(self, item, runs, warnings):
        """Pumps of a storage emptied by pumps with the final sizes and every
        rectangular storm: largest total pumped flow against Qlim, start-ups
        per hour, and Qlim against the flow passed on by the weirs upstream."""
        sid, pumps = item["id"], item["pumps"]
        qlim = float(item.get("pump_qlim_lps") or 0.0)
        per_run, idle = [], set(pumps)
        for run in runs:
            starts = stations.startups_per_hour(run["rpt"], run["out"], pumps)
            total, each = pumped_peak(run["out"], pumps, each=True)
            idle -= {p for p, q in each.items() if q > 1e-3}
            per_run.append({"duration_min": run["duration_min"], "peak_lps": total,
                            "starts_per_hour": max((starts.get(p, 0) for p in pumps), default=0)})
        peak = max((r["peak_lps"] for r in per_run), default=0.0)
        busiest = max(per_run, key=lambda r: r["starts_per_hour"], default={})
        factor = self.pump_factor(pumps)
        check = {"ids": list(pumps), "qlim_lps": qlim or None, "peak_lps": peak, "factor": factor,
                 "flow_lps": {p: self.pump_capacity.get(p, 0.0) * factor for p in pumps},
                 "starts_per_hour": busiest.get("starts_per_hour", 0),
                 "starts_duration_min": busiest.get("duration_min"), "durations": per_run}
        if qlim and peak > qlim * (1 + sv.ORIFICE_TOLERANCE):
            warnings.append("Pumps {} of storage {}: {:.1f} L/s above the limit {:g} L/s.".format(
                ", ".join(pumps), sid, peak, qlim))
        if idle and runs:
            check["idle"] = sorted(idle)
            warnings.append("Storage {}: pump(s) {} never start with the rectangular storms (start level above the "
                            "highest water level): the storage is emptied by fewer pumps than Qlim assumes.".format(
                                sid, ", ".join(sorted(idle))))
        limit = self.settings.max_starts_per_hour
        if limit and check["starts_per_hour"] > limit:
            warnings.append("Pumps of storage {}: {} start-ups per hour (limit {:g}) with the {} rectangular "
                            "storm.".format(sid, check["starts_per_hour"], limit,
                                            sv.hours_label(busiest["duration_min"])))
        minimum, weirs = self.passed_on_flow(item)
        if qlim and minimum > 0 and qlim < minimum * (1 - sv.ORIFICE_TOLERANCE):
            check["weir_flow_lps"] = minimum
            warnings.append("Storage {}: the pumps' Qlim {:g} L/s is below the {:.1f} L/s passed on by weir(s) {}: "
                            "the storage backs water up to the weir.".format(sid, qlim, minimum, ", ".join(weirs)))
        return check

    def pump_stations(self):
        """{pump: how the station is built}: duty pumps and their ids, the
        factor applied to the flows of each pump's curve, start/stop levels
        and the wet-well area factor, to write the station back to the plugin."""
        stations_out = {}
        plain = set(self.state.get("plain_pumps") or ())
        for pump, design in self.state["pumps"].items():
            doc = compose(self.base, self.state, None, self.settings, skip_pump=pump)
            network = _Network(doc, with_pumps=True, settings=_pump_settings(self.settings, pump, pump in plain))
            if pump not in network.pumps:
                continue
            station = network.station(design, pump)
            info = network.pumps[pump]
            if station is None:
                stations_out[pump] = {"changed": False, "ids": [pump], "scale": 1.0,
                                      "levels": [[info["startup"], info["shutoff"]]], "area_factor": 1.0,
                                      "flow_per_pump": info["max_flow"], "wet_well": info["from"]}
                continue
            stations_out[pump] = {
                # plain: a pump of a storage emptied by pumps, only its curve
                # is scaled (the other pumps of the storage are kept).
                "changed": True, "plain": pump in plain,
                "ids": network.station_pumps(design, pump), "scale": station["scale"],
                "levels": [list(pair) for pair in station["levels"]] if station["levels"]
                else [[info["startup"], info["shutoff"]]],
                "area_factor": station["a"], "flow_per_pump": station["q_pump"], "wet_well": info["from"],
                "total_flow": station["q_pump"] * station["n"]}
        return stations_out

    @staticmethod
    def _pump_ids(doc, pump):
        return [t[0] for _i, t, _c in doc.rows("PUMPS")
                if t and (t[0] == pump or re.fullmatch(re.escape(pump) + r"_\d+", t[0]))]


def _trial_history(trials, pass_no):
    """[[pass, run, flooding m³, excess filling %, accepted, change]] of an
    optimizer search; the change is kept for the accepted runs only."""
    return [[pass_no, t.run, round(t.flood_m3, 3), round(t.overload_pct, 3), bool(t.accepted),
             t.action if t.accepted else ""] for t in trials]


def next_volume(history):
    """Next storage volume from [(volume, required), ...].

    Like ``storage_verification.next_storage_volume`` (secant towards the
    fixed point V = required(V)), but safe when the required volume grows
    almost as fast as the storage: that happens when a storage that is too
    small overflows towards a weir upstream, so its own required volume
    underestimates the need.  The volume then grows by at least half each
    round until one round is too large, and from there the fixed point is
    bracketed (regula falsi between the last too-small and too-large volumes).
    """
    volume, required = history[-1]
    small = [(v, r - v) for v, r in history if r > v]
    large = [(v, r - v) for v, r in history if r <= v]
    if small and large:
        lo, f_lo = max(small)
        hi, f_hi = min(large)
        if lo < hi and f_lo != f_hi:
            target = lo - f_lo * (hi - lo) / (f_hi - f_lo)
            margin = 0.05 * (hi - lo)
            return min(max(target, lo + margin), hi - margin)
    target = sv.next_storage_volume(history)
    if required > volume and len(history) >= 2 and history[-2][1] > history[-2][0]:
        target = max(target, 1.5 * volume)
    return target


def _next_diameter(diameter, qlim, peak):
    calculated = diameter * (qlim / max(peak, 1e-6)) ** 0.5
    return max(0.001, min(5.0, max(diameter * 0.5, min(diameter * 2.0, calculated))))


def conduit_values(inputs, diameters):
    """Short values of the conduit diameters: how many were enlarged, the
    largest one and every diameter."""
    enlarged = [c for c, d in diameters.items() if d > inputs.get(c, d) + 1e-9]
    return {"count": len(diameters), "enlarged": len(enlarged),
            "max_diameter_m": max(diameters.values(), default=None),
            "diameters": dict(diameters)}


def _pump_design(design, pump):
    """Pump design without the entries that leave the station as entered."""
    design = dict(design or {})
    if abs(design.get(pump, 1.0) - 1.0) <= 1e-9:
        design.pop(pump, None)
    return {k: round(v, 6) for k, v in design.items()}


def _relative(old, new):
    return abs(new - old) / max(abs(old), 1e-9)


def ws_defaults():
    return {"kind": "frontal", "max_head_m": 0.30, "cd": None, "q_design_lps": 0.0,
            "q_down_max_lps": 0.0, "width_m": 0.0}


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


# ----------------------------------------------------------------- summary --

def _structure_values(kind, values):
    if not values:
        return ""
    if kind == "weir":
        return "crest {:.3f} m (el. {:.2f}), L {:.2f} m".format(
            values["crest_m"], values["crest_elevation"], values["length_m"])
    if kind == "orifice":
        return "Ø {:.3f} m".format(values["diameter_m"])
    if kind == "storage":
        if values.get("useful_volume_m3") is not None:
            text = "{:.0f} m³ useful to {:.2f} m (whole depth {:.0f} m³)".format(
                values["useful_volume_m3"], values["useful_depth_m"], values["volume_m3"])
        else:
            text = "{:.0f} m³".format(values["volume_m3"])
        for orifice, diameter in (values.get("orifices") or {}).items():
            text += ", {} Ø {:.3f} m".format(orifice, diameter)
        if values.get("pumps"):
            text += ", pumps {:.1f} L/s (x{:.2f})".format(values["pumps"]["flow_lps"], values["pumps"]["factor"])
        return text
    if kind == "pump":
        return "{} x {:.1f} L/s, {} start-ups/h".format(
            values.get("duty_pumps", 1), values.get("flow_per_pump") or 0.0, values.get("starts_per_hour"))
    if kind == "conduits":
        return "{} of {} enlarged, largest Ø {:.2f} m".format(
            values.get("enlarged", 0), values.get("count", 0), values.get("max_diameter_m") or 0.0)
    return ""


def _check_text(kind, check):
    if not check:
        return ""
    if kind == "weir":
        activation = check.get("activation_lps")
        return "activation {} (Qatt {:.1f}), head {:.3f} m, spilled {:.0f} m³".format(
            "never" if activation is None else "{:.1f} L/s".format(activation), check.get("q_att_lps") or 0.0,
            check.get("max_head_m") or 0.0, check.get("spilled_m3") or 0.0)
    if kind == "orifice":
        return "peak {:.1f} L/s (Qlim {:g})".format(check["peak_lps"], check["qmax_lps"])
    if kind == "storage":
        text = "max {:.0f} m³ at D {}, level {:.2f} m".format(
            check.get("max_volume_m3") or 0.0,
            sv.hours_label(check["critical_duration_min"]) if check.get("critical_duration_min") else "-",
            check.get("max_level") or 0.0)
        for orifice, peak in (check.get("orifices") or {}).items():
            text += ", {} {:.1f} L/s".format(orifice, peak)
        pumps = check.get("pumps")
        if pumps:
            text += ", pumped {:.1f} L/s{}, {} start-ups/h".format(
                pumps.get("peak_lps") or 0.0,
                " (Qlim {:g})".format(pumps["qlim_lps"]) if pumps.get("qlim_lps") else "",
                pumps.get("starts_per_hour"))
        return text
    if kind == "pump":
        return "{} start-ups/h".format(check.get("starts_per_hour"))
    if kind == "conduits":
        text = "max filling {:.0f} % (limit {:g} %), {} above the limit, flooding {:.1f} m³".format(
            check.get("max_fill_pct") or 0.0, check.get("fill_limit_pct") or 0.0,
            len(check.get("critical_links") or []), check.get("flood_m3") or 0.0)
        if check.get("slow_links") or check.get("fast_links"):
            text += ", velocity: {} too slow, {} too fast".format(
                len(check.get("slow_links") or []), len(check.get("fast_links") or []))
        return text
    return ""


def summary_rows(record):
    """(headers, rows) of the summary table: one row per structure with its
    size after every pass and the final check."""
    passes = record.get("passes") or []
    headers = ["Structure", "Storms", "Final check"] + ["Pass {}".format(p["pass"]) for p in passes]
    rows = []
    for item in record.get("structures") or []:
        key = item["key"]
        label = "conduits (network)" if item["kind"] == "conduits" else key.replace(":", " ")
        row = [label, "Chicago" if item["rain"] == CHICAGO else "rectangular",
               _check_text(item["kind"], (record.get("checks") or {}).get(key))]
        for p in passes:
            text = _structure_values(item["kind"], (p.get("values") or {}).get(key))
            row.append(text + (" *" if key in (p.get("changed") or []) else ""))
        rows.append(row)
    return headers, rows


def write_csv(path, record):
    import csv

    headers, rows = summary_rows(record)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(headers)
        writer.writerows(rows)
        writer.writerow([])
        writer.writerow(["* = changed in that pass"])
        for warning in record.get("warnings") or []:
            writer.writerow(["Warning", warning])
    return path


def write_conduits_csv(path, record):
    """Diameters of the conduits before and after the sizing (also the
    record of what was written into the conduit layer)."""
    import csv

    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, delimiter=";")
        velocity = record.get("velocity") or {}
        writer.writerow(["conduit", "length_m", "input_diameter_m", "sized_diameter_m", "changed",
                         "v_max_m_s", "velocity_check"])
        for row in record.get("conduits") or []:
            speed = row.get("v_max_ms")
            writer.writerow([row["id"], "{:.2f}".format(row.get("length_m") or 0.0), "{:.3f}".format(row["input_m"]),
                             "{:.3f}".format(row["final_m"]), "YES" if row["changed"] else "NO",
                             "" if speed is None else "{:.2f}".format(speed),
                             velocity_status(speed, velocity.get("min_ms"), velocity.get("max_ms")) or ""])
    return path
