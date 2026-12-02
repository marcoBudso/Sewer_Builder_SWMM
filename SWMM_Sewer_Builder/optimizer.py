"""SWMM network optimisation: the single optimiser used by the plugin.

The design variables are the diameters of circular conduits, chosen from the
user's catalogue, and the capacity of pumps that have a curve, as a factor of
the flows of the user's curve (from a catalogue of factors, never below 1).
Every alternative is a complete SWMM run of the whole network.

The search has two phases:

1. Grow. All critical conduits (filling above the limit, or leaving a flooded
   node) are moved up one catalogue size together, and so are the pumps with
   a flooded node at or upstream of their wet well, and the network is
   simulated again, until the thresholds are met. Moving whole groups at once
   reaches a solution in few runs even when many conduits are far too small.
   While such a pump can still grow, the conduits upstream of it wait, so
   the shortfall of a pump is cured by pumping, not by oversized pipes used
   as storage. A pump is only strengthened while the network below it meets the limits.
   If more pumped flow floods or overloads that network, or breaks a
   QMAX_LPS outlet limit, the pump is capped at its previous capacity and
   the step is repeated without it.
2. Trim. Starting from the best configuration found, every enlarged conduit
   and then every strengthened pump is moved back down one step at a time
   (largest saving first). A reduction is kept only if the network still
   meets the thresholds (or, when they cannot be met, if the hydraulic score
   does not get worse). This removes the oversizing that phase 1 introduces.

A trial is only marked accepted when it improves on (or, in phase 2, does not
worsen) the configuration it was compared with, and the configuration handed
back is never worse than one already simulated. Runs whose flow-routing
continuity error exceeds the limit, or that exceed an orifice QMAX_LPS tag,
are never accepted.

The module contains no QGIS imports, so it can be tested with plain Python.
"""

from __future__ import annotations

import csv
import math
import os
import re
import shutil
from dataclasses import dataclass, field


_NUMBER = re.compile(r"^[+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?$")


@dataclass
class OptimizerSettings:
    max_fill_pct: float = 80.0
    max_flood_m3: float = 0.0
    diameters_m: tuple = (0.2, 0.25, 0.3, 0.4, 0.5, 0.6, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5)
    max_continuity_error_pct: float = 5.0
    max_simulations: int = 150
    # Phase 1 stops after this many consecutive steps without improvement.
    max_grow_stall: int = 3
    # Pumps with a curve: capacity as a factor of the user's curve flows.
    optimize_pumps: bool = True
    pump_factors: tuple = (1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0)


@dataclass
class Trial:
    run: int
    action: str
    score: float
    flood_m3: float
    overload_pct: float
    accepted: bool
    inp_path: str
    rpt_path: str
    out_path: str
    reason: str = ""


@dataclass
class OptimizerResult:
    best_inp: str
    best_rpt: str
    best_out: str
    feasible: bool
    simulations: int
    trials: list[Trial] = field(default_factory=list)
    # Pump ID -> {"factor", "max_flow", "new_max_flow"} (flows in the INP units).
    pumps: dict = field(default_factory=dict)
    # Pumps left unchanged: ideal pumps ("*") or curves that could not be read.
    skipped_pumps: list = field(default_factory=list)


class InpDocument:
    """Small lossless-enough editor for the tabular SWMM sections we tune."""

    def __init__(self, text):
        self.preamble = []
        self.sections = []
        current = None
        for raw in text.splitlines():
            match = re.match(r"^\s*\[([^]]+)\]\s*$", raw)
            if match:
                current = [match.group(1).upper(), []]
                self.sections.append(current)
            elif current is None:
                self.preamble.append(raw)
            else:
                current[1].append(raw)

    @classmethod
    def read(cls, path):
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            return cls(handle.read())

    def clone(self):
        return InpDocument(self.to_text())

    def body(self, name):
        target = name.upper()
        for section_name, lines in self.sections:
            if section_name == target:
                return lines
        return None

    def rows(self, name):
        body = self.body(name) or []
        for index, line in enumerate(body):
            stripped = line.strip()
            if not stripped or stripped.startswith(";"):
                continue
            data, separator, comment = line.partition(";")
            tokens = data.split()
            if tokens:
                yield index, tokens, (separator + comment if separator else "")

    def set_tokens(self, name, index, tokens, comment=""):
        body = self.body(name)
        if body is None:
            return
        line = "  ".join(str(value) for value in tokens)
        if comment:
            line += "  " + comment
        body[index] = line

    def set_option(self, key, value):
        for index, tokens, comment in self.rows("OPTIONS"):
            if tokens[0].upper() == key.upper():
                tokens[1:] = [str(value)]
                self.set_tokens("OPTIONS", index, tokens, comment)
                return

    def to_text(self):
        result = list(self.preamble)
        for name, lines in self.sections:
            result.append("[{}]".format(name))
            result.extend(lines)
        return "\n".join(result) + "\n"

    def write(self, path):
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(self.to_text())


