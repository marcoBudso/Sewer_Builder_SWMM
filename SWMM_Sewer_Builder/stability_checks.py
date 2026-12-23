"""Checks for unstable (sloshing) flows in a SWMM model (pure Python).

Two causes are looked for:

* Conduits that get smaller downstream (``diameter_reductions``): a large
  pipe that empties into a smaller one is backed up by it, holds water like
  a storage and, with the partial inertial damping that SWMM uses by
  default, the water swings back and forth between the branches that meet
  above the bottleneck.  The flows then oscillate by hundreds of L/s while
  the continuity error of the run stays small, so nothing else flags it.
* Oscillating flows in the results (``flow_oscillations``), read from the
  binary output: for every conduit the sum of the swings of its flow (each
  turn up-down-up, counted with the smaller of the two steps) divided by its
  peak flow.  A smooth hydrograph scores about 0; the sloshing network of a
  2.0 m pipe draining through a 0.5 m pipe scores above 30.

SWMM's own "Flow Instability Index" counts how often a flow turns, not by how
much, so it can stay low (5-12 %) while the flow swings between +1000 and
-500 L/s; the swing measure above does not miss it.
"""

import os
import re

# Swing ratio (sum of the flow swings / peak flow) of a conduit above which
# the user is warned (optimizer.STABLE_OSCILLATION_RATIO repeats the run).
OSCILLATION_WARNING = 3.0
# Conduits whose peak flow is below this share of the largest peak in the
# network are not judged (a few L/s of noise in an almost empty pipe).
MIN_PEAK_SHARE = 0.02
# A smaller conduit below a larger one is reported when its full-flow
# capacity is below this share of the larger one's (half: a clear bottleneck,
# not the usual step to a steeper, smaller pipe).
CAPACITY_SHARE = 0.5
# SWMM flow instability index [%] reported as a warning.
INSTABILITY_WARNING = 10.0

_LINK_SECTIONS = ("CONDUITS", "PUMPS", "ORIFICES", "WEIRS", "OUTLETS")


def _sections(text):
    """{SECTION: [tokens, ...]} of the data rows of an INP text."""
    sections, current = {}, None
    for raw in text.splitlines():
        match = re.match(r"^\s*\[([^]]+)\]", raw)
        if match:
            current = sections.setdefault(match.group(1).strip().upper(), [])
            continue
        if current is None:
            continue
        data = raw.split(";", 1)[0].split()
        if data:
            current.append(data)
    return sections


def _float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _read(inp):
    """INP text from a path or a text."""
    if "\n" in inp or not os.path.isfile(inp):
        return inp
    with open(inp, "r", encoding="utf-8", errors="ignore") as handle:
        return handle.read()


def _full_flow(diameter, slope, roughness):
    """Manning full-flow capacity [m3/s] of a circular pipe (None without a
    positive slope and roughness)."""
    if not diameter or not slope or slope <= 0 or not roughness or roughness <= 0:
        return None
    area = 3.141592653589793 * diameter ** 2 / 4.0
    return area * (diameter / 4.0) ** (2.0 / 3.0) * slope ** 0.5 / roughness


