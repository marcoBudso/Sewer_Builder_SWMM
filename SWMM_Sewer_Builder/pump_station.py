"""Pump stations for the optimiser: duty pumps, start/stop levels, start-ups.

A station is a pump of the base model together with its wet well (the
pump's inlet node). The optimiser may give it a different total capacity,
split that capacity over ``n`` identical duty pumps, change the start and
stop levels and enlarge the wet-well area. A standby pump is only reported:
it never counts towards the capacity.

Start/stop levels. With ``Q`` the flow of one pump [m³/s] and ``Z`` the
allowed start-ups per hour, the useful volume between start and stop is

    V = 900 · Q / Z    [m³]

the classic worst case, reached when the inflow is half the pump flow. The
level difference is ``V / A`` with ``A`` the wet-well area. Duty pumps are
staggered: pump i (from 0) stops at ``stop + i·s`` and starts at
``stop + dh + i·s``, so the first pump handles the low flows and the others
join only at high flows. All levels stay between the lowest stop level and
the highest start level of the wet well.

The module has no QGIS imports. Reading start-ups from the binary output
needs ``swmm-toolkit``; without it the report total is used instead.
"""

from __future__ import annotations

import math
import re

# Flow units of the INP -> m³/s.
FLOW_TO_CMS = {"CMS": 1.0, "LPS": 0.001, "MLD": 1.0 / 86.4, "CFS": 0.0283168,
               "GPM": 6.30902e-5, "MGD": 0.0438126}
LENGTH_TO_M = {"CMS": 1.0, "LPS": 1.0, "MLD": 1.0, "CFS": 0.3048, "GPM": 0.3048, "MGD": 0.3048}
STAGGER_M = 0.10          # level step between successive duty pumps
FREEBOARD_M = 0.30        # below the wet-well top when no inlet sewer is found
DIFFERENTIAL_FACTORS = (1.0, 1.25, 1.5, 2.0, 3.0)
AREA_FACTORS = (1.0, 1.5, 2.0, 3.0, 4.0, 6.0)
# Start/stop differentials tried by the level search (times the smallest one).
LEVEL_FACTORS = (1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0)
# SWMM 5.2 default MIN_SURFAREA (12.566 ft²) for a junction used as wet well.
DEFAULT_JUNCTION_AREA_M2 = 1.167


def _float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class WetWell:
    """Geometry of a pump inlet node, read from the base INP."""

    def __init__(self, doc, node, flow_units):
        self.node = node
        self.storage_row = None
        self.storage_tokens = None
        self.max_depth = None
        self.curve = None
        self.curve_rows = []
        self.curve_shared = False
        self.functional = None
        length = LENGTH_TO_M.get(flow_units, 1.0)
        for index, tokens, comment in doc.rows("STORAGE"):
            if tokens[0] == node and len(tokens) >= 6:
                self.storage_row, self.storage_tokens, self.storage_comment = index, tokens, comment
                self.max_depth = _float(tokens[2], 0.0) * length
                shape = tokens[4].upper()
                if shape == "TABULAR":
                    self.curve = tokens[5]
                    self.curve_shared = sum(1 for _i, t, _c in doc.rows("STORAGE")
                                            if len(t) >= 6 and t[4].upper() == "TABULAR" and t[5] == self.curve) > 1
                    self.curve_rows = [(i, t, c) for i, t, c in doc.rows("CURVES")
                                       if t[0] == self.curve and len(t) >= 3]
                elif shape == "FUNCTIONAL" and len(tokens) >= 8:
                    self.functional = tuple(_float(v, 0.0) for v in tokens[5:8])
        if self.storage_row is None:
            for _i, tokens, _c in doc.rows("JUNCTIONS"):
                if tokens[0] == node and len(tokens) >= 3:
                    self.max_depth = _float(tokens[2], 0.0) * length
        options = {t[0].upper(): t[1] for _i, t, _c in doc.rows("OPTIONS") if len(t) >= 2}
        junction_area = _float(options.get("MIN_SURFAREA"), None)
        self.junction_area = (junction_area * length * length if junction_area
                              else DEFAULT_JUNCTION_AREA_M2)
        # Highest start level: the lowest sewer entering the wet well.
        offsets = []
        by_elevation = options.get("LINK_OFFSETS", "DEPTH").upper() == "ELEVATION"
        invert = None
        for section in ("JUNCTIONS", "STORAGE"):
            for _i, tokens, _c in doc.rows(section):
                if tokens[0] == node:
                    invert = _float(tokens[1], 0.0)
        for _i, tokens, _c in doc.rows("CONDUITS"):
            if len(tokens) >= 7 and tokens[2] == node:
                offset = _float(tokens[6], None)
                if offset is None or offset == "*":
                    continue
                if by_elevation and invert is not None:
                    offset -= invert
                offsets.append(offset * length)
        self.inlet_level = min(offsets) if offsets else None

    @property
    def can_grow(self):
        return self.storage_row is not None and (bool(self.curve_rows) or self.functional is not None)

    def area(self, depth, factor=1.0):
        """Plan area [m²] at ``depth``."""
        if self.curve_rows:
            points = sorted((_float(t[-2], 0.0), _float(t[-1], 0.0)) for _i, t, _c in self.curve_rows)
            if depth <= points[0][0]:
                area = points[0][1]
            elif depth >= points[-1][0]:
                area = points[-1][1]
            else:
                area = points[-1][1]
                for (d0, a0), (d1, a1) in zip(points, points[1:]):
                    if d0 <= depth <= d1:
                        area = a0 + (a1 - a0) * (depth - d0) / max(d1 - d0, 1e-9)
                        break
            return max(area, 1e-3) * factor
        if self.functional is not None:
            a, b, c = self.functional
            return max(a * max(depth, 0.0) ** b + c, 1e-3) * factor
        return self.junction_area

    def highest_start(self, override=0.0):
        if override and override > 0:
            return override
        if self.inlet_level is not None and self.inlet_level > 0.2:
            return self.inlet_level
        if self.max_depth:
            return max(self.max_depth - FREEBOARD_M, 0.2)
        return None