def read_circular_diameters(inp_path):
    """Return final circular XSECTION diameters keyed by SWMM link ID."""
    document = InpDocument.read(inp_path)
    diameters = {}
    for _index, tokens, _comment in document.rows("XSECTIONS"):
        if len(tokens) >= 3 and tokens[1].upper() == "CIRCULAR":
            try:
                diameters[tokens[0]] = float(tokens[2])
            except ValueError:
                pass
    return diameters


def _numeric_tokens(tokens):
    return [float(value) for value in tokens if _NUMBER.match(value)]


def _section_end(lines, start):
    """Index of the first line after the report section starting at ``start``.

    SWMM frames every section title with a row of asterisks above and below.
    The section ends at the next row of asterisks after the title's own
    underline, i.e. at the overline of the following section.
    """
    for index in range(start + 2, len(lines)):
        stripped = lines[index].strip()
        if stripped and set(stripped) == {"*"}:
            return index
    return len(lines)


def _section_data(lines, title):
    start = next((i for i, line in enumerate(lines) if title.lower() in line.lower()), None)
    if start is None:
        return []
    end = _section_end(lines, start)
    body = "".join(lines[start + 1:end]).lower()
    if "no nodes were" in body or "no conduits were" in body:
        # e.g. "No nodes were flooded.": the table is empty. Without this
        # check the separators of the *next* section (Outfall Loading
        # Summary) were taken as this table, so outfall volumes were read
        # as flooding.
        return []
    separators = 0
    data_start = start + 1
    for index in range(start + 1, end):
        stripped = lines[index].strip()
        if stripped and set(stripped) <= set("- ") and "-" in stripped:
            separators += 1
            data_start = index + 1
            if separators >= 2:
                break
    if separators < 2:
        return []
    output = []
    for line in lines[data_start:end]:
        stripped = line.strip()
        if not stripped:
            if output:
                break
            continue
        if ("summary" in stripped.lower() and output) or stripped.startswith(("*", "[")):
            if output:
                break
            continue
        if set(stripped) <= set("- ") or stripped.startswith(";"):
            continue
        output.append(stripped)
    return output


def parse_report(path):
    """Return overload ratios and flooding volumes from a SWMM report."""
    with open(path, "r", encoding="utf-8", errors="ignore") as handle:
        lines = handle.readlines()
    links = {}
    nodes = {}
    for line in _section_data(lines, "Link Flow Summary"):
        parts = line.split()
        values = _numeric_tokens(parts[1:])
        if len(parts) >= 2 and values:
            # The last numeric field in the standard table is Max/Full Depth.
            links[parts[0]] = {"qmax": values[0], "fill_ratio": values[-1] if len(values) >= 4 else None}
    for line in _section_data(lines, "Node Flooding Summary"):
        parts = line.split()
        values = _numeric_tokens(parts[1:])
        if len(parts) >= 2 and len(values) >= 4:
            # Numeric columns: Hours Flooded, Maximum Rate, days (hr:min is
            # not numeric), Total Flood Volume [10^6 ltr], Maximum Ponded
            # Depth. The last value is the ponded depth (0 without ponding),
            # not the volume.
            raw_volume = values[3]
            nodes[parts[0]] = {"flood_m3": max(0.0, raw_volume * 1000.0)}
    return links, nodes