def diameter_reductions(inp, tolerance_m=0.001, capacity_share=CAPACITY_SHARE):
    """Circular conduits smaller than a circular conduit that ends in their
    upstream node and, where both slopes are known, with a full-flow capacity
    below ``capacity_share`` of that conduit's (a smaller but steeper pipe
    that carries the same flow is not a bottleneck); largest reduction first:
    [{"link", "diameter_m", "upstream": [(link, diameter_m), ...], "ratio",
    "capacity_ratio"}] (``ratio`` = diameter / largest upstream diameter,
    ``capacity_ratio`` = full-flow capacity / largest upstream one, or None)."""
    text = _read(inp)
    sections = _sections(text)
    elevation_offsets = any(t[0].upper() == "LINK_OFFSETS" and len(t) > 1 and t[1].upper() == "ELEVATION"
                            for t in sections.get("OPTIONS", []))
    invert = {}
    for name in ("JUNCTIONS", "OUTFALLS", "STORAGE", "DIVIDERS"):
        for t in sections.get(name, []):
            if len(t) >= 2 and _float(t[1]) is not None:
                invert[t[0]] = _float(t[1])
    ends, slope, roughness = {}, {}, {}
    for t in sections.get("CONDUITS", []):
        if len(t) < 3:
            continue
        ends[t[0]] = (t[1], t[2])
        length, n = (_float(t[3]) if len(t) > 3 else None), (_float(t[4]) if len(t) > 4 else None)
        offsets = [(_float(t[5], 0.0) if len(t) > 5 else 0.0), (_float(t[6], 0.0) if len(t) > 6 else 0.0)]
        if t[1] in invert and t[2] in invert and length and length > 0:
            if elevation_offsets:
                z_up, z_down = offsets[0] or invert[t[1]], offsets[1] or invert[t[2]]
            else:
                z_up, z_down = invert[t[1]] + offsets[0], invert[t[2]] + offsets[1]
            slope[t[0]] = (z_up - z_down) / length
        roughness[t[0]] = n
    diameter = {}
    for t in sections.get("XSECTIONS", []):
        if len(t) >= 3 and t[0] in ends and t[1].upper() == "CIRCULAR":
            value = _float(t[2])
            if value and value > 0:
                diameter[t[0]] = value
    capacity = {link: _full_flow(d, slope.get(link), roughness.get(link)) for link, d in diameter.items()}
    into = {}
    for link, (_up, down) in ends.items():
        if link in diameter:
            into.setdefault(down, []).append(link)
    found = []
    for link, (up, _down) in ends.items():
        if link not in diameter:
            continue
        bigger = sorted(((u, diameter[u]) for u in into.get(up, []) if diameter[u] > diameter[link] + tolerance_m),
                        key=lambda item: -item[1])
        if not bigger:
            continue
        upstream_capacity = max((capacity[u] for u, _d in bigger if capacity.get(u)), default=None)
        ratio = None
        if capacity.get(link) and upstream_capacity:
            ratio = capacity[link] / upstream_capacity
            if ratio >= capacity_share:
                continue
        found.append({"link": link, "diameter_m": diameter[link], "upstream": bigger,
                      "ratio": diameter[link] / bigger[0][1], "capacity_ratio": ratio})
    return sorted(found, key=lambda item: (item["ratio"], item["link"]))


def judged_conduits(inp):
    """Conduits whose flow should be smooth: every conduit that is not below
    a pump (a cycling pump turns the flow on and off on purpose)."""
    sections = _sections(_read(inp))
    conduits = {t[0] for t in sections.get("CONDUITS", []) if len(t) >= 3}
    out_of = {}
    for name in _LINK_SECTIONS:
        for t in sections.get(name, []):
            if len(t) >= 3:
                out_of.setdefault(t[1], []).append((t[0], t[2]))
    below = set()
    stack = [t[2] for t in sections.get("PUMPS", []) if len(t) >= 3]
    seen = set()
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        for link, down in out_of.get(node, []):
            below.add(link)
            stack.append(down)
    return conduits - below


def swing_ratio(values):
    """Sum of the swings of a series (each turn counted with the smaller of
    its two steps) divided by the peak of its absolute value."""
    values = [v for v in values if v == v and abs(v) != float("inf")]
    peak = max((abs(v) for v in values), default=0.0)
    if peak <= 0.0 or len(values) < 3:
        return 0.0
    total = 0.0
    for a, b, c in zip(values, values[1:], values[2:]):
        first, second = b - a, c - b
        if first * second < 0:
            total += min(abs(first), abs(second))
    return total / peak


def flow_oscillations(out_path, links=None, min_ratio=0.0):
    """{link: swing ratio} of the links of a SWMM binary output (only
    ``links`` when given, compared case-insensitively), at least
    ``min_ratio``. Links with a peak below MIN_PEAK_SHARE of the largest peak
    are left out. Empty when the file cannot be read."""
    try:
        from swmm.toolkit import output, shared_enum
    except ImportError:
        return {}
    wanted = None if links is None else {str(link).casefold() for link in links}
    handle = output.init()
    series = {}
    try:
        try:
            output.open(handle, str(out_path))
        except Exception:
            return {}
        count = output.get_times(handle, shared_enum.Time.NUM_PERIODS)
        if count < 3:
            return {}
        n_link = output.get_proj_size(handle)[shared_enum.ElementType.LINK.value]
        for index in range(n_link):
            name = output.get_elem_name(handle, shared_enum.ElementType.LINK, index)
            if wanted is not None and name.casefold() not in wanted:
                continue
            series[name] = list(output.get_link_series(
                handle, index, shared_enum.LinkAttribute.FLOW_RATE, 0, count - 1))
    finally:
        try:
            output.close(handle)
        except Exception:
            pass
    peaks = {name: max((abs(v) for v in values if v == v), default=0.0) for name, values in series.items()}
    largest = max(peaks.values(), default=0.0)
    found = {}
    for name, values in series.items():
        if largest <= 0.0 or peaks[name] < MIN_PEAK_SHARE * largest:
            continue
        ratio = swing_ratio(values)
        if ratio >= min_ratio:
            found[name] = round(ratio, 2)
    return found


