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

from . import pump_catalog
from . import pump_station as stations
from . import velocity_checks


_NUMBER = re.compile(r"^[+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?$")


@dataclass
class OptimizerSettings:
    max_fill_pct: float = 80.0
    max_flood_m3: float = 0.0
    diameters_m: tuple = (0.2, 0.25, 0.3, 0.4, 0.5, 0.6, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5)
    max_continuity_error_pct: float = 5.0
    # Conduit velocity limits [m/s] (0 = not checked). They are reported
    # (velocity_checks.py), not used to choose the diameters: the velocity
    # depends mostly on the slope.
    min_velocity_ms: float = 0.5
    max_velocity_ms: float = 4.0
    max_simulations: int = 150
    # Phase 1 stops after this many consecutive steps without improvement.
    max_grow_stall: int = 3
    # Pumps with a curve: capacity as a factor of the user's curve flows.
    optimize_pumps: bool = True
    pump_factors: tuple = (1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0)
    # Pump stations (see pump_station.py). 0 start-ups per hour = no check,
    # and a strengthened pump keeps the user's start/stop levels.
    max_starts_per_hour: float = 10.0
    max_duty_pumps: int = 3
    standby_pump: bool = True
    # Wet-well levels above its invert [m]; 0 = the pump's own stop level /
    # the invert of the lowest sewer entering the wet well.
    wet_well_min_level_m: float = 0.0
    wet_well_max_level_m: float = 0.0
    # False: conduit diameters are left as they are (pump stations only, as
    # in the coordinated sizing). pump_ids: only these pumps are optimised
    # (empty = every pump with a curve).
    optimize_conduits: bool = True
    pump_ids: tuple = ()
    # {pump: flow in the INP flow units}: the station never pumps less (e.g.
    # the flow an overflow weir upstream passes on downstream).
    pump_min_flow: dict = field(default_factory=dict)
    # {conduit: diameter [m]}: the search starts from these diameters instead
    # of the ones of the base model, which stay the smallest allowed (as in
    # the coordinated sizing, where a later pass may shrink a conduit that an
    # earlier pass enlarged). The initial report must be a run of them.
    start_diameters: dict = field(default_factory=dict)
    # A conduit is never enlarged beyond the depth of the manholes at its
    # ends (its crown would rise above the ground).
    fit_node_depth: bool = True
    # Only these circular conduits are optimised (empty = all of them).
    conduit_ids: tuple = ()
    # A station already at the largest factor whose wet well still backs up
    # the sewers entering it gets a larger wet well (phase 1).
    grow_wet_well: bool = True
    # Start/stop levels of planned stations: smallest start/stop differential
    # [m] (also never below the user's own start - stop), and a search with
    # SWMM for the differential with the fewest start-ups that keeps the
    # sewers entering the wet well free (phase 4).
    min_level_differential_m: float = 0.30
    optimize_levels: bool = True
    # Coordinated sizing: the conduits below a pump are sized after it, so
    # a circular conduit too small for more pumped flow does not cap the pump.
    downstream_conduits_sized: bool = False
    # Pump catalogue (pump_catalog.PumpModel list): after the search, every
    # PUMP3 pump gets the smallest real model that delivers, at the head it
    # works against, the flow the scaled curve delivered (empty = the curve
    # stays scaled by a factor).
    pump_catalog: tuple = ()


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
    # Design variables of the selected configuration (diameters, pump
    # factors and the "#n"/"#k"/"#a" station keys), for _Network.document().
    design: dict = field(default_factory=dict)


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


def node_max_depths(path):
    """{node: maximum depth [m]} from the "Node Depth Summary" of a report."""
    with open(path, "r", encoding="utf-8", errors="ignore") as handle:
        lines = handle.readlines()
    depths = {}
    for line in _section_data(lines, "Node Depth Summary"):
        parts = line.split()
        if len(parts) >= 4:
            try:
                depths[parts[0]] = float(parts[3])
            except ValueError:
                pass
    return depths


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


STABLE_ROUTING_STEP_S = 5
# Flow instability index [%] of a conduit (SWMM "Highest Flow Instability
# Indexes": share of the report steps where its flow turns) above which a run
# is repeated even with a good global continuity: a large flat pipe backed up
# into a small storage or wet well can slosh while the network balance is fine.
STABLE_INSTABILITY_INDEX = 15


def flow_instability(path, links=None):
    """{link: index [%]} of the "Highest Flow Instability Indexes" table of a
    SWMM report (only ``links`` when given; empty when all links are stable)."""
    with open(path, "r", encoding="utf-8", errors="ignore") as handle:
        text = handle.read()
    section = re.search(r"Highest Flow Instability Indexes\s*\n\s*\*+\s*\n", text, re.IGNORECASE)
    if not section:
        return {}
    found = {}
    for line in text[section.end():].splitlines():
        match = re.match(r"\s*Link\s+(\S+)\s+\((\d+(?:\.\d+)?)\)", line)
        if not match:
            if line.strip():
                break
            if found:
                break
            continue
        if links is None or match.group(1).casefold() in links:
            found[match.group(1)] = float(match.group(2))
    return found


def _set_option(text, key, value):
    match = re.search(r"^(\s*{}\s+)(\S+)".format(key), text, re.M | re.I)
    if match:
        return text[:match.start(2)] + value + text[match.end(2):], match.group(2)
    section = re.search(r"^\[OPTIONS\][^\n]*\n", text, re.M | re.I)
    if not section:
        return text, None
    return text[:section.end()] + "{:<22} {}\n".format(key, value) + text[section.end():], None


def _seconds(value):
    parts = [float(x) for x in value.split(":")]
    return sum(v * 60 ** i for i, v in enumerate(reversed(parts)))