def routing_continuity_error(path):
    """Read the flow-routing mass balance, not the runoff balance."""
    with open(path, "r", encoding="utf-8", errors="ignore") as handle:
        text = handle.read()
    section = re.search(r"Flow Routing Continuity\b", text, re.IGNORECASE)
    if not section:
        return None
    match = re.search(r"Continuity Error\s*\(%\)\s*\.{0,}\s*([+-]?\d+(?:\.\d+)?)",
                      text[section.end():section.end() + 2500], re.IGNORECASE)
    return float(match.group(1)) if match else None


def apply_orifice_flow_limits(document, report_path, relative_tolerance=0.01):
    """Resize flow-limited circular orifices from their simulated peak flow.

    QMAX_LPS metadata is stored in the [ORIFICES] row comment. Because the
    simulated upstream head changes when the outlet changes, callers rerun SWMM
    and invoke this function until it returns no changes.
    """
    links, _nodes = parse_report(report_path)
    targets = {}
    for _index, tokens, comment in document.rows("ORIFICES"):
        match = re.search(r"QMAX_LPS\s*=\s*([0-9.eE+-]+)", comment, re.IGNORECASE)
        if tokens and match:
            target = float(match.group(1))
            if target > 0:
                targets[tokens[0]] = target

    changes = []
    for index, tokens, comment in document.rows("XSECTIONS"):
        if len(tokens) < 3 or tokens[0] not in targets or tokens[1].upper() != "CIRCULAR":
            continue
        simulated = (links.get(tokens[0]) or {}).get("qmax")
        if simulated is None or simulated <= 0:
            continue
        target = targets[tokens[0]]
        error = abs(simulated - target) / target
        if error <= float(relative_tolerance):
            continue
        old_diameter = float(tokens[2])
        calculated = old_diameter * (target / simulated) ** 0.5
        # Limit each correction to keep the coupled storage/outlet iteration
        # stable when the first trial is far from the requested flow.
        new_diameter = max(0.001, min(5.0, max(old_diameter * 0.5, min(old_diameter * 2.0, calculated))))
        new_tokens = list(tokens)
        new_tokens[2] = "{:.6f}".format(new_diameter)
        document.set_tokens("XSECTIONS", index, new_tokens, comment)
        changes.append({
            "link_id": tokens[0], "target_lps": target,
            "simulated_lps": simulated, "old_diameter_m": old_diameter,
            "new_diameter_m": new_diameter, "relative_error": error,
        })
    return changes


def hydraulic_metrics(report_path, settings, conduit_ids=None):
    """Score a SWMM report against the thresholds.

    ``score`` = flooding [m3] x 1e6 + summed excess filling x 1e4, so any
    flooding outweighs any surcharge. Only conduits count for the filling
    (pass ``conduit_ids`` to exclude pumps, orifices and weirs). An unstable
    run (routing continuity error above the limit) scores infinity.
    """
    links, nodes = parse_report(report_path)
    max_ratio = settings.max_fill_pct / 100.0
    overload = {
        link_id: max(0.0, (data.get("fill_ratio") or 0.0) - max_ratio)
        for link_id, data in links.items()
        if conduit_ids is None or link_id in conduit_ids
    }
    flooding = {
        node_id: max(0.0, data.get("flood_m3", 0.0) - settings.max_flood_m3)
        for node_id, data in nodes.items()
    }
    overload_sum = sum(overload.values())
    flood_sum = sum(flooding.values())
    score = flood_sum * 1_000_000.0 + overload_sum * 10_000.0
    continuity_error = routing_continuity_error(report_path)
    reliable = (continuity_error is None or
                abs(continuity_error) <= settings.max_continuity_error_pct)
    return {
        "score": score if reliable else float("inf"),
        "continuity_error_pct": continuity_error,
        "reliable": reliable,
        "flood_m3": flood_sum,
        "overload_pct": overload_sum * 100.0,
        "critical_links": sorted(key for key, value in overload.items() if value > 1e-9),
        "overload_by_link": overload,
        "flooded_nodes": sorted(key for key, value in flooding.items() if value > 1e-9),
        "flood_by_node": flooding,
        "feasible": reliable and flood_sum <= 1e-9 and overload_sum <= 1e-9,
    }


