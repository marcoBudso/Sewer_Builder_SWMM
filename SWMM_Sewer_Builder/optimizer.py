"""SWMM network optimisation: the single optimiser used by the plugin.

Only circular conduit diameters are changed, choosing sizes from the user's
catalogue. Every alternative is a complete SWMM run of the whole network.

The search has two phases:

1. Grow. All critical conduits (filling above the limit, or leaving a flooded
   node) are moved up one catalogue size together and the network is
   simulated again, until the thresholds are met. Moving whole groups at once
   reaches a solution in few runs even when many conduits are far too small.
2. Trim. Starting from the best configuration found, every enlarged conduit
   is moved back down one size at a time, largest saving first. A reduction is
   kept only if the network still meets the thresholds (or, when they cannot
   be met, if the hydraulic score does not get worse). This removes the
   oversizing that phase 1 introduces downstream of the real bottlenecks.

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



class _Network:
    """Circular conduits of the base model and how to rebuild an INP."""

    def __init__(self, base):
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

    def document(self, diameters):
        doc = self.base.clone()
        for index, tokens, comment in self.base.rows("XSECTIONS"):
            link = tokens[0] if tokens else None
            if link in diameters and abs(diameters[link] - self.original[link]) > 1e-9:
                new_tokens = list(tokens)
                new_tokens[2] = "{:.3f}".format(diameters[link])
                doc.set_tokens("XSECTIONS", index, new_tokens, comment)
        return doc

    def added_volume(self, diameters):
        """Extra pipe volume [m3] compared with the base model."""
        return sum(
            self.length.get(link, 0.0) * math.pi / 4.0 * max(0.0, d ** 2 - self.original[link] ** 2)
            for link, d in diameters.items())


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


def optimize(base_inp, initial_rpt, output_dir, settings, run_solver, progress=None):
    """Optimise circular conduit diameters. ``run_solver(inp, rpt, out)`` runs SWMM."""
    if settings.max_simulations < 1:
        raise ValueError("Configure at least one simulation.")
    sizes = sorted(set(float(d) for d in settings.diameters_m))
    if not sizes:
        raise ValueError("Enter at least one available diameter.")
    os.makedirs(output_dir, exist_ok=True)
    base = InpDocument.read(base_inp)
    network = _Network(base)
    if not network.original:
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

    trials = []
    seen = {}

    def key(diameters):
        return tuple(sorted((link, round(d, 6)) for link, d in diameters.items()))

    def rank(state):
        metrics = state["metrics"]
        return (0 if metrics["feasible"] else 1, metrics["score"], state["volume"])

    def evaluate(diameters, action):
        k = key(diameters)
        if k in seen:
            return seen[k]
        if len(trials) >= settings.max_simulations:
            return None
        number = len(trials) + 1
        stem = "trial_{:03d}".format(number)
        paths = [os.path.join(output_dir, stem + ext) for ext in (".inp", ".rpt", ".out")]
        network.document(diameters).write(paths[0])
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
        state = {"diameters": dict(diameters), "metrics": metrics, "volume": network.added_volume(diameters),
                 "trial": trial, "rpt": paths[1], "out": paths[2]}
        seen[k] = state
        if progress:
            progress(number, action, metrics)
        return state

    start = {"diameters": dict(network.original), "metrics": initial, "volume": 0.0,
             "trial": None, "rpt": initial_rpt, "out": ""}
    seen[key(start["diameters"])] = start
    best = start

    # Phase 1: grow critical conduits together until the thresholds are met.
    current = start
    stall = 0
    while not best["metrics"]["feasible"] and len(trials) < settings.max_simulations:
        upgrades = []
        diameters = dict(current["diameters"])
        for link in critical_conduits(network, current["metrics"]):
            bigger = _next_size(sizes, diameters[link])
            if bigger is not None:
                upgrades.append((link, diameters[link], bigger))
                diameters[link] = bigger
        if not upgrades:
            break
        action = "Enlarge: " + ", ".join("{} {:.3f}->{:.3f} m".format(*u) for u in upgrades)
        state = evaluate(diameters, action)
        if state is None:
            break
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

    # Phase 2: shrink enlarged conduits back while the result stays as good.
    current = best
    improved = True
    while improved and len(trials) < settings.max_simulations:
        improved = False
        enlarged = [
            link for link, d in current["diameters"].items()
            if d > network.original[link] + 1e-9
        ]
        enlarged.sort(key=lambda link: -network.length.get(link, 0.0) * (
            current["diameters"][link] ** 2 - (_previous_size(sizes, current["diameters"][link], network.original[link]) or 0.0) ** 2))
        for link in enlarged:
            smaller = _previous_size(sizes, current["diameters"][link], network.original[link])
            if smaller is None:
                continue
            diameters = dict(current["diameters"])
            diameters[link] = smaller
            state = evaluate(diameters, "Reduce: {} {:.3f}->{:.3f} m".format(link, current["diameters"][link], smaller))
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
                    state["trial"].reason = state["trial"].reason or "Smaller pipe, result not worse"
                current = state
                improved = True
            elif not state["trial"].reason:
                state["trial"].reason = "Reduction would worsen the result"
    best = current

    best_inp = os.path.join(output_dir, "modello_swmm_ottimizzato.inp")
    final_rpt = os.path.join(output_dir, "modello_swmm_ottimizzato.rpt")
    final_out = os.path.join(output_dir, "modello_swmm_ottimizzato.out")
    network.document(best["diameters"]).write(best_inp)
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
    return OptimizerResult(best_inp, final_rpt if os.path.isfile(final_rpt) else best["rpt"],
                           final_out if os.path.isfile(final_out) else best["out"],
                           best["metrics"]["feasible"], len(trials), trials)