def staggered_levels(stop, differential, n):
    """(start, stop) of each duty pump, first pump first."""
    return [(stop + differential + i * STAGGER_M, stop + i * STAGGER_M) for i in range(n)]


def plan_levels(q_pump_cms, n, starts_per_hour, area, lowest_stop, highest_start, k=1.0, min_differential=0.0):
    """Start/stop levels of ``n`` duty pumps from V = 900·Q/Z.

    The start/stop differential is the one of V = 900·Q/Z, at least
    ``min_differential`` [m] (in a large wet well the rule alone gives a few
    centimetres and the pump starts and stops all the time), times ``k``.

    Returns ``(levels, fits, differential)``: ``fits`` is False when the
    differential had to be cut to keep the last start below ``highest_start``.
    """
    differential = k * max(900.0 * q_pump_cms / starts_per_hour / area, float(min_differential or 0.0))
    room = highest_start - lowest_stop - (n - 1) * STAGGER_M
    fits = differential <= room + 1e-9
    if not fits:
        differential = max(room, 0.05)
    return staggered_levels(lowest_stop, differential, n), fits, differential


def first_guess_pumps(q_total_cms, max_pumps, starts_per_hour, area, lowest_stop, highest_start,
                      min_differential=0.0):
    """Fewest duty pumps whose levels from V = 900·Q/Z fit in the wet well."""
    for n in range(1, max(1, max_pumps) + 1):
        _levels, fits, _dh = plan_levels(q_total_cms / n, n, starts_per_hour, area, lowest_stop, highest_start,
                                         min_differential=min_differential)
        if fits:
            return n
    return max(1, max_pumps)


def report_startups(rpt_path):
    """Pump -> number of start-ups from the RPT Pumping Summary."""
    with open(rpt_path, "r", encoding="utf-8", errors="ignore") as handle:
        text = handle.read()
    match = re.search(r"Pumping Summary", text)
    if not match:
        return {}
    result = {}
    for line in text[match.end():].splitlines()[1:]:
        stripped = line.strip()
        if stripped.startswith("*") and result:
            break
        parts = stripped.split()
        if len(parts) >= 3 and _float(parts[1]) is not None and _float(parts[2]) is not None:
            if re.fullmatch(r"\d+", parts[2]):
                result[parts[0]] = int(parts[2])
    return result