def _flow_limited_outlets_ok(document, rpt_path):
    """Do not claim feasibility when an outlet exceeds its INP QMAX_LPS tag."""
    links, _nodes = parse_report(rpt_path)
    for _i, tokens, comment in document.rows("ORIFICES"):
        match = re.search(r"QMAX_LPS\s*=\s*([0-9.eE+-]+)", comment, re.IGNORECASE)
        if not tokens or not match:
            continue
        peak = (links.get(tokens[0]) or {}).get("qmax")
        if peak is None or peak > float(match.group(1)) * 1.01 + 1e-9:
            return False
    return True



_LINK_SECTIONS = ("CONDUITS", "PUMPS", "ORIFICES", "WEIRS", "OUTLETS")


class _Network:
    """Design variables of the base model and how to rebuild an INP.

    The variables are the diameters of circular conduits and, when enabled,
    the capacity of pumps with a curve, as a factor of the flows of their
    original curve (1.0 = as entered by the user).
    """

    def __init__(self, base, with_pumps=True):
        self.base = base
        self.ends = {}
        self.length = {}
        for _i, tokens, _c in base.rows("CONDUITS"):
            if len(tokens) >= 4:
                self.ends[tokens[0]] = (tokens[1], tokens[2])
                try:
                    self.length[tokens[0]] = float(tokens[3])
                except ValueError:
                    self.length[tokens[0]] = 0.0
        self.original = {}
        for _i, tokens, _c in base.rows("XSECTIONS"):
            if len(tokens) >= 3 and tokens[0] in self.ends and tokens[1].upper() == "CIRCULAR":
                try:
                    self.original[tokens[0]] = float(tokens[2])
                except ValueError:
                    pass
        # Every link, to know what lies upstream and downstream of a pump.
        self.link_ends = {}
        for section in _LINK_SECTIONS:
            for _i, tokens, _c in base.rows(section):
                if len(tokens) >= 3:
                    self.link_ends[tokens[0]] = (tokens[1], tokens[2], section)
        self.pumps = {}
        self.skipped_pumps = []
        if with_pumps:
            self._read_pumps()

    def _read_pumps(self):
        curves = {}
        for index, tokens, comment in self.base.rows("CURVES"):
            if len(tokens) >= 3:
                curves.setdefault(tokens[0], []).append((index, tokens, comment))
        users = {}
        for _i, tokens, _c in self.base.rows("PUMPS"):
            if len(tokens) >= 4:
                users[tokens[3]] = users.get(tokens[3], 0) + 1
        for index, tokens, comment in self.base.rows("PUMPS"):
            if len(tokens) < 4:
                continue
            pump_id, curve = tokens[0], tokens[3]
            rows = curves.get(curve)
            flows = []
            for _row, row_tokens, _comment in rows or []:
                try:
                    flows.append(float(row_tokens[-1]))
                except ValueError:
                    flows = []
                    break
            if curve == "*" or not flows or max(flows) <= 0:
                self.skipped_pumps.append(pump_id)
                continue
            self.pumps[pump_id] = {
                "row": index, "tokens": tokens, "comment": comment, "curve": curve,
                "curve_rows": rows, "shared": users.get(curve, 0) > 1,
                "max_flow": max(flows), "from": tokens[1], "to": tokens[2],
            }
        self.upstream_nodes = {p: self._walk(info["from"], upstream=True) | {info["from"]}
                               for p, info in self.pumps.items()}
        self.downstream = {}
        for p, info in self.pumps.items():
            nodes = self._walk(info["to"], upstream=False) | {info["to"]}
            links = {link for link, (a, b, _s) in self.link_ends.items() if a in nodes and b in nodes}
            links |= {link for link, (a, _b, _s) in self.link_ends.items() if a == info["to"]}
            self.downstream[p] = (nodes, links)

    def _walk(self, node, upstream):
        """Nodes reached from ``node`` following the links (or against them
        when ``upstream``). Going upstream stops at pumps: a pump separates
        the network above it from the one below."""
        found, todo = set(), [node]
        while todo:
            current = todo.pop()
            for _link, (a, b, section) in self.link_ends.items():
                if upstream and b == current and section != "PUMPS" and a not in found:
                    found.add(a)
                    todo.append(a)
                elif not upstream and a == current and b not in found:
                    found.add(b)
                    todo.append(b)
        found.discard(node)
        return found

    def initial_design(self):
        design = dict(self.original)
        design.update({pump: 1.0 for pump in self.pumps})
        return design

    def floor(self, link):
        return 1.0 if link in self.pumps else self.original[link]

    def document(self, design):
        doc = self.base.clone()
        for index, tokens, comment in self.base.rows("XSECTIONS"):
            link = tokens[0] if tokens else None
            if link in self.original and link in design and abs(design[link] - self.original[link]) > 1e-9:
                new_tokens = list(tokens)
                new_tokens[2] = "{:.3f}".format(design[link])
                doc.set_tokens("XSECTIONS", index, new_tokens, comment)
        new_curves = []
        for pump, info in self.pumps.items():
            factor = design.get(pump, 1.0)
            if abs(factor - 1.0) <= 1e-9:
                continue
            curve = info["curve"]
            if info["shared"]:
                # The curve is used by other pumps too: give this pump its own copy.
                curve = "{}_{}".format(info["curve"], pump)
                pump_tokens = list(info["tokens"])
                pump_tokens[3] = curve
                doc.set_tokens("PUMPS", info["row"], pump_tokens, info["comment"])
            for row, tokens, comment in info["curve_rows"]:
                scaled = list(tokens)
                scaled[0] = curve
                scaled[-1] = "{:.4f}".format(float(tokens[-1]) * factor)
                if info["shared"]:
                    new_curves.append("  ".join(scaled))
                else:
                    doc.set_tokens("CURVES", row, scaled, comment)
        if new_curves:
            doc.body("CURVES").extend(new_curves)
        return doc

    def added_volume(self, design):
        """Extra pipe volume [m3] compared with the base model."""
        return sum(
            self.length.get(link, 0.0) * math.pi / 4.0 * max(0.0, d ** 2 - self.original[link] ** 2)
            for link, d in design.items() if link in self.original)

    def added_pump_flow(self, design):
        """Extra pump capacity [flow units] compared with the base model."""
        return sum(info["max_flow"] * max(0.0, design.get(pump, 1.0) - 1.0) for pump, info in self.pumps.items())

    def downstream_ok(self, metrics, pump):
        """No flooding and no conduit above the filling limit below the pump."""
        nodes, links = self.downstream[pump]
        return (not set(metrics["flooded_nodes"]) & nodes and
                not set(metrics["critical_links"]) & links)

    def describe(self, link, old, new):
        if link in self.pumps:
            q = self.pumps[link]["max_flow"]
            return "pump {} x{:.2f}->x{:.2f} (max {:.1f}->{:.1f})".format(link, old, new, q * old, q * new)
        return "{} {:.3f}->{:.3f} m".format(link, old, new)