def downstream_bottlenecks(inp, links, reductions=None):
    """Diameter reductions (see diameter_reductions) that back up ``links``:
    the ones fed directly by one of them, otherwise every one at or below."""
    text = _read(inp)
    sections = _sections(text)
    reductions = diameter_reductions(text) if reductions is None else reductions
    out_of, ends = {}, {}
    for name in _LINK_SECTIONS:
        for t in sections.get(name, []):
            if len(t) >= 3:
                out_of.setdefault(t[1], []).append(t[0])
                ends[t[0]] = (t[1], t[2])
    reached, stack = set(), [link for link in links if link in ends]
    while stack:
        link = stack.pop()
        if link in reached:
            continue
        reached.add(link)
        stack.extend(out_of.get(ends[link][1], []))
    direct = [r for r in reductions if any(u in set(links) for u, _d in r["upstream"])]
    return direct or [r for r in reductions if r["link"] in reached or any(u in reached for u, _d in r["upstream"])]


def _describe_reduction(item):
    return "{} (D {:.2f} m) receives {}".format(
        item["link"], item["diameter_m"],
        ", ".join("{} (D {:.2f} m)".format(link, d) for link, d in item["upstream"]))


def reduction_warning(inp, limit=6):
    """Warning text listing the conduits that get smaller downstream, or None."""
    found = diameter_reductions(inp)
    if not found:
        return None
    shown = "; ".join(_describe_reduction(item) for item in found[:limit])
    more = len(found) - limit
    return ("{} conduit(s) much smaller than a conduit that flows into them (less than half of its "
            "full-flow capacity): {}{}. A large pipe that drains into a much smaller one is backed up, holds water like a storage and can slosh (oscillating flows). "
            "Check the diameters or size the conduits.".format(
                len(found), shown, " and {} more".format(more) if more > 0 else ""))


def stability_warnings(inp_path, rpt_path=None, out_path=None):
    """Warnings after a run: oscillating conduit flows (swing ratio at least
    OSCILLATION_WARNING), SWMM flow instability indexes of at least
    INSTABILITY_WARNING %, and the bottlenecks below them."""
    text = _read(inp_path)
    judged = judged_conduits(text)
    warnings, unstable = [], set()
    if out_path:
        swings = {k: v for k, v in flow_oscillations(out_path, judged).items() if v >= OSCILLATION_WARNING}
        if swings:
            unstable |= set(swings)
            top = sorted(swings.items(), key=lambda kv: -kv[1])[:6]
            warnings.append(
                "Oscillating flows in {} conduit(s): {} (sum of the flow swings / peak flow; a smooth "
                "hydrograph is about 0). The results of these conduits are not reliable.".format(
                    len(swings), ", ".join("{} {:.1f}".format(k, v) for k, v in top)))
    if rpt_path:
        from .optimizer import flow_instability

        try:
            index = {k: v for k, v in flow_instability(rpt_path, {c.casefold() for c in judged}).items()
                     if v >= INSTABILITY_WARNING}
        except OSError:
            index = {}
        if index:
            unstable |= set(index)
            warnings.append("SWMM flow instability index of at least {:g} %: {}.".format(
                INSTABILITY_WARNING, ", ".join("{} {:g} %".format(k, v) for k, v in
                                               sorted(index.items(), key=lambda kv: -kv[1]))))
    if unstable:
        damped = re.search(r"^\s*INERTIAL_DAMPING\s+FULL", text, re.M | re.I) is not None
        causes = downstream_bottlenecks(text, unstable)
        advice = []
        if causes:
            advice.append("Likely cause: conduits much smaller than the ones flowing into them - " +
                          "; ".join(_describe_reduction(item) for item in causes[:4]) +
                          ". Enlarge them (or run the conduit sizing).")
        if not damped:
            advice.append("Full inertial damping (INERTIAL_DAMPING FULL) usually removes the sloshing.")
        if advice:
            warnings.append(" ".join(advice))
    return warnings
