"""Storage verification with rectangular storms of several durations.

For every duration D the design storm is the constant-intensity (rectangular)
event taken from the IDF/LSPP curve h = a * D^n (D in hours, h in mm), so
i = h / D: the whole depth falls at the same intensity from the start to the
end of the storm, then the simulation goes on without rain.  Durations are
typed and shown in hours; internally (manifests, run records) they are kept in
whole minutes.  The plugin runs one SWMM simulation per duration and this module
reads back the maximum stored volume of every storage unit, giving the
curve "maximum stored volume vs storm duration" whose peak is the critical
duration of the storage.
"""
import csv
import math
import re
from pathlib import Path

MIN_DURATION_MIN = 5
MAX_DURATION_MIN = 2880
# Storm durations in hours.
DEFAULT_DURATIONS = "0.5, 1, 2, 3, 6, 12, 24"


def hours(duration_min):
    """Duration in minutes as hours text: 90 -> '1.5', 20 -> '0.33'."""
    return f"{round(float(duration_min) / 60.0, 2):g}"


def hours_label(duration_min):
    """'D 1.5 h' style label of a duration in minutes."""
    return f"{hours(duration_min)} h"
MANIFEST = "verification.json"


def tabular_volume(points, depth):
    """Integrate the SWMM depth–area curve up to the specified depth."""
    if not points or depth <= 0:
        return 0
    previous_depth, previous_area = points[0]
    volume = min(depth, previous_depth) * previous_area
    slope = 0
    for level, area in points[1:]:
        if depth <= previous_depth:
            return volume
        top = min(depth, level)
        slope = (area - previous_area) / (level - previous_depth)
        dz = top - previous_depth
        volume += dz * (previous_area + slope * dz / 2)
        if depth <= level:
            return volume
        previous_depth, previous_area = level, area
    # SWMM extrapolates the final positive slope, or extends the last area.
    slope = max(0, slope) if len(points) > 1 else 0
    dz = max(0, depth - previous_depth)
    return volume + dz * (previous_area + slope * dz / 2)


def parse_durations(text):
    """Return the sorted, de-duplicated storm durations typed by the user.

    The user types hours (``0.5, 1, 2, 6, 24``); the result is in whole
    minutes, rounded to the nearest minute.  Accepts commas or spaces as
    separators, or semicolons with a decimal comma ("0,5; 1; 2").  Raises
    ValueError with a message suitable for the user on any invalid entry.
    """
    text = str(text or "").strip()
    # "0,5; 1; 2" uses a decimal comma, "0.5, 1, 2" a decimal point.
    separators = r"[\s;]+" if ";" in text else r"[\s,]+"
    tokens = [token for token in re.split(separators, text) if token]
    if not tokens:
        raise ValueError("Enter at least one storm duration in hours, e.g. 0.5, 1, 2, 6, 24.")
    durations = set()
    for token in tokens:
        try:
            value = float(token.replace(",", "."))
        except ValueError:
            raise ValueError(f"'{token}' is not a valid storm duration in hours.") from None
        if not math.isfinite(value):
            raise ValueError(f"'{token}' is not a valid storm duration in hours.")
        minutes = int(round(value * 60.0))
        if not MIN_DURATION_MIN <= minutes <= MAX_DURATION_MIN:
            raise ValueError(
                f"Storm duration {token} h is outside the allowed range "
                f"{hours(MIN_DURATION_MIN)}-{hours(MAX_DURATION_MIN)} h.")
        durations.add(minutes)
    return sorted(durations)


def rectangular_storm(a, n, duration_min=None):
    """Total depth [mm] and constant intensity [mm/h] of the rectangular storm.

    Either ``rectangular_storm(a, n, duration_min)`` for the one-segment curve
    h = a·D^n, or ``rectangular_storm(idf, duration_min)`` with an idf.Idf
    (one or two segments)."""
    if hasattr(a, "rectangular"):
        return a.rectangular(n if duration_min is None else duration_min)
    duration_h = max(float(duration_min) / 60.0, 1e-9)
    depth = float(a) * duration_h ** float(n)
    return depth, depth / duration_h


# ------------------------------------------------------------- emptying --

DEFAULT_EMPTYING_LIMIT_H = 48.0
EMPTY_FRACTION = 0.05      # empty: back within 5 % of the stored volume