def hourly_startups(out_path, pump_ids):
    """Pump -> highest number of start-ups in any 60-minute window, from the
    reported flow series of the binary output. Empty dict if unreadable."""
    try:
        from swmm.toolkit import output, shared_enum
    except ImportError:
        return {}
    handle = output.init()
    result = {}
    try:
        output.open(handle, out_path)
        count = output.get_times(handle, shared_enum.Time.NUM_PERIODS)
        step = output.get_times(handle, shared_enum.Time.REPORT_STEP)
        links = output.get_proj_size(handle)[2]
        names = {output.get_elem_name(handle, shared_enum.ElementType.LINK, i): i for i in range(links)}
        wanted = {pump: names[pump] for pump in pump_ids if pump in names}
        for pump, index in wanted.items():
            flows = output.get_link_series(handle, index, shared_enum.LinkAttribute.FLOW_RATE, 0, count - 1)
            starts = [i * step for i, q in enumerate(flows)
                      if abs(q) > 1e-6 and (i == 0 or abs(flows[i - 1]) <= 1e-6)]
            best, first = 0, 0
            for last, time in enumerate(starts):
                while time - starts[first] >= 3600:
                    first += 1
                best = max(best, last - first + 1)
            result[pump] = (best, len(starts))
    except Exception:
        return {}
    finally:
        try:
            output.close(handle)
        except Exception:
            pass
    return result


def startups_per_hour(rpt_path, out_path, pump_ids):
    """Pump -> highest start-ups in any hour.

    The reported series may miss very short stops, so the window count is
    scaled up by the ratio of the report total to the starts seen in the
    series. Without a readable output the report total is used (it is an
    upper bound of any hourly count).
    """
    totals = report_startups(rpt_path)
    windows = hourly_startups(out_path, pump_ids) if out_path else {}
    result = {}
    for pump in pump_ids:
        total = totals.get(pump)
        if pump in windows:
            best, seen = windows[pump]
            if total is not None and seen and total > seen:
                best = math.ceil(best * total / seen)
            result[pump] = best if total is None else min(best, total)
        elif total is not None:
            result[pump] = total
    return result


_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?$")


def _curve_points(doc):
    types, points = {}, {}
    for _i, tokens, _c in doc.rows("CURVES"):
        if len(tokens) >= 4 and not _NUMBER_RE.match(tokens[1]):
            types[tokens[0]] = tokens[1].upper()
            values = tokens[2:4]
        elif len(tokens) >= 3:
            values = tokens[1:3]
        else:
            continue
        x, y = _float(values[0]), _float(values[1])
        if x is not None and y is not None:
            points.setdefault(tokens[0], []).append((x, y))
    return types, points


def _dead_band(kind, points):
    """Depth [m] up to which a PUMP2/PUMP4 curve delivers no flow (None for
    other curves or a curve with no flow at all)."""
    if kind not in ("PUMP2", "PUMP4"):
        return None
    curve = sorted(points or [])
    first = next((x for x, y in curve if y > 0), None)
    if first is None:
        return None
    if kind == "PUMP2":
        # Stepwise: the flow of a point applies up to its depth, so the
        # first flow starts at the depth of the point before it.
        before = [x for x, _y in curve if x < first]
        return before[-1] if before else 0.0
    # PUMP4: linear from the last zero point.
    zeros = [x for x, y in curve if y <= 0 and x < first]
    return zeros[-1] if zeros else 0.0


def pump_dead_band(doc, pump):
    """Depth [m] in the wet well below which ``pump`` delivers nothing."""
    types, points = _curve_points(doc)
    for _i, tokens, _c in doc.rows("PUMPS"):
        if len(tokens) >= 4 and tokens[0] == pump:
            return _dead_band(types.get(tokens[3]), points.get(tokens[3])) or 0.0
    return 0.0


def level_band_warning(pump, well, lowest, highest, min_differential):
    """Warning when the room between the lowest stop level and the highest
    start level (the lowest sewer entering the wet well) is smaller than the
    minimum start/stop differential: the levels cannot be optimized."""
    if highest is None or not min_differential or highest - lowest >= min_differential - 1e-6:
        return None
    return ("Pump {}: only {:.2f} m between its lowest stop level {:.2f} m and the lowest sewer entering wet well "
            "{} ({:.2f} m), less than the minimum start/stop differential {:.2f} m: the start/stop levels are not "
            "optimized. Lower the stop level (and the curve's first flow) or let the sewers enter the wet well "
            "higher.".format(pump, max(highest - lowest, 0.0), lowest, well, highest, min_differential))


def level_band_warnings(doc, min_differential, pumps=None):
    """level_band_warning for every pump of ``doc`` (only ``pumps`` when given)."""
    types, points = _curve_points(doc)
    units = {t[0].upper(): t[1].upper() for _i, t, _c in doc.rows("OPTIONS") if len(t) >= 2}.get("FLOW_UNITS", "LPS")
    length = LENGTH_TO_M.get(units, 1.0)
    warnings = []
    for _i, tokens, _c in doc.rows("PUMPS"):
        if len(tokens) < 4 or (pumps is not None and tokens[0] not in pumps):
            continue
        shutoff = _float(tokens[6]) if len(tokens) > 6 else None
        dead = _dead_band(types.get(tokens[3]), points.get(tokens[3])) or 0.0
        lowest = max((shutoff or 0.0) * length, dead * length)
        well = WetWell(doc, tokens[1], units)
        text = level_band_warning(tokens[0], tokens[1], lowest, well.highest_start(), min_differential)
        if text:
            warnings.append(text)
    return warnings