def run_stable(runner, inp, rpt, out, limit_pct=5.0, step_s=STABLE_ROUTING_STEP_S, log=None,
               instability_pct=STABLE_INSTABILITY_INDEX):
    """Run SWMM and repeat an unstable run once, with the INP rewritten so it
    always matches its RPT/OUT.

    * Flow routing continuity error above ``limit_pct`` (e.g. a large
      surcharged pipe into a small wet well): repeated with a routing step of
      ``step_s`` seconds.
    * A conduit with a flow instability index of at least ``instability_pct``
      while the global continuity is fine (a flat pipe backed up by a small
      storage or orifice sloshes): a shorter step alone makes the oscillation
      worse, so it is repeated with ``step_s`` and full inertial damping
      (INERTIAL_DAMPING FULL), which removes it.

    Returns the routing step used (s) when the run was repeated, else None."""
    runner(inp, rpt, out)
    if not os.path.isfile(rpt):
        return None
    error = routing_continuity_error(rpt)
    with open(inp, "r", encoding="utf-8", errors="ignore") as handle:
        text = handle.read()
    reasons = []
    if error is not None and abs(error) > limit_pct:
        reasons.append("{:+.2f} % continuity error".format(error))
    damp = False
    if instability_pct:
        try:
            conduits = {t[0].casefold() for _i, t, _c in InpDocument(text).rows("CONDUITS") if t}
        except Exception:
            conduits = None
        unstable = {k: v for k, v in flow_instability(rpt, conduits).items() if v >= instability_pct}
        if unstable:
            damp = True
            reasons.append("flow instability index " + ", ".join(
                "{} {:g} %".format(k, v) for k, v in sorted(unstable.items(), key=lambda kv: -kv[1])))
    if not reasons:
        return None
    changed = False
    current = re.search(r"^\s*ROUTING_STEP\s+(\S+)", text, re.M | re.I)
    if current is None and not damp:
        return None
    if current is not None and _seconds(current.group(1)) > step_s + 1e-9:
        text, _old = _set_option(text, "ROUTING_STEP", "00:00:{:02d}".format(int(step_s)))
        changed = True
    if damp:
        damping = re.search(r"^\s*INERTIAL_DAMPING\s+(\S+)", text, re.M | re.I)
        if damping is None or damping.group(1).upper() != "FULL":
            text, _old = _set_option(text, "INERTIAL_DAMPING", "FULL")
            changed = True
    if not changed:
        return None
    with open(inp, "w", encoding="utf-8") as handle:
        handle.write(text)
    runner(inp, rpt, out)
    if log:
        after = routing_continuity_error(rpt)
        left = flow_instability(rpt)
        log("Unstable SWMM run ({}) repeated with a {} s routing step{}: {}{}.".format(
            "; ".join(reasons), step_s, " and full inertial damping" if damp else "",
            "{:+.2f} %".format(after) if after is not None else "no continuity data",
            ", highest instability index {:g} %".format(max(left.values())) if left else ", all links stable"))
    return step_s