def emptying_window_hours(limit_h):
    """Hours to simulate after the rain to see whether a storage empties
    within ``limit_h``: the limit plus a margin (at least 2 h)."""
    limit_h = float(limit_h or 0.0)
    if limit_h <= 0:
        return 0.0
    return limit_h + max(2.0, 0.25 * limit_h)


def emptying_time(volumes, step_s, rain_end_s=None, outflow=None):
    """Emptying of a storage from its volume series [m³] (one value per report
    step, the first at ``step_s``).

    The storage is empty when its volume is back within 5 % of the stored
    volume above the base: the volume before the storm or, when the storage
    keeps a volume that no outlet drains (outlet above the bottom, pumps
    stopped at their stop level: no outflow and a flat volume in the last
    hour), that residual volume.  The time is counted from the end of the
    rain (from the volume peak when ``rain_end_s`` is None).

    Returns {"emptying_h": hours or None if the storage is still not empty at
    the end of the run, "emptied": bool, "residual_m3", "after_rain_h": hours
    simulated after the rain}."""
    count = len(volumes)
    if not count:
        return {"emptying_h": None, "emptied": False, "residual_m3": 0.0, "after_rain_h": 0.0}
    peak = max(range(count), key=lambda i: volumes[i])
    start = min(volumes[:peak + 1])
    base = start
    tail = max(2, int(3600 // max(step_s, 1)))
    if count > tail and outflow is not None:
        last = volumes[-tail:]
        stuck = max(outflow[-tail:], default=0.0) <= 0.01 and max(last) - min(last) <= 0.001 * volumes[peak]
        if stuck and volumes[-1] > start:
            base = volumes[-1]
    residual = base - start
    origin = rain_end_s if rain_end_s is not None else (peak + 1) * step_s
    after_rain_h = max(0.0, (count * step_s - origin) / 3600.0)
    stored = volumes[peak] - base
    if stored <= 0.05:
        return {"emptying_h": 0.0, "emptied": True, "residual_m3": residual, "after_rain_h": after_rain_h}
    threshold = base + EMPTY_FRACTION * stored
    for i in range(peak, count):
        if volumes[i] <= threshold:
            return {"emptying_h": max(0.0, ((i + 1) * step_s - origin) / 3600.0), "emptied": True,
                    "residual_m3": residual, "after_rain_h": after_rain_h}
    return {"emptying_h": None, "emptied": False, "residual_m3": residual, "after_rain_h": after_rain_h}


def slowest_emptying(runs, storage_id):
    """(values, duration_min) of the storm after which ``storage_id`` takes
    the longest to empty (a storage never emptied counts as the slowest)."""
    best = (None, None, -1.0)
    for run in runs:
        values = (run.get("storages") or {}).get(storage_id)
        if not values or "emptied" not in values:
            continue
        key = float("inf") if not values["emptied"] else values.get("emptying_h") or 0.0
        if best[0] is None or key > best[2]:
            best = (values, run["duration_min"], key)
    return best[:2]


def emptying_warnings(storage_id, values, duration_min, limit_h):
    """English warnings (translated in the reports) on the emptying time."""
    if not values or not limit_h or "emptied" not in values:
        return []
    warnings = []
    if not values["emptied"]:
        warnings.append("Storage {}: not empty {:.1f} h after the end of the rain (D {}), emptying limit {:g} h."
                        .format(storage_id, values["after_rain_h"], hours_label(duration_min), limit_h))
    elif values["emptying_h"] > limit_h:
        warnings.append("Storage {}: emptying time {:.1f} h after the end of the rain (D {}), above the "
                        "limit of {:g} h.".format(storage_id, values["emptying_h"], hours_label(duration_min),
                                                  limit_h))
    if values.get("residual_m3", 0.0) > 0.5:
        warnings.append("Storage {}: {:.1f} m³ stay in the storage below its outlets and never drain."
                        .format(storage_id, values["residual_m3"]))
    return warnings


def rain_end_seconds(document):
    """Seconds from the start of the simulation to the end of the rain: the
    time of the entry that follows the last positive intensity of the rain
    time series (None when the INP has no rain series)."""
    import datetime

    options = {t[0].upper(): t[1] for _i, t, _c in document.rows("OPTIONS") if len(t) >= 2}

    def stamp(date, time):
        for fmt in ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M"):
            try:
                return datetime.datetime.strptime("{} {}".format(date, time), fmt)
            except ValueError:
                continue
        return None

    start = stamp(options.get("START_DATE", ""), options.get("START_TIME", "00:00:00"))
    entries = []
    for _i, t, _c in document.rows("TIMESERIES"):
        if len(t) >= 4 and start is not None:
            when = stamp(t[1], t[2])
            if when is None:
                continue
            seconds = (when - start).total_seconds()
        elif len(t) == 3:
            hh, _sep, mm = t[1].partition(":")
            try:
                seconds = float(hh) * 3600.0 + float(mm or 0) * 60.0
            except ValueError:
                continue
        else:
            continue
        try:
            entries.append((seconds, float(t[-1])))
        except ValueError:
            continue
    entries.sort()
    last = max((i for i, (_s, value) in enumerate(entries) if value > 0), default=None)
    if last is None:
        return None
    return entries[last + 1][0] if last + 1 < len(entries) else entries[last][0]


def extend_after_rain(document, hours_after_rain):
    """Make the run of ``document`` (an InpDocument) last at least
    ``hours_after_rain`` after the end of the rain.  Returns True if the end
    was moved."""
    import datetime

    rain_end = rain_end_seconds(document)
    if rain_end is None or not hours_after_rain:
        return False
    options = {t[0].upper(): t[1] for _i, t, _c in document.rows("OPTIONS") if len(t) >= 2}
    try:
        start = datetime.datetime.strptime("{} {}".format(options["START_DATE"], options.get("START_TIME", "00:00:00")),
                                           "%m/%d/%Y %H:%M:%S")
        end = datetime.datetime.strptime("{} {}".format(options["END_DATE"], options.get("END_TIME", "00:00:00")),
                                         "%m/%d/%Y %H:%M:%S")
    except (KeyError, ValueError):
        return False
    wanted = start + datetime.timedelta(seconds=rain_end + float(hours_after_rain) * 3600.0)
    if wanted <= end:
        return False
    document.set_option("END_DATE", wanted.strftime("%m/%d/%Y"))
    document.set_option("END_TIME", wanted.strftime("%H:%M:%S"))
    return True


def _storage_layout(inp_path):
    from .optimizer import InpDocument

    document = InpDocument.read(inp_path)
    curves = {}
    current = None
    for _, tokens, _ in document.rows("CURVES"):
        if len(tokens) >= 4:
            current = tokens[0].casefold() if tokens[1].upper() == "STORAGE" else None
        if current and tokens[0].casefold() == current and len(tokens) >= 3:
            curves.setdefault(current, []).append(tuple(map(float, tokens[-2:])))
    storages = {}
    for _, tokens, _ in document.rows("STORAGE"):
        points = curves.get(tokens[5].casefold(), ()) if len(tokens) > 5 and tokens[4].upper() == "TABULAR" else ()
        max_depth = float(tokens[2])
        storages[tokens[0]] = {
            "max_depth": max_depth,
            "capacity": tabular_volume(points, max_depth) if points else None,
        }
    ends = {tokens[0].casefold(): (tokens[1].casefold(), tokens[2].casefold())
            for section in ("CONDUITS", "PUMPS", "ORIFICES", "WEIRS", "OUTLETS")
            for _, tokens, _ in document.rows(section)}
    weirs = {tokens[0].casefold() for _, tokens, _ in document.rows("WEIRS")}
    return storages, ends, weirs, rain_end_seconds(document)


def upstream_nodes(ends, storage):
    """Nodes that drain into ``storage`` (casefolded), following links backwards."""
    upstream, todo = set(), [storage]
    while todo:
        node = todo.pop()
        for start, end in ends.values():
            if end == node and start != storage and start not in upstream:
                upstream.add(start)
                todo.append(start)
    return upstream


def bypass_weirs(ends, weirs, storage):
    """Weirs that spill water from upstream of ``storage`` past it."""
    upstream = upstream_nodes(ends, storage)
    return sorted(link for link in weirs if ends[link][0] in upstream
                  and ends[link][1] not in upstream | {storage})


def storage_maxima(inp_path, out_path, rain_end_s=None):
    """Maximum stored volume, depth and outflow of every storage unit.

    Returns {storage_id: {...}} with volumes in m³, depths in m, flows in L/s,
    and the elapsed time [s] of the volume peak.  Values come from the binary
    SWMM output, so they are not rounded like the RPT summary tables.  The
    emptying time (see emptying_time) is counted from ``rain_end_s``.
    """
    from swmm.toolkit import output, shared_enum
    from .flow_direction import FLOW_TO_LPS

    storages, ends, weirs, rain_end = _storage_layout(inp_path)
    if rain_end_s is None:
        rain_end_s = rain_end
    if not storages:
        return {}
    handle = output.init()
    try:
        output.open(handle, str(out_path))
        count = output.get_times(handle, shared_enum.Time.NUM_PERIODS)
        step = output.get_times(handle, shared_enum.Time.REPORT_STEP)
        units = output.get_units(handle)
        length = 0.3048 if units[0] == 0 else 1.0
        flow_factor = FLOW_TO_LPS[units[1]]
        sizes = output.get_proj_size(handle)
        nodes = {output.get_elem_name(handle, shared_enum.ElementType.NODE, i).casefold(): i
                 for i in range(sizes[shared_enum.ElementType.NODE.value])}
        links = {output.get_elem_name(handle, shared_enum.ElementType.LINK, i).casefold(): i
                 for i in range(sizes[shared_enum.ElementType.LINK.value])}
        results = {}
        for name, layout in storages.items():
            index = nodes.get(name.casefold())
            if index is None or count < 1:
                continue

            def series(attribute, index=index):
                return output.get_node_series(handle, index, attribute, 0, count - 1)

            volume = [v * length ** 3 for v in series(shared_enum.NodeAttribute.PONDED_VOLUME)]
            depth = [v * length for v in series(shared_enum.NodeAttribute.INVERT_DEPTH)]
            flooding = [v * flow_factor for v in series(shared_enum.NodeAttribute.FLOODING_LOSSES)]
            key = name.casefold()

            def link_flows(link):
                return [v * flow_factor for v in output.get_link_series(
                    handle, links[link], shared_enum.LinkAttribute.FLOW_RATE, 0, count - 1)]

            # Outlet: flow leaving through the storage's own outlets (orifices,
            # weirs, pumps, conduits), the only flow the outlet limit applies to.
            # Backflow: water pushed back upstream through the inlet links.
            # Reverse inflow: water entering through the outlets from downstream.
            outlet, backflow, reverse = [0.0] * count, [0.0] * count, [0.0] * count
            for link, (start, end) in ends.items():
                if key not in (start, end) or link not in links:
                    continue
                for i, value in enumerate(link_flows(link)):
                    if start == key:
                        outlet[i] += max(0.0, value)
                        reverse[i] += max(0.0, -value)
                    else:
                        backflow[i] += max(0.0, -value)
            spilled = [0.0] * count
            bypass = [link for link in bypass_weirs(ends, weirs, key) if link in links]
            for link in bypass:
                for i, value in enumerate(link_flows(link)):
                    spilled[i] += max(0.0, value)
            peak = max(range(count), key=lambda i: volume[i])
            capacity = layout["capacity"]
            emptying = emptying_time(volume, step, rain_end_s, outlet)
            results[name] = {
                "max_volume_m3": volume[peak],
                "max_depth_m": max(depth),
                "time_of_max_s": (peak + 1) * step,
                "max_outflow_lps": max(a + b for a, b in zip(outlet, backflow)),
                "outlet_lps": max(outlet),
                "backflow_lps": max(backflow),
                "reverse_inflow_lps": max(reverse),
                "bypass_weirs": bypass,
                "upstream_overflow_lps": max(spilled),
                "upstream_overflow_m3": sum(spilled) * step / 1000.0,
                "flooding_m3": sum(flooding) * step / 1000.0,
                "capacity_m3": capacity,
                "filled_pct": 100.0 * volume[peak] / capacity if capacity else None,
                "storage_depth_m": layout["max_depth"] * length,
                **emptying,
            }
        return results
    finally:
        output.close(handle)


def critical_runs(runs):
    """{storage_id: run} with the largest maximum stored volume per storage."""
    critical = {}
    for run in runs:
        for storage_id, values in run.get("storages", {}).items():
            best = critical.get(storage_id)
            if best is None or values["max_volume_m3"] > best["storages"][storage_id]["max_volume_m3"]:
                critical[storage_id] = run
    return critical


STORAGE_MARGIN = 0.10      # extra volume when the storage is resized


def lost_volume(values, count_overflow=True):
    """Volume [m³] the storage did not hold: flooded at the storage plus, when
    ``count_overflow``, spilled by weirs upstream of it past the storage."""
    lost = max(0.0, values.get("flooding_m3") or 0.0)
    if count_overflow:
        lost += max(0.0, values.get("upstream_overflow_m3") or 0.0)
    return lost


def required_volume(runs, storage_id, count_overflow=True):
    """(volume [m³], run): the largest stored plus lost volume of a storage
    over all durations.  The lost part (flooded at the storage, and spilled
    upstream past it when ``count_overflow``) is volume the storage could not
    hold, so it counts as missing storage."""
    best = (None, None)
    for run in runs:
        values = run.get("storages", {}).get(storage_id)
        if values is None:
            continue
        volume = values["max_volume_m3"] + lost_volume(values, count_overflow)
        if best[0] is None or volume > best[0]:
            best = (volume, run)
    return best


def resized_curve(curve, capacity_m3, required_m3, margin=STORAGE_MARGIN):
    """Depth–area curve with every area scaled so that the capacity at the same
    maximum depth becomes ``required_m3 · (1 + margin)``.  Returns
    (curve, factor)."""
    if not capacity_m3 or capacity_m3 <= 0 or required_m3 is None:
        raise ValueError("The storage capacity is unknown.")
    factor = required_m3 * (1.0 + margin) / capacity_m3
    return floored_curve([(float(depth), float(area) * factor) for depth, area in curve]), factor


# Smallest plan area [m²] written for a storage: a manhole.  A storage whose
# required volume is (almost) zero is not shrunk to a near-zero area, which
# makes SWMM oscillate, but kept as a manhole with this area.
MIN_STORAGE_AREA_M2 = 1.0


def floored_curve(curve, min_area=MIN_STORAGE_AREA_M2):
    """Depth–area curve with no area below ``min_area`` (rounded to mm²)."""
    return [(float(depth), round(max(float(area), min_area), 3)) for depth, area in curve]


def manhole_curve(curve, min_area=MIN_STORAGE_AREA_M2):
    """The same depths with the area of a manhole: the storage is not needed."""
    return [(float(depth), float(min_area)) for depth, _area in curve]


def is_manhole(curve, min_area=MIN_STORAGE_AREA_M2):
    return bool(curve) and all(float(area) <= min_area * (1 + 1e-6) for _depth, area in curve)


def storage_not_needed(curve, depth_m, required_m3, lost_m3, min_area=MIN_STORAGE_AREA_M2):
    """True when the required volume fits in a manhole of ``min_area`` as
    deep as the storage (up to ``depth_m``) and nothing is lost: the outlet
    alone keeps the flow within its limit, no storage volume is needed."""
    if required_m3 is None or lost_m3 > 0.01:
        return False
    manhole = tabular_volume(manhole_curve(curve, min_area), depth_m)
    return required_m3 <= manhole * (1.0 + STORAGE_TOLERANCE)


def not_needed_warning(storage_id, required_m3, min_area=MIN_STORAGE_AREA_M2):
    """Warning written when a storage is reduced to a manhole."""
    return ("Storage {}: no storage volume is needed (required {:.1f} m³): it is kept as a manhole of {:g} m² "
            "and only its outlet limits the flow.".format(storage_id, required_m3 or 0.0, min_area))


STORAGE_TOLERANCE = 0.03   # the sized storage may stay this much below full
MAX_STORAGE_ROUNDS = 8


def storage_converged(volume_m3, required_m3, flooding_m3):
    """True when the storage never floods and is (almost) full at the
    critical duration: it is just the volume to guarantee."""
    return flooding_m3 <= 0.01 and required_m3 >= (1.0 - STORAGE_TOLERANCE) * volume_m3


def stuck_overflow(max_stored_m3, capacity_m3, spilled_m3):
    """True when weirs upstream spill while the storage still has room: the
    spill is not caused by a lack of storage, so more volume cannot hold it."""
    return spilled_m3 > 0.01 and max_stored_m3 < (1.0 - STORAGE_TOLERANCE) * capacity_m3


def next_storage_volume(history):
    """Next storage volume [m³] from [(volume, required), ...].

    The required volume grows with the storage (a larger storage keeps a lower
    level, so the orifice discharges less), so the volume to guarantee is the
    fixed point V = required(V).  The last two points give a secant estimate of
    it; with one point the required volume itself is used.  The target is 1 %
    above the estimate so that the storage ends just not flooding.
    """
    volume, required = history[-1]
    target = required
    if len(history) >= 2:
        previous_volume, previous_required = history[-2]
        if abs(volume - previous_volume) > 1e-6:
            slope = (required - previous_required) / (volume - previous_volume)
            if 0.0 <= slope < 0.95:
                target = (required - slope * volume) / (1.0 - slope)
    target *= 1.01
    return min(max(target, 0.3 * volume), 10.0 * volume)


CSV_COLUMNS = (
    ("storage", "Storage"), ("duration_h", "Duration [h]"), ("depth_mm", "Rain depth [mm]"),
    ("intensity_mm_h", "Intensity [mm/h]"), ("max_volume_m3", "Max volume [m3]"),
    ("max_depth_m", "Max depth [m]"), ("filled_pct", "Max filled [%]"),
    ("time_of_max_s", "Time of max [s]"), ("outlet_lps", "Outlet max [L/s]"),
    ("backflow_lps", "Backflow upstream max [L/s]"), ("reverse_inflow_lps", "Inflow through outlet max [L/s]"),
    ("upstream_overflow_m3", "Spilled upstream [m3]"),
    ("flooding_m3", "Flooding [m3]"), ("capacity_m3", "Capacity [m3]"),
    ("emptying_h", "Emptying time after rain [h]"), ("residual_m3", "Volume never drained [m3]"),
    ("critical", "Critical"),
)


def table_rows(runs):
    """Flat rows (one per storage and duration) sorted by storage then duration."""
    critical = critical_runs(runs)
    rows = []
    for run in sorted(runs, key=lambda item: item["duration_min"]):
        for storage_id, values in run.get("storages", {}).items():
            row = {"storage": storage_id, "duration_min": run["duration_min"],
                   "duration_h": hours(run["duration_min"]),
                   "depth_mm": run["depth_mm"], "intensity_mm_h": run["intensity_mm_h"], **values}
            row["critical"] = critical.get(storage_id) is run
            rows.append(row)
    rows.sort(key=lambda row: (row["storage"].casefold(), row["duration_min"]))
    return rows


def write_csv(path, runs, orifices=()):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow([label for _key, label in CSV_COLUMNS])
        for row in table_rows(runs):
            values = []
            for key, _label in CSV_COLUMNS:
                value = row.get(key)
                if key == "critical":
                    values.append("yes" if value else "")
                elif key == "emptying_h" and row.get("emptied") is False:
                    values.append("not empty")
                elif isinstance(value, float):
                    values.append(f"{value:.3f}")
                else:
                    values.append("" if value is None else value)
            writer.writerow(values)
        if orifices:
            writer.writerow([])
            writer.writerow(["Orifice", "Sized diameter [m]", "Qlim [L/s]", "Max discharge [L/s]",
                             "Governing duration [h]", "Converged"])
            for orifice in orifices:
                writer.writerow([orifice["link_id"], f"{orifice['diameter_m']:.4f}", f"{orifice['qmax_lps']:.3f}",
                                 f"{orifice['peak_lps']:.3f}", hours(orifice["governing_duration_min"]),
                                 "yes" if orifice.get("converged") else "no"])
    return Path(path)


ORIFICE_TOLERANCE = 0.02   # relative error accepted on the limit discharge
MAX_SIZING_ROUNDS = 5


def limited_orifices(orifice_defs):
    """{link_id: Qlim [L/s]} of the circular orifices that carry a flow limit."""
    limits = {}
    for orifice in orifice_defs or []:
        qmax = float(orifice.get("qmax_lps", 0.0) or 0.0)
        if qmax > 0 and str(orifice.get("shape", "CIRCULAR")).upper() == "CIRCULAR":
            limits[str(orifice["link_id"])] = qmax
    return limits


def governing_runs(runs, limits):
    """{link_id: (run, peak)}: for each limited orifice, the storm with the
    largest peak discharge.  That event has the highest upstream level, so it
    is the one where the single orifice must discharge exactly Qlim."""
    result = {}
    for link in limits:
        key = link.casefold()
        best = max(runs, key=lambda run: run["peaks"].get(key, 0.0))
        result[link] = (best, best["peaks"].get(key, 0.0))
    return result