def dead_band_warnings(doc):
    """Warnings for pumps whose depth curve (PUMP2/PUMP4: flow against the
    depth in the wet well) delivers no flow up to a depth above the pump's
    start level: the pump is "on" but does not pump, the wet well never
    drops below that depth and the sewers entering below it stay
    submerged, which makes them slosh after every rain."""
    types, points = _curve_points(doc)
    warnings = []
    for _i, tokens, _c in doc.rows("PUMPS"):
        if len(tokens) < 4:
            continue
        first = _dead_band(types.get(tokens[3]), points.get(tokens[3]))
        if first is None:
            continue
        start = _float(tokens[5]) if len(tokens) > 5 else None
        level = start if start is not None and start > 0 else 0.0
        if first > level + 0.05:
            warnings.append(
                "Pump {}: its curve {} delivers no flow up to {:.2f} m of depth in wet well {}, above its start level "
                "{:.2f} m: the wet well never drops below {:.2f} m and the sewers entering it lower stay "
                "submerged (they slosh). Give the curve a flow from the stop level, or raise the start/stop "
                "levels.".format(tokens[0], tokens[3], first, tokens[1], level, first))
    return warnings


# Routing steps [s] tried for wet wells, and the shortest one allowed.
ROUTING_STEPS_S = (60, 30, 20, 15, 10, 5, 2, 1)
MIN_ROUTING_STEP_S = 1


def wet_well_routing_step(doc):
    """(routing step [s], {wet well: details}) short enough for every pump
    station of ``doc``: in one step the whole station (every pump leaving
    the wet well, at the largest flow of its curve) moves the level by no
    more than the smallest level gap of the station (start - stop of a pump,
    or between the start or stop levels of two pumps). A longer step lets
    the level jump past a start level, so a second pump starts for nothing
    and the well is drained below its stop levels (pumps cycling far more
    than they would). None when no wet well limits the step."""
    options = {t[0].upper(): t[1].upper() for _i, t, _c in doc.rows("OPTIONS") if len(t) >= 2}
    units = options.get("FLOW_UNITS", "CFS")
    to_cms = FLOW_TO_CMS.get(units, 0.001)
    length = LENGTH_TO_M.get(units, 1.0)
    _types, points = _curve_points(doc)
    wells = {}
    for _i, tokens, _c in doc.rows("PUMPS"):
        if len(tokens) < 4 or tokens[3] == "*":
            continue
        flows = [y for _x, y in points.get(tokens[3]) or []]
        if not flows or max(flows) <= 0:
            continue
        start = _float(tokens[5]) if len(tokens) > 5 else None
        stop = _float(tokens[6]) if len(tokens) > 6 else None
        wells.setdefault(tokens[1], []).append((tokens[0], max(flows) * to_cms,
                                                None if start is None else start * length,
                                                None if stop is None else stop * length))
    needed, details = None, {}
    for node, pumps in wells.items():
        gaps = []
        for _p, _q, start, stop in pumps:
            if start is not None and stop is not None and start - stop > 1e-6:
                gaps.append(start - stop)
        for column in (2, 3):
            levels = sorted({round(p[column], 4) for p in pumps if p[column] is not None and p[column] > 0})
            gaps.extend(b - a for a, b in zip(levels, levels[1:]) if b - a > 1e-6)
        if not gaps:
            continue
        gap = min(gaps)
        well = WetWell(doc, node, units)
        levels = [lv for p in pumps for lv in (p[2], p[3]) if lv is not None]
        lo, hi = (min(levels), max(levels)) if levels else (0.0, well.max_depth or 1.0)
        area = min(well.area(lo + (hi - lo) * i / 4.0) for i in range(5))
        flow = sum(q for _p, q, _a, _b in pumps)
        limit = area * gap / flow
        step = next((s for s in ROUTING_STEPS_S if s <= limit + 1e-9), MIN_ROUTING_STEP_S)
        details[node] = {"area_m2": area, "gap_m": gap, "flow_cms": flow, "step_s": step,
                         "pumps": [p[0] for p in pumps]}
        needed = step if needed is None else min(needed, step)
    return needed, details