def apply_orifice_flow_limits(document, report_path, relative_tolerance=0.01, peaks=None):
    """Resize flow-limited circular orifices from their simulated peak flow.

    QMAX_LPS metadata is stored in the [ORIFICES] row comment. Because the
    simulated upstream head changes when the outlet changes, callers rerun SWMM
    and invoke this function until it returns no changes. ``peaks`` maps the
    casefolded link IDs to their peak flow [L/s] in the forward direction (from
    the binary output); without it the report |Qmax| is used, which also counts
    backflow.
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
        if peaks is not None and tokens[0].casefold() in peaks:
            simulated = peaks[tokens[0].casefold()]
        else:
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
    velocity = velocity_checks.check_report(
        report_path, getattr(settings, "min_velocity_ms", velocity_checks.MIN_VELOCITY_MS),
        getattr(settings, "max_velocity_ms", velocity_checks.MAX_VELOCITY_MS), conduit_ids)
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
        "node_depths": node_max_depths(report_path),
        "feasible": reliable and flood_sum <= 1e-9 and overload_sum <= 1e-9,
        # Reported only: not part of the score or of the feasibility.
        "slow_links": sorted(velocity["slow"]),
        "fast_links": sorted(velocity["fast"]),
        "velocity": velocity,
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

    def __init__(self, base, with_pumps=True, settings=None):
        self.base = base
        settings = settings or OptimizerSettings()
        self.starts_limit = float(settings.max_starts_per_hour or 0.0)
        self.max_pumps = max(1, int(settings.max_duty_pumps))
        self.min_level = float(settings.wet_well_min_level_m or 0.0)
        self.max_level = float(settings.wet_well_max_level_m or 0.0)
        self.max_fill_pct = float(settings.max_fill_pct or 80.0)
        self.min_differential = float(getattr(settings, "min_level_differential_m", 0.0) or 0.0)
        options = {t[0].upper(): t[1].upper() for _i, t, _c in base.rows("OPTIONS") if len(t) >= 2}
        self.flow_units = options.get("FLOW_UNITS", "LPS")
        self.flow_to_cms = stations.FLOW_TO_CMS.get(self.flow_units, 0.001)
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
        # Every circular conduit, also when the conduits are not optimised
        # here (the coordinated sizing sizes them in a later step).
        self.circular = set()
        for _i, tokens, _c in base.rows("XSECTIONS"):
            if len(tokens) >= 3 and tokens[0] in self.ends and tokens[1].upper() == "CIRCULAR":
                self.circular.add(tokens[0])
                if not settings.optimize_conduits:
                    continue
                if settings.conduit_ids and tokens[0] not in set(settings.conduit_ids):
                    continue
                try:
                    self.original[tokens[0]] = float(tokens[2])
                except ValueError:
                    pass
        self.max_diameter = conduit_depth_limits(base) if getattr(settings, "fit_node_depth", True) else {}
        self.downstream_conduits_sized = bool(getattr(settings, "downstream_conduits_sized", False))
        # Every link, to know what lies upstream and downstream of a pump.
        self.link_ends = {}
        for section in _LINK_SECTIONS:
            for _i, tokens, _c in base.rows(section):
                if len(tokens) >= 3:
                    self.link_ends[tokens[0]] = (tokens[1], tokens[2], section)
        self.pumps = {}
        self.skipped_pumps = []
        self.pump_filter = {str(p) for p in (settings.pump_ids or ())}
        self.min_flow = settings.pump_min_flow
        self.catalog = list(getattr(settings, "pump_catalog", None) or ())
        # INP flow units per L/s.
        self.lps_to_units = 0.001 / self.flow_to_cms
        self.min_factor = {}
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
            if self.pump_filter and pump_id not in self.pump_filter:
                continue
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
            kind = rows[0][1][1].upper() if len(rows[0][1]) >= 4 else ""
            self.pumps[pump_id] = {
                "row": index, "tokens": tokens, "comment": comment, "curve": curve,
                "curve_rows": rows, "shared": users.get(curve, 0) > 1,
                "max_flow": max(flows), "from": tokens[1], "to": tokens[2], "kind": kind,
                "startup": stations._float(tokens[5]) if len(tokens) > 5 else None,
                "shutoff": stations._float(tokens[6]) if len(tokens) > 6 else None,
                "well": stations.WetWell(self.base, tokens[1], self.flow_units),
                # Below this depth the curve delivers nothing: stopping lower is meaningless.
                "dead_band": stations.pump_dead_band(self.base, pump_id),
            }
        minimum = {str(k): float(v) for k, v in (self.min_flow or {}).items()}
        self.min_factor = {p: max(1.0, minimum.get(p, 0.0) / info["max_flow"]) for p, info in self.pumps.items()}
        self.upstream_nodes = {p: self._walk(info["from"], upstream=True) | {info["from"]}
                               for p, info in self.pumps.items()}
        # Pipes that discharge into each wet well: above the filling limit
        # they are backed up by a pump that is too small.
        self.inflow_links = {p: {link for link, (_a, b, _s) in self.link_ends.items() if b == info["from"]}
                             for p, info in self.pumps.items()}
        # Water level in each wet well [m above its invert] above which the
        # sewers entering it are backed up beyond the filling limit.
        heights = {t[0]: _float_or(t[2]) for _i, t, _c in self.base.rows("XSECTIONS") if len(t) >= 3}
        fill = float(self.max_fill_pct) / 100.0
        self.backwater_level = {}
        for p, info in self.pumps.items():
            levels = []
            for _i, t, _c in self.base.rows("CONDUITS"):
                if len(t) >= 7 and t[2] == info["from"] and heights.get(t[0]):
                    levels.append(max(0.0, _float_or(t[6]) or 0.0) + fill * heights[t[0]])
            if levels:
                self.backwater_level[p] = min(levels)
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
        if link.endswith("#a"):
            return 1.0
        return self.min_factor.get(link, 1.0) if link in self.pumps else self.original[link]

    def level_range(self, pump):
        """Lowest stop and highest start level [m above the wet-well invert]."""
        info = self.pumps[pump]
        lowest = self.min_level if self.min_level > 0 else (info["shutoff"] or 0.0)
        lowest = max(lowest, info.get("dead_band") or 0.0)
        return lowest, info["well"].highest_start(self.max_level)

    def differential_floor(self, pump):
        """Smallest start/stop differential [m]: the setting, or the user's
        own start - stop when larger."""
        info = self.pumps[pump]
        own = (info["startup"] - info["shutoff"]) if info["startup"] and info["shutoff"] is not None else 0.0
        return max(self.min_differential, own if own > 0 else 0.0)

    def station(self, design, pump):
        """How the pump station is built in ``design``; None = as in the base model."""
        info = self.pumps[pump]
        factor = design.get(pump, 1.0)
        explicit = any(pump + suffix in design for suffix in ("#n", "#k", "#a", "#m"))
        if not explicit and abs(factor - 1.0) <= 1e-9:
            return None
        model = self.catalog_model(design, pump)
        q_model = None
        if model is not None:
            # Flow of one catalogue pump at the duty head, in the INP units.
            q_model = model.flow_at(float(design.get(pump + "#h", 0.0))) * self.lps_to_units
        plain = {"n": int(design.get(pump + "#n") or 1) if model is not None else 1, "k": 1.0,
                 "a": design.get(pump + "#a", 1.0), "scale": factor, "levels": None, "fits": True,
                 "q_pump": q_model if model is not None else info["max_flow"] * factor, "area_m2": None,
                 "differential": None, "model": model}
        lowest, highest = self.level_range(pump)
        if self.starts_limit <= 0 or highest is None or highest <= lowest + 0.1:
            return plain
        well = info["well"]
        area_factor = design.get(pump + "#a", 1.0)
        k = design.get(pump + "#k", 1.0)
        q_total = info["max_flow"] * factor * self.flow_to_cms
        area = well.area((lowest + highest) / 2.0, area_factor)
        floor = self.differential_floor(pump)
        n = int(design.get(pump + "#n") or stations.first_guess_pumps(
            q_total, self.max_pumps, self.starts_limit, area, lowest, highest, floor))
        q_pump = q_model if model is not None else info["max_flow"] * factor / n
        levels, fits, differential = stations.plan_levels(
            q_pump * self.flow_to_cms, n, self.starts_limit, area, lowest, highest, k, floor)
        return {"n": n, "k": k, "a": area_factor, "scale": factor / n, "levels": levels, "fits": fits,
                "q_pump": q_pump, "area_m2": area, "differential": differential, "model": model}

    def catalog_model(self, design, pump):
        """The catalogue model chosen for ``pump`` in ``design`` (None = the
        curve scaled by a factor)."""
        index = design.get(pump + "#m")
        if index is None or not self.catalog:
            return None
        index = int(round(index))
        return self.catalog[index] if 0 <= index < len(self.catalog) else None

    def station_pumps(self, design, pump):
        station = self.station(design, pump)
        n = station["n"] if station else 1
        return [pump] + ["{}_{}".format(pump, i) for i in range(2, n + 1)]

    def all_pumps(self, design):
        ids = []
        for pump in self.pumps:
            ids.extend(self.station_pumps(design, pump))
        return ids

    def document(self, design):
        doc = self.base.clone()
        for index, tokens, comment in self.base.rows("XSECTIONS"):
            link = tokens[0] if tokens else None
            if link in self.original and link in design and abs(design[link] - self.original[link]) > 1e-9:
                new_tokens = list(tokens)
                new_tokens[2] = "{:.3f}".format(design[link])
                doc.set_tokens("XSECTIONS", index, new_tokens, comment)
        new_curves, new_pumps = [], []
        scaled_wells = set()
        for pump, info in self.pumps.items():
            station = self.station(design, pump)
            if station is None:
                continue
            pump_tokens = list(info["tokens"])
            scale = station["scale"]
            if station.get("model") is not None:
                # A real model of the catalogue: its own PUMP3 curve.
                curve = "CAT_{}".format(pump)
                pump_tokens[3] = curve
                new_curves.extend(pump_catalog.curve_rows(curve, station["model"], self.lps_to_units))
            elif abs(scale - 1.0) > 1e-9:
                curve = info["curve"]
                if info["shared"]:
                    # The curve is used by other pumps too: give this station its own copy.
                    curve = "{}_{}".format(info["curve"], pump)
                pump_tokens[3] = curve
                for row, tokens, comment in info["curve_rows"]:
                    scaled = list(tokens)
                    scaled[0] = curve
                    scaled[-1] = "{:.4f}".format(float(tokens[-1]) * scale)
                    if info["shared"]:
                        new_curves.append("  ".join(scaled))
                    else:
                        doc.set_tokens("CURVES", row, scaled, comment)
            if station["levels"]:
                while len(pump_tokens) < 7:
                    pump_tokens.append("ON" if len(pump_tokens) == 4 else "0")
                start, stop = station["levels"][0]
                pump_tokens[5], pump_tokens[6] = "{:.3f}".format(start), "{:.3f}".format(stop)
            doc.set_tokens("PUMPS", info["row"], pump_tokens, info["comment"])
            for number, (start, stop) in enumerate(station["levels"] or [], start=1):
                if number == 1:
                    continue
                extra = list(pump_tokens)
                extra[0] = "{}_{}".format(pump, number)
                extra[5], extra[6] = "{:.3f}".format(start), "{:.3f}".format(stop)
                new_pumps.append("  ".join(extra) + "  ;duty pump {} of station {}".format(number, pump))
            if abs(station["a"] - 1.0) > 1e-9 and info["from"] not in scaled_wells:
                # Pumps sharing a wet well: it is enlarged once, by the
                # largest area factor among them.
                factor = max(design.get(other + "#a", 1.0) for other, o in self.pumps.items()
                             if o["from"] == info["from"])
                scaled_wells.add(info["from"])
                self._scale_wet_well(doc, info["well"], pump, factor, new_curves)
        if new_curves:
            doc.body("CURVES").extend(new_curves)
        if new_pumps:
            doc.body("PUMPS").extend(new_pumps)
        return doc

    @staticmethod
    def _scale_wet_well(doc, well, pump, factor, new_curves):
        if not well.can_grow:
            return
        tokens = list(well.storage_tokens)
        if well.curve_rows:
            curve = well.curve
            if well.curve_shared:
                curve = "{}_{}".format(well.curve, pump)
                tokens[5] = curve
                doc.set_tokens("STORAGE", well.storage_row, tokens, well.storage_comment)
            for row, curve_tokens, comment in well.curve_rows:
                scaled = list(curve_tokens)
                scaled[0] = curve
                scaled[-1] = "{:.3f}".format(float(curve_tokens[-1]) * factor)
                if well.curve_shared:
                    new_curves.append("  ".join(scaled))
                else:
                    doc.set_tokens("CURVES", row, scaled, comment)
        else:
            tokens[5] = "{:.4f}".format(well.functional[0] * factor)
            tokens[7] = "{:.4f}".format(well.functional[2] * factor)
            doc.set_tokens("STORAGE", well.storage_row, tokens, well.storage_comment)

    def added_volume(self, design):
        """Extra pipe volume [m3] compared with the base model."""
        return sum(
            self.length.get(link, 0.0) * math.pi / 4.0 * max(0.0, d ** 2 - self.original[link] ** 2)
            for link, d in design.items() if link in self.original)

    def added_pump_flow(self, design):
        """Extra pump capacity [flow units] compared with the base model."""
        return sum(info["max_flow"] * max(0.0, design.get(pump, 1.0) - 1.0) for pump, info in self.pumps.items())

    def downstream_ok(self, metrics, pump):
        """No flooding and no conduit above the filling limit below the pump.

        With ``downstream_conduits_sized`` (coordinated sizing, where the
        conduits are sized after the pumps) a circular conduit below the pump
        that is too small, or a node that floods only into such conduits,
        does not hold the pump back: the conduit step enlarges them for the
        pumped flow. Otherwise a station that is too small stays so, and the
        conduits upstream of it are enlarged to store what it cannot pump."""
        nodes, links = self.downstream[pump]
        flooded = set(metrics["flooded_nodes"]) & nodes
        critical = set(metrics["critical_links"]) & links
        if self.downstream_conduits_sized:
            critical -= self.circular
            flooded = {node for node in flooded
                       if not self._drains_into_circular(node)}
        return not flooded and not critical

    def _drains_into_circular(self, node):
        """True when every link leaving ``node`` is a circular conduit."""
        leaving = [link for link, (a, _b, _s) in self.link_ends.items() if a == node]
        return bool(leaving) and all(link in self.circular for link in leaving)

    def describe_station(self, design, pump):
        station = self.station(design, pump)
        if station is None:
            return "station {}: as entered".format(pump)
        model = " ({})".format(station["model"].label) if station.get("model") is not None else ""
        if not station["levels"]:
            return "station {}: {} x {:.1f}{}".format(pump, station["n"], station["q_pump"], model)
        levels = ", ".join("{:.2f}/{:.2f}".format(*pair) for pair in station["levels"])
        return "station {}: {} x {:.1f}{}, start/stop {} m, wet well x{:.2f}".format(
            pump, station["n"], station["q_pump"], model, levels, station["a"])

    def backs_up(self, metrics, pump):
        """True when the wet well of ``pump`` floods or its level rises above
        the filling limit of the sewers entering it (they are backed up)."""
        well = self.pumps[pump]["from"]
        if well in set(metrics["flooded_nodes"]):
            return True
        limit = self.backwater_level.get(pump)
        depth = (metrics.get("node_depths") or {}).get(well)
        return limit is not None and depth is not None and depth > limit + 0.01

    def describe(self, link, old, new):
        if link.endswith("#a") and link[:-2] in self.pumps:
            return "wet well {} area x{:.2f}->x{:.2f}".format(self.pumps[link[:-2]]["from"], old, new)
        if link in self.pumps:
            q = self.pumps[link]["max_flow"]
            return "pump {} x{:.2f}->x{:.2f} (max {:.1f}->{:.1f})".format(link, old, new, q * old, q * new)
        return "{} {:.3f}->{:.3f} m".format(link, old, new)


def _next_station_config(network, design, pump, cursor):
    """Next (duty pumps, differential factor, wet-well area factor) to try
    against too many start-ups: a larger differential, then one more duty
    pump, then a larger wet well. None when nothing is left."""
    if cursor is None:
        station = network.station(dict(design, **{pump + "#k": design.get(pump + "#k", 1.0)}), pump)
        if station is None or not station["levels"]:
            return None
        current = network.station(design, pump)
        if current is None or not current["levels"]:
            # The base model's own levels: start from the planned station.
            return station["n"], 1.0, 1.0
        cursor = (current["n"], current["k"], current["a"])
    n, k, a = cursor
    for k_next in stations.DIFFERENTIAL_FACTORS:
        if k_next > k + 1e-9:
            trial = dict(design, **{pump + "#n": n, pump + "#k": k_next, pump + "#a": a})
            if network.station(trial, pump)["fits"]:
                return n, k_next, a
            break
    if n < network.max_pumps:
        return n + 1, 1.0, a
    well = network.pumps[pump]["well"]
    if well.can_grow:
        bigger = [f for f in stations.AREA_FACTORS if f > a + 1e-9]
        if bigger:
            return n, 1.0, bigger[0]
    return None


def conduit_depth_limits(document):
    """{conduit: largest diameter [m] that fits in its end nodes}: the crown
    of the pipe stays within the depth of the manhole (or storage) at both
    ends, offsets included. Nodes without a depth (outfalls, depth 0 = set by
    SWMM) do not limit the pipe. A larger pipe would rise above the ground
    and, upstream of a flow limit, turn into storage."""
    depth, invert = {}, {}
    for section in ("JUNCTIONS", "STORAGE"):
        for _i, tokens, _c in document.rows(section):
            if len(tokens) >= 3:
                try:
                    invert[tokens[0]], depth[tokens[0]] = float(tokens[1]), float(tokens[2])
                except ValueError:
                    pass
    options = {t[0].upper(): t[1].upper() for _i, t, _c in document.rows("OPTIONS") if len(t) >= 2}
    elevation = options.get("LINK_OFFSETS", "DEPTH") == "ELEVATION"
    limits = {}
    for _i, tokens, _c in document.rows("CONDUITS"):
        if len(tokens) < 7:
            continue
        room = []
        for node, value in ((tokens[1], tokens[5]), (tokens[2], tokens[6])):
            if depth.get(node, 0.0) <= 0:
                continue
            try:
                offset = float(value)
            except ValueError:
                offset = 0.0
            if elevation and value != "*":
                offset -= invert[node]
            room.append(depth[node] - max(0.0, offset))
        if room:
            limits[tokens[0]] = max(0.0, min(room))
    return limits


def _float_or(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _next_size(sizes, diameter):
    return next((d for d in sizes if d > diameter + 1e-9), None)


def _previous_size(sizes, diameter, floor):
    """Next smaller catalogue size, never below the original diameter."""
    smaller = [d for d in sizes if d < diameter - 1e-9 and d >= floor - 1e-9]
    if smaller:
        return smaller[-1]
    return floor if floor < diameter - 1e-9 else None


def pump_duty_point(out_path, pump_ids, from_node, to_node):
    """(flow [L/s], head [m]) of the busiest pump of a station at its peak:
    the flow it delivered and the head it worked against (head of the
    delivery node minus head of the wet well, as SWMM reads a PUMP3 curve).
    None when the output cannot be read."""
    if not out_path or not os.path.isfile(out_path):
        return None
    try:
        from swmm.toolkit import output, shared_enum
    except ImportError:
        return None
    from .flow_direction import FLOW_TO_LPS

    handle = output.init()
    try:
        output.open(handle, str(out_path))
        count = output.get_times(handle, shared_enum.Time.NUM_PERIODS)
        units = output.get_units(handle)
        length = 0.3048 if units[0] == 0 else 1.0
        factor = FLOW_TO_LPS[units[1]]
        sizes = output.get_proj_size(handle)
        nodes = {output.get_elem_name(handle, shared_enum.ElementType.NODE, i).casefold(): i
                 for i in range(sizes[shared_enum.ElementType.NODE.value])}
        links = {output.get_elem_name(handle, shared_enum.ElementType.LINK, i).casefold(): i
                 for i in range(sizes[shared_enum.ElementType.LINK.value])}
        if from_node.casefold() not in nodes or to_node.casefold() not in nodes:
            return None
        head = shared_enum.NodeAttribute.HYDRAULIC_HEAD
        upper = output.get_node_series(handle, nodes[to_node.casefold()], head, 0, count - 1)
        lower = output.get_node_series(handle, nodes[from_node.casefold()], head, 0, count - 1)
        best = None
        for pump in pump_ids:
            index = links.get(str(pump).casefold())
            if index is None:
                continue
            flows = output.get_link_series(handle, index, shared_enum.LinkAttribute.FLOW_RATE, 0, count - 1)
            if not len(flows):
                continue
            step = max(range(len(flows)), key=lambda i: flows[i])
            q = flows[step] * factor
            if best is None or q > best[0]:
                best = (q, max(0.0, (upper[step] - lower[step]) * length))
        return best
    except Exception:
        return None
    finally:
        try:
            output.close(handle)
        except Exception:
            pass


# Catalogue models simulated per station, the smallest first.
CATALOG_TRIALS = 4


def critical_conduits(network, metrics):
    """Conduits to enlarge: filling above the limit, or leaving a flooded node."""
    flooded = set(metrics["flooded_nodes"])
    links = set(metrics["critical_links"])
    links |= {link for link, (upstream, _down) in network.ends.items() if upstream in flooded}
    return sorted(link for link in links if link in network.original)


def pump_short(network, metrics, pump):
    """True when the pump looks too small: a node at or upstream of its wet
    well floods, or a pipe into the wet well is above the filling limit
    (backed up by the wet well)."""
    return bool(set(metrics["flooded_nodes"]) & network.upstream_nodes[pump] or
                set(metrics["critical_links"]) & network.inflow_links.get(pump, set()))


def critical_pumps(network, metrics):
    """Pumps to strengthen: they look too small (see pump_short), and the
    network below them is within the limits (so more pumped flow is not
    pushed into a network that already fails)."""
    return sorted(pump for pump in network.pumps
                  if pump_short(network, metrics, pump) and network.downstream_ok(metrics, pump))


def optimize(base_inp, initial_rpt, output_dir, settings, run_solver, progress=None):
    """Optimise circular conduit diameters and pump capacities.

    ``run_solver(inp, rpt, out)`` runs SWMM.
    """
    if settings.max_simulations < 1:
        raise ValueError("Configure at least one simulation.")
    sizes = sorted(set(float(d) for d in settings.diameters_m))
    if not sizes and settings.optimize_conduits:
        raise ValueError("Enter at least one available diameter.")
    factors = sorted({1.0} | {float(f) for f in settings.pump_factors if float(f) > 1.0})
    os.makedirs(output_dir, exist_ok=True)
    base = InpDocument.read(base_inp)
    network = _Network(base, with_pumps=settings.optimize_pumps, settings=settings)
    factors = sorted(set(factors) | {round(f, 4) for f in network.min_factor.values()})
    if not network.original and not network.pumps:
        raise ValueError("The model has no circular conduits to optimise." if settings.optimize_conduits
                         else "The model has no pump with a curve to optimise.")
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
        if link.endswith("#a"):
            return stations.AREA_FACTORS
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
                 "starts": stations.startups_per_hour(paths[1], paths[2], network.all_pumps(design)),
                 "pump_flow": network.added_pump_flow(design),
                 "trial": trial, "rpt": paths[1], "out": paths[2]}
        seen[k] = state
        if progress:
            progress(number, action, metrics)
        return state

    initial_out = os.path.splitext(initial_rpt)[0] + ".out"
    first = network.initial_design()
    for link, diameter in (settings.start_diameters or {}).items():
        if link in network.original:
            first[link] = max(float(diameter), network.original[link])
    start = {"design": first, "metrics": initial, "volume": network.added_volume(first), "pump_flow": 0.0,
             "starts": stations.startups_per_hour(
                 initial_rpt, initial_out if os.path.isfile(initial_out) else "", list(network.pumps)),
             "trial": None, "rpt": initial_rpt, "out": ""}
    seen[key(start["design"])] = start
    best = start
    raised = {p: f for p, f in network.min_factor.items() if f > 1.0 + 1e-9}
    if raised:
        # Pumps below their minimum flow: the search starts from the minimum.
        design = dict(start["design"], **{p: round(f, 4) for p, f in raised.items()})
        state = evaluate(design, "Minimum capacity: " + ", ".join(
            network.describe(p, 1.0, round(f, 4)) for p, f in raised.items()))
        if state is not None and state["trial"] is not None:
            state["trial"].accepted = True
            state["trial"].reason = state["trial"].reason or "Minimum pump capacity"
            start = best = state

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
        # above a pump that is too small, or a pipe backed up by its wet
        # well, is cured by pumping, not by turning the pipes into storage.
        # A pump held back by the network below it may grow once that
        # network is fixed, so they wait for that too, but only while there
        # is something else to do.
        waiting = set()
        for p in network.pumps:
            if (pump_short(network, current["metrics"], p) and design[p] < capped.get(p, float("inf")) - 1e-9
                    and _next_size(factors, design[p]) is not None):
                waiting |= network.upstream_nodes[p]
        # A station already at its largest flow whose wet well still backs
        # the sewers up (or floods): the wet well grows, so the volume is
        # held there and not in enlarged sewers upstream (they slosh).
        wells = []
        for p in network.pumps:
            at_top = (_next_size(factors, design[p]) is None or design[p] >= capped.get(p, float("inf")) - 1e-9)
            if (settings.grow_wet_well and at_top and pump_short(network, current["metrics"], p) and network.backs_up(current["metrics"], p)
                    and network.pumps[p]["well"].can_grow):
                bigger = _next_size(stations.AREA_FACTORS, design.get(p + "#a", 1.0))
                if bigger is not None:
                    wells.append(p + "#a")
                    waiting |= network.upstream_nodes[p]
        critical = critical_conduits(network, current["metrics"])
        for well_key in wells:
            old_area = design.get(well_key, 1.0)
            design[well_key] = _next_size(stations.AREA_FACTORS, old_area)
            upgrades.append((well_key, old_area, design[well_key]))
        for hold in (waiting, set()):
            conduits = [link for link in critical if not (set(network.ends[link]) <= hold)]
            for link in conduits + pumps:
                bigger = _next_size(catalogue(link), design[link])
                if bigger is not None and bigger <= min(capped.get(link, float("inf")),
                                                        network.max_diameter.get(link, float("inf"))) + 1e-9:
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
            if link in network.pumps or link.endswith("#a"):
                return (1, -(d - smaller))
            return (0, -network.length.get(link, 0.0) * (d ** 2 - smaller ** 2))

        enlarged = sorted((link for link, d in current["design"].items()
                           if (link in network.pumps or link in network.original or
                               (link.endswith("#a") and link[:-2] in network.pumps))
                           and d > network.floor(link) + 1e-9),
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

    # Phase 3: start-ups per hour of every pump station. Raise the start/stop
    # differential, then split the flow over one more duty pump, then enlarge
    # the wet well, keeping only changes that do not worsen the hydraulics.
    limit = network.starts_limit
    if limit > 0:
        for pump in network.pumps:
            def station_starts(state):
                ids = network.station_pumps(state["design"], pump)
                return max((state["starts"].get(i, 0) for i in ids), default=0)

            cursor = None
            while station_starts(current) > limit and len(trials) < settings.max_simulations:
                cursor = _next_station_config(network, current["design"], pump, cursor)
                if cursor is None:
                    break
                design = dict(current["design"])
                design[pump + "#n"], design[pump + "#k"], design[pump + "#a"] = cursor
                before = station_starts(current)
                state = evaluate(design, "Start-ups {} > {:g}/h, {}".format(
                    pump, limit, network.describe_station(design, pump)))
                if state is None:
                    break
                if state["trial"] is None:
                    continue
                if current["metrics"]["feasible"]:
                    hydraulics_ok = state["metrics"]["feasible"]
                else:
                    hydraulics_ok = state["metrics"]["score"] <= current["metrics"]["score"] + 1e-9
                after = station_starts(state)
                if hydraulics_ok and after < before:
                    state["trial"].accepted = True
                    state["trial"].reason = state["trial"].reason or "Fewer start-ups per hour ({} -> {})".format(before, after)
                    current = state
                elif not state["trial"].reason:
                    state["trial"].reason = ("Start-ups not reduced ({} -> {})".format(before, after) if hydraulics_ok
                                             else "Would worsen the hydraulic result")
    best = current

    # Phase 4: start/stop levels. Every larger differential that still fits
    # is simulated; the station keeps the one with the fewest start-ups per
    # hour whose hydraulics are not worse (no flooding, no conduit - the
    # sewers entering the wet well included - above the filling limit),
    # then the lowest peak level.
    level_search = {}
    if limit > 0 and getattr(settings, "optimize_levels", True):
        for pump in network.pumps:
            station = network.station(current["design"], pump)
            if station is None or not station["levels"]:
                continue
            well = network.pumps[pump]["from"]

            def station_starts(state):
                ids = network.station_pumps(state["design"], pump)
                return max((state["starts"].get(i, 0) for i in ids), default=0)

            def hydraulics_ok(state):
                if current["metrics"]["feasible"]:
                    return state["metrics"]["feasible"]
                return state["metrics"]["score"] <= current["metrics"]["score"] + 1e-9

            def peak(state):
                return (state["metrics"].get("node_depths") or {}).get(well)

            fixed = {pump + "#n": station["n"], pump + "#a": station["a"]}
            candidates = [current]
            for k in stations.LEVEL_FACTORS:
                if k <= station["k"] + 1e-9 or len(trials) >= settings.max_simulations:
                    continue
                design = dict(current["design"], **fixed)
                design[pump + "#k"] = k
                if not network.station(design, pump)["fits"]:
                    break
                state = evaluate(design, "Levels {}: {}".format(pump, network.describe_station(design, pump)))
                if state is None:
                    break
                candidates.append(state)
            rows = []
            for state in candidates:
                built = network.station(state["design"], pump)
                rows.append({"k": built["k"] if built else 1.0,
                             "levels": [list(x) for x in (built or {}).get("levels") or []],
                             "differential_m": (built or {}).get("differential"),
                             "starts_per_hour": station_starts(state), "peak_m": peak(state),
                             "backs_up": network.backs_up(state["metrics"], pump),
                             # The filling limit of the incoming sewers is part
                             # of the hydraulic check (no conduit above it).
                             "ok": hydraulics_ok(state) and station_starts(state) <= limit})
            good = [(row, state) for row, state in zip(rows, candidates) if row["ok"]]
            if good:
                chosen_row, chosen = min(good, key=lambda rs: (rs[0]["starts_per_hour"], rs[0]["peak_m"] or 0.0,
                                                                 rs[0]["k"]))
                chosen_row["chosen"] = True
                if chosen is not current:
                    chosen["trial"].accepted = True
                    chosen["trial"].reason = chosen["trial"].reason or (
                        "Fewest start-ups within the hydraulic limits")
                    current = chosen
            level_search[pump] = rows
    best = current

    # Phase 5: real pumps from the catalogue. The flow a PUMP3 station
    # delivered with its scaled curve, at the head it worked against, is the
    # duty point; the smallest model that reaches it replaces the curve and
    # is simulated (the real flow differs: hydraulics and start-ups must
    # still hold), else the next model is tried.
    catalog_log = {}
    if network.catalog:
        initial_out_ok = initial_out if os.path.isfile(initial_out) else ""
        for pump, info in network.pumps.items():
            entry = catalog_log.setdefault(pump, {"tried": []})
            if info.get("kind") != "PUMP3":
                entry["note"] = "curve {} is {}, not PUMP3: kept scaled".format(info["curve"], info.get("kind") or "?")
                continue
            station = network.station(current["design"], pump)
            ids = network.station_pumps(current["design"], pump)
            duty = pump_duty_point(current["out"] or initial_out_ok, ids, info["from"], info["to"])
            if duty is None or duty[0] <= 0:
                entry["note"] = "duty point not readable from the SWMM output: kept scaled"
                continue
            q_req, head = duty
            entry["duty_flow_lps"], entry["duty_head_m"] = q_req, head
            order = pump_catalog.candidates(network.catalog, q_req, head)
            if not order:
                entry["note"] = "no catalogue model delivers {:.1f} L/s at {:.2f} m: kept scaled".format(q_req, head)
                continue

            def station_starts(state):
                return max((state["starts"].get(i, 0) for i in network.station_pumps(state["design"], pump)),
                           default=0)

            before = station_starts(current)
            fixed = {pump + "#n": station["n"] if station else 1, pump + "#h": round(head, 3)}
            if station:
                fixed[pump + "#k"], fixed[pump + "#a"] = station["k"], station["a"]
            chosen = None
            for index in order[:CATALOG_TRIALS]:
                if len(trials) >= settings.max_simulations:
                    break
                model = network.catalog[index]
                design = dict(current["design"], **fixed)
                design[pump + "#m"] = index
                state = evaluate(design, "Catalogue {}: {} ({:.1f} L/s at {:.2f} m)".format(
                    pump, model.label, model.flow_at(head), head))
                if state is None:
                    break
                if state["trial"] is None:
                    continue
                if current["metrics"]["feasible"]:
                    ok = state["metrics"]["feasible"]
                else:
                    ok = state["metrics"]["score"] <= current["metrics"]["score"] + 1e-9
                starts = station_starts(state)
                starts_ok = not limit or starts <= max(limit, before)
                entry["tried"].append({"model": model.label, "flow_lps": model.flow_at(head),
                                       "hydraulics_ok": ok, "starts_per_hour": starts, "ok": ok and starts_ok})
                if ok and starts_ok:
                    state["trial"].accepted = True
                    state["trial"].reason = state["trial"].reason or "Smallest catalogue model that meets the limits"
                    current = chosen = state
                    break
                state["trial"].reason = state["trial"].reason or (
                    "Would worsen the hydraulic result" if not ok
                    else "Start-ups {} > {:g}/h".format(starts, max(limit, before)))
            if chosen is None:
                entry["note"] = "no catalogue model passed the check: kept scaled"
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
    pumps = {}
    for pump, info in network.pumps.items():
        station = network.station(best["design"], pump)
        ids = network.station_pumps(best["design"], pump)
        starts = max((best["starts"].get(i, 0) for i in ids), default=None) if best.get("starts") else None
        levels = station["levels"] if station and station["levels"] else [(info["startup"], info["shutoff"])]
        area = station["area_m2"] if station and station["area_m2"] else None
        pumps[pump] = {
            "factor": best["design"][pump], "max_flow": info["max_flow"],
            "catalog_model": station["model"].label if station and station.get("model") is not None else None,
            "catalog_dn_mm": station["model"].dn_mm if station and station.get("model") is not None else None,
            "catalog_power_kw": (station["model"].power_at(station["q_pump"] / network.lps_to_units)
                                 if station and station.get("model") is not None else None),
            "catalog_points": ([list(p) for p in station["model"].points]
                               if station and station.get("model") is not None else None),
            "catalog_search": catalog_log.get(pump),
            "new_max_flow": (station["q_pump"] * station["n"] if station and station.get("model") is not None
                             else info["max_flow"] * best["design"][pump]),
            "duty_pumps": station["n"] if station else 1,
            "standby_pumps": 1 if settings.standby_pump else 0,
            "pump_ids": ids,
            "flow_per_pump": station["q_pump"] if station else info["max_flow"],
            "levels": levels,
            "starts_per_hour": starts, "starts_limit": limit or None,
            "starts_ok": None if not limit or starts is None else starts <= limit,
            "wet_well_area_factor": station["a"] if station else 1.0,
            "wet_well_area_m2": area,
            "useful_volume_m3": (area * station["differential"]) if area and station["differential"] else None,
            "changed": station is not None,
            "level_search": level_search.get(pump) or [],
            "dead_band_m": info.get("dead_band") or 0.0,
            "level_note": (stations.level_band_warning(pump, network.pumps[pump]["from"], *network.level_range(pump),
                                                       network.min_differential)
                           if limit and getattr(settings, "optimize_levels", True) else None),
        }
    return OptimizerResult(best_inp, final_rpt if os.path.isfile(final_rpt) else best["rpt"],
                           final_out if os.path.isfile(final_out) else best["out"],
                           best["metrics"]["feasible"], len(trials), trials, pumps, list(network.skipped_pumps),
                           dict(best["design"]))