def _next_size(sizes, diameter):
    return next((d for d in sizes if d > diameter + 1e-9), None)


def _previous_size(sizes, diameter, floor):
    """Next smaller catalogue size, never below the original diameter."""
    smaller = [d for d in sizes if d < diameter - 1e-9 and d >= floor - 1e-9]
    if smaller:
        return smaller[-1]
    return floor if floor < diameter - 1e-9 else None


def critical_conduits(network, metrics):
    """Conduits to enlarge: filling above the limit, or leaving a flooded node."""
    flooded = set(metrics["flooded_nodes"])
    links = set(metrics["critical_links"])
    links |= {link for link, (upstream, _down) in network.ends.items() if upstream in flooded}
    return sorted(link for link in links if link in network.original)


def critical_pumps(network, metrics):
    """Pumps to strengthen: a node at or upstream of their wet well floods,
    and the network below them is within the limits (so more pumped flow
    is not pushed into a network that already fails)."""
    flooded = set(metrics["flooded_nodes"])
    return sorted(pump for pump in network.pumps
                  if flooded & network.upstream_nodes[pump] and network.downstream_ok(metrics, pump))


def optimize(base_inp, initial_rpt, output_dir, settings, run_solver, progress=None):
    """Optimise circular conduit diameters and pump capacities.

    ``run_solver(inp, rpt, out)`` runs SWMM.
    """
    if settings.max_simulations < 1:
        raise ValueError("Configure at least one simulation.")
    sizes = sorted(set(float(d) for d in settings.diameters_m))
    if not sizes:
        raise ValueError("Enter at least one available diameter.")
    factors = sorted({1.0} | {float(f) for f in settings.pump_factors if float(f) > 1.0})
    os.makedirs(output_dir, exist_ok=True)
    base = InpDocument.read(base_inp)
    network = _Network(base, with_pumps=settings.optimize_pumps)
    if not network.original and not network.pumps:
        raise ValueError("The model has no circular conduits to optimise.")
    conduit_ids = set(network.ends)
    initial = hydraulic_metrics(initial_rpt, settings, conduit_ids)
    if not initial["reliable"]:
        raise ValueError(
            "The initial report has a flow routing continuity error of {:+.2f} % (limit {:.0f} %): "
            "the model is numerically unstable and cannot be optimised.".format(
                initial["continuity_error_pct"] or 0.0, settings.max_continuity_error_pct))
    # A QMAX_LPS limit already exceeded in the base model cannot be a reason
    # to refuse every alternative; otherwise it must keep holding.
    check_qmax = _flow_limited_outlets_ok(base, initial_rpt)

    def catalogue(link):
        return factors if link in network.pumps else sizes

    trials = []
    seen = {}

    def key(design):
        return tuple(sorted((link, round(d, 6)) for link, d in design.items()))

    def rank(state):
        metrics = state["metrics"]
        return (0 if metrics["feasible"] else 1, metrics["score"], state["pump_flow"], state["volume"])

    def evaluate(design, action):
        k = key(design)
        if k in seen:
            return seen[k]
        if len(trials) >= settings.max_simulations:
            return None
        number = len(trials) + 1
        stem = "trial_{:03d}".format(number)
        paths = [os.path.join(output_dir, stem + ext) for ext in (".inp", ".rpt", ".out")]
        network.document(design).write(paths[0])
        run_solver(*paths)
        metrics = hydraulic_metrics(paths[1], settings, conduit_ids)
        valid = metrics["reliable"]
        reason = ""
        if not metrics["reliable"]:
            reason = "Routing continuity error above the limit"
        elif check_qmax and not _flow_limited_outlets_ok(base, paths[1]):
            valid = False
            reason = "QMAX_LPS flow limit exceeded"
        if not valid:
            metrics = dict(metrics, score=float("inf"), feasible=False)
        trial = Trial(number, action, metrics["score"], metrics["flood_m3"], metrics["overload_pct"],
                      False, paths[0], paths[1], paths[2], reason)
        trials.append(trial)
        state = {"design": dict(design), "metrics": metrics, "volume": network.added_volume(design),
                 "pump_flow": network.added_pump_flow(design),
                 "trial": trial, "rpt": paths[1], "out": paths[2]}
        seen[k] = state
        if progress:
            progress(number, action, metrics)
        return state

    start = {"design": network.initial_design(), "metrics": initial, "volume": 0.0, "pump_flow": 0.0,
             "trial": None, "rpt": initial_rpt, "out": ""}
    seen[key(start["design"])] = start
    best = start

    # Phase 1: grow critical conduits and pumps together until the
    # thresholds are met. A pump whose larger capacity floods or overloads
    # the network below it, or breaks a QMAX_LPS limit, is capped.
    current = start
    capped = {}
    stall = 0
    while not best["metrics"]["feasible"] and len(trials) < settings.max_simulations:
        upgrades = []
        design = dict(current["design"])
        pumps = [p for p in critical_pumps(network, current["metrics"])
                 if design[p] < capped.get(p, float("inf")) - 1e-9 and _next_size(factors, design[p]) is not None]
        # While a pump can still grow, its upstream conduits wait: flooding
        # above a pump that is too small is cured by pumping, not by
        # turning the pipes into storage. A pump held back by the network
        # below it may grow once that network is fixed, so they wait for
        # that too, but only while there is something else to do.
        flooded = set(current["metrics"]["flooded_nodes"])
        waiting = set()
        for p in network.pumps:
            if (flooded & network.upstream_nodes[p] and design[p] < capped.get(p, float("inf")) - 1e-9
                    and _next_size(factors, design[p]) is not None):
                waiting |= network.upstream_nodes[p]
        critical = critical_conduits(network, current["metrics"])
        for hold in (waiting, set()):
            conduits = [link for link in critical if not (set(network.ends[link]) <= hold)]
            for link in conduits + pumps:
                bigger = _next_size(catalogue(link), design[link])
                if bigger is not None and bigger <= capped.get(link, float("inf")) + 1e-9:
                    upgrades.append((link, design[link], bigger))
                    design[link] = bigger
            if upgrades:
                break
        if not upgrades:
            break
        action = "Enlarge: " + ", ".join(network.describe(*u) for u in upgrades)
        state = evaluate(design, action)
        if state is None:
            break
        grown_pumps = [link for link, _old, _new in upgrades if link in network.pumps]
        harmful = [
            p for p in grown_pumps
            if state["metrics"]["score"] == float("inf") or
            (network.downstream_ok(current["metrics"], p) and not network.downstream_ok(state["metrics"], p))
        ]
        if harmful and state["trial"] is not None and not state["trial"].accepted:
            # Keep the pumps at their previous capacity and try again without them.
            for p in harmful:
                capped[p] = current["design"][p]
            state["trial"].reason = state["trial"].reason or (
                "More pumped flow overloads the network downstream of " + ", ".join(harmful))
            continue
        if rank(state) < rank(best):
            state["trial"].accepted = True
            state["trial"].reason = state["trial"].reason or "Improves the best configuration so far"
            best = state
            stall = 0
        else:
            state["trial"].reason = state["trial"].reason or "Not better than the best configuration; search continues from it"
            stall += 1
            if stall >= settings.max_grow_stall:
                break
        current = state

    # Phase 2: reduce enlarged conduits, then pumps, while the result stays as good.
    current = best
    improved = True
    while improved and len(trials) < settings.max_simulations:
        improved = False

        def saving(link):
            d = current["design"][link]
            smaller = _previous_size(catalogue(link), d, network.floor(link)) or 0.0
            if link in network.pumps:
                return (1, -(d - smaller))
            return (0, -network.length.get(link, 0.0) * (d ** 2 - smaller ** 2))

        enlarged = sorted((link for link, d in current["design"].items() if d > network.floor(link) + 1e-9),
                          key=saving)
        for link in enlarged:
            smaller = _previous_size(catalogue(link), current["design"][link], network.floor(link))
            if smaller is None:
                continue
            design = dict(current["design"])
            design[link] = smaller
            state = evaluate(design, "Reduce: " + network.describe(link, current["design"][link], smaller))
            if state is None:
                break
            if state["trial"] is None:
                continue
            if current["metrics"]["feasible"]:
                keep = state["metrics"]["feasible"]
            else:
                keep = state["metrics"]["score"] <= current["metrics"]["score"] + 1e-9
            if keep:
                if not state["trial"].accepted:
                    state["trial"].accepted = True
                    state["trial"].reason = state["trial"].reason or "Smaller, result not worse"
                current = state
                improved = True
            elif not state["trial"].reason:
                state["trial"].reason = "Reduction would worsen the result"
    best = current

    best_inp = os.path.join(output_dir, "modello_swmm_ottimizzato.inp")
    final_rpt = os.path.join(output_dir, "modello_swmm_ottimizzato.rpt")
    final_out = os.path.join(output_dir, "modello_swmm_ottimizzato.out")
    network.document(best["design"]).write(best_inp)
    if os.path.isfile(best["rpt"]):
        shutil.copy2(best["rpt"], final_rpt)
    if best["out"] and os.path.isfile(best["out"]):
        shutil.copy2(best["out"], final_out)
    if best["trial"] is not None:
        best["trial"].reason = "Final solution selected"
    with open(os.path.join(output_dir, "riepilogo_ottimizzazione.csv"), "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(("run", "azione", "punteggio_idraulico", "esondazione_m3", "sovraccarico_pct",
                         "accettata", "file_inp", "motivo"))
        for trial in trials:
            writer.writerow((trial.run, trial.action, trial.score, trial.flood_m3, trial.overload_pct,
                             "SI" if trial.accepted else "NO", trial.inp_path, trial.reason))
    pumps = {
        pump: {"factor": best["design"][pump], "max_flow": info["max_flow"],
               "new_max_flow": info["max_flow"] * best["design"][pump]}
        for pump, info in network.pumps.items()
    }
    return OptimizerResult(best_inp, final_rpt if os.path.isfile(final_rpt) else best["rpt"],
                           final_out if os.path.isfile(final_out) else best["out"],
                           best["metrics"]["feasible"], len(trials), trials, pumps, list(network.skipped_pumps))
