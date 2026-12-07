"""Sizing of overflow weirs (sfioratori) from the activation flow.

The designer gives the activation flow Qatt: the flow that must go on
downstream before the weir starts to spill.  The plugin then

1. sets the crest at the uniform-flow (Manning) depth of the downstream
   conduit carrying Qatt, so the weir starts to spill exactly at Qatt;
2. sizes the crest length so that the design inflow Qp spills with a head
   on the crest no higher than the allowed head:
     - transverse (frontal) weir:  Qs = Cd · L · √(2g) · h^1.5
     - side (lateral) weir: De Marchi, constant specific energy along the
       weir, integrated numerically in a rectangular channel of width b;
3. verifies the weir with SWMM and corrects crest and length until the
   simulated activation flow equals Qatt and the maximum head on the crest
   equals the design head (both within a tolerance).

Everything here is plain Python (plus swmm-toolkit to read the binary
output), so it is tested without QGIS.  Flows are in L/s at the interface
and m³/s internally; lengths in metres.
"""
import math

G = 9.81
SQRT_2G = math.sqrt(2.0 * G)
# SWMM SIDEFLOW weir: Q = Cw · L^0.83 · h^(5/3); TRANSVERSE: Q = Cw · L · h^1.5.
EXPONENTS = {"TRANSVERSE": (1.0, 1.5), "SIDEFLOW": (0.83, 5.0 / 3.0)}
KINDS = {"frontal": "TRANSVERSE", "lateral": "SIDEFLOW"}
DEFAULT_CD = {"frontal": 0.41, "lateral": 0.40}
FLOW_TOLERANCE = 0.05    # simulated activation flow within ±5 % of Qatt
HEAD_TOLERANCE = 0.05    # simulated max head within ±5 % of the design head
MAX_ROUNDS = 10
MIN_LENGTH = 0.20
MAX_LENGTH = 200.0
LONG_CREST = 30.0
MIN_SLOPE = 1e-4
MANIFEST = "weir_sizing.json"


# ---------------------------------------------------------------- geometry --

def section(shape, geom1, geom2, depth):
    """(area, wetted perimeter) of a conduit section filled to ``depth``.

    Circular sections (and any other shape, approximated by a circle of
    diameter Geom1) and rectangular ones (Geom1 height, Geom2 width).
    """
    shape = str(shape or "CIRCULAR").upper()
    geom1 = float(geom1)
    if shape.startswith("RECT"):
        width = float(geom2) or geom1
        y = min(max(depth, 0.0), geom1)
        perimeter = width + 2.0 * y + (width if shape == "RECT_CLOSED" and y >= geom1 else 0.0)
        return width * y, perimeter
    d = geom1
    y = min(max(depth, 0.0), d)
    theta = 2.0 * math.acos(max(-1.0, min(1.0, 1.0 - 2.0 * y / d)))
    return d * d / 8.0 * (theta - math.sin(theta)), d * theta / 2.0


def manning_flow(pipe, depth):
    """Uniform flow [m³/s] at ``depth`` in ``pipe`` (dict: shape, geom1, geom2, slope, n)."""
    area, perimeter = section(pipe["shape"], pipe["geom1"], pipe.get("geom2", 0.0), depth)
    if area <= 0 or perimeter <= 0:
        return 0.0
    slope = max(float(pipe["slope"]), MIN_SLOPE)
    return area * (area / perimeter) ** (2.0 / 3.0) * math.sqrt(slope) / float(pipe["n"])


def _max_flow_depth(pipe):
    """Depth of the largest uniform flow (0.938 D in a circle; full for rectangles)."""
    top = float(pipe["geom1"])
    if str(pipe["shape"]).upper().startswith("RECT"):
        return top
    best, best_q = top, manning_flow(pipe, top)
    for i in range(800, 1001):
        y = top * i / 1000.0
        q = manning_flow(pipe, y)
        if q > best_q:
            best, best_q = y, q
    return best


def capacity(pipe):
    """Largest uniform flow [m³/s] of the pipe."""
    return manning_flow(pipe, _max_flow_depth(pipe))


def normal_depth(pipe, flow):
    """Uniform-flow depth [m] for ``flow`` [m³/s]; ValueError above capacity."""
    if flow <= 0:
        return 0.0
    top = _max_flow_depth(pipe)
    if flow > manning_flow(pipe, top) * (1 + 1e-9):
        raise ValueError(
            "{:.1f} L/s exceeds the uniform-flow capacity of the downstream conduit ({:.1f} L/s).".format(
                flow * 1000.0, manning_flow(pipe, top) * 1000.0))
    low, high = 0.0, top
    for _ in range(80):
        mid = 0.5 * (low + high)
        if manning_flow(pipe, mid) < flow:
            low = mid
        else:
            high = mid
    return 0.5 * (low + high)


def downstream_flow(pipe, depth):
    """Uniform flow [m³/s] the downstream conduit carries at ``depth``, at most its capacity."""
    return manning_flow(pipe, min(depth, _max_flow_depth(pipe)))


# ------------------------------------------------------------- weir length --

def frontal_length(spill, head, cd):
    """Crest length [m] of a transverse weir: Qs = Cd · L · √(2g) · h^1.5."""
    return spill / (cd * SQRT_2G * head ** 1.5)


def de_marchi_length(q_in, q_out, crest, depth_end, width, cd, steps=400):
    """Side weir length [m] by De Marchi (constant specific energy).

    Subcritical flow in a rectangular channel of width ``width``: the depth
    rises along the weir towards the downstream end, where it is
    ``depth_end`` with the flow ``q_out`` going on downstream.  The outflow
    per unit length is dQ/dx = Cd · √(2g) · (y − p)^1.5.  Integrating
    dx = dQ / (Cd √(2g) (y(Q) − p)^1.5) from q_out up to q_in gives L.
    """
    if q_in <= q_out:
        return 0.0
    b = float(width)
    energy = depth_end + q_out ** 2 / (2.0 * G * b * b * depth_end * depth_end)
    critical = 2.0 * energy / 3.0
    q_critical = b * critical * math.sqrt(2.0 * G * (energy - critical))
    if q_in > q_critical:
        raise ValueError(
            "The side weir channel ({:.2f} m wide) cannot carry {:.1f} L/s in subcritical flow at the "
            "design head: widen it to at least {:.2f} m or allow a larger head.".format(
                b, q_in * 1000.0, minimum_width(q_in, q_out, depth_end)))

    def depth(flow):
        low, high = critical, energy
        for _ in range(60):
            mid = 0.5 * (low + high)
            if b * mid * math.sqrt(max(0.0, 2.0 * G * (energy - mid))) > flow:
                low = mid
            else:
                high = mid
        return 0.5 * (low + high)

    def rate(flow):
        head = depth(flow) - crest
        if head <= 1e-6:
            raise ValueError(
                "Along the side weir the water falls below the crest before {:.1f} L/s spill: "
                "allow a larger head or widen the channel.".format((q_in - q_out) * 1000.0))
        return 1.0 / (cd * SQRT_2G * head ** 1.5)

    dq = (q_in - q_out) / steps
    length = 0.0
    previous = rate(q_out)
    for i in range(1, steps + 1):
        current = rate(q_out + i * dq)
        length += 0.5 * (previous + current) * dq
        previous = current
    return length


def minimum_width(q_in, q_out, depth_end):
    """Narrowest rectangular channel carrying q_in subcritically at the end energy."""
    low, high = 0.05, 100.0
    for _ in range(60):
        b = 0.5 * (low + high)
        energy = depth_end + q_out ** 2 / (2.0 * G * b * b * depth_end * depth_end)
        critical = 2.0 * energy / 3.0
        if b * critical * math.sqrt(2.0 * G * (energy - critical)) >= q_in:
            high = b
        else:
            low = b
    return high


def swmm_coefficient(swmm_type, spill, length, head, cd):
    """SWMM discharge coefficient Cw of the weir in SI units."""
    if swmm_type == "TRANSVERSE":
        return cd * SQRT_2G
    length_exp, head_exp = EXPONENTS[swmm_type]
    return spill / (length ** length_exp * head ** head_exp)


def length_for_head(swmm_type, length, head, target):
    """Length giving ``target`` head for the same spill: Q ∝ L^a · h^b."""
    length_exp, head_exp = EXPONENTS[swmm_type]
    return length * (head / target) ** (head_exp / length_exp)


# ------------------------------------------------------------------ design --

def design(pipe, q_att_lps, q_design_lps, max_head, kind="frontal", cd=None, width=None,
           q_down_max_lps=None, node_depth=None):
    """Hydraulic design of the weir.

    pipe: downstream conduit (shape, geom1, geom2, slope, n).
    width: lateral weirs, width of the channel along the weir (default: the
    diameter of the downstream conduit; the plugin passes the incoming one).
    q_att_lps: activation flow; q_design_lps: design inflow to the node.
    max_head: allowed head on the crest [m] (franco available).
    q_down_max_lps: optional largest flow allowed downstream while spilling.
    node_depth: depth of the manhole (invert to ground) for the opening height.

    Returns a dict with the crest height above the node invert, the design
    head, the crest length, the SWMM type and coefficient, plus warnings.
    """
    kind = "lateral" if str(kind).lower().startswith(("lat", "side")) else "frontal"
    swmm_type = KINDS[kind]
    cd = float(cd or DEFAULT_CD[kind])
    q_att = float(q_att_lps) / 1000.0
    q_design = float(q_design_lps) / 1000.0
    if q_att <= 0:
        raise ValueError("The activation flow must be greater than zero.")
    if q_design <= q_att:
        raise ValueError(
            "The design inflow ({:.1f} L/s) must exceed the activation flow ({:.1f} L/s).".format(
                q_design_lps, q_att_lps))
    if max_head <= 0:
        raise ValueError("The allowed head on the crest must be greater than zero.")
    warnings = []
    crest = normal_depth(pipe, q_att)
    head = float(max_head)
    governing = "allowed head"
    if q_down_max_lps and float(q_down_max_lps) > q_att_lps:
        q_down_max = float(q_down_max_lps) / 1000.0
        if q_down_max < capacity(pipe):
            limit = normal_depth(pipe, q_down_max) - crest
            if limit < head:
                head, governing = limit, "largest downstream flow"
    top = _max_flow_depth(pipe)
    q_down = downstream_flow(pipe, crest + head)
    if crest + head > top:
        warnings.append(
            "At the design head the downstream conduit runs full ({:.2f} m above the invert): "
            "the flow downstream is limited by its capacity, {:.1f} L/s.".format(crest + head, q_down * 1000.0))
    spill = max(q_design - q_down, 0.0)
    if spill <= 0:
        spill = q_design - q_att
        warnings.append("The design inflow does not raise the level to the design head: "
                        "the length is sized on Qp − Qatt.")
    if kind == "frontal":
        length = frontal_length(spill, head, cd)
        de_marchi = None
    else:
        channel = float(width or 0.0) or float(pipe["geom1"])
        de_marchi = de_marchi_length(q_design, q_down, crest, crest + head, channel, cd)
        length = de_marchi
    if length > LONG_CREST:
        warnings.append(
            "The crest is {:.1f} m long: allow a larger head on the crest, or a larger downstream "
            "flow, to shorten it.".format(length))
    length = min(max(length, MIN_LENGTH), MAX_LENGTH)
    coeff = swmm_coefficient(swmm_type, spill, length, head, cd)
    height = max(1.5 * head, (float(node_depth) - crest) if node_depth else 0.0)
    if node_depth and crest + head > float(node_depth):
        warnings.append(
            "Crest + design head ({:.2f} m) is above the manhole depth ({:.2f} m): the node floods "
            "before the weir reaches its design flow.".format(crest + head, float(node_depth)))
    return {
        "kind": kind, "swmm_type": swmm_type, "cd": cd, "q_att_lps": float(q_att_lps),
        "q_design_lps": float(q_design_lps), "crest_m": crest, "head_m": head, "head_limit": governing,
        "q_down_design_lps": q_down * 1000.0, "spill_lps": spill * 1000.0, "length_m": length,
        "de_marchi_length_m": de_marchi, "channel_width_m": channel if kind == "lateral" else None,
        "coeff": coeff, "height_m": height, "warnings": warnings,
    }


def storage_warning(crest_elevation, storage):
    """Warn when the downstream storage can fill above the crest of the weir.

    storage: dict with node_id, invert and max_depth (its highest water level
    is invert + max_depth).  Returns the warning text or None.
    """
    if not storage:
        return None
    top = float(storage["invert"]) + float(storage["max_depth"])
    if top <= crest_elevation + 1e-6:
        return None
    return (
        "The crest ({:.2f} m) is below the highest water level of storage {} ({:.2f} m): "
        "once the storage level reaches the crest the weir spills and the storage cannot fill "
        "above {:.2f} m ({:.2f} m of its {:.2f} m depth).".format(
            crest_elevation, storage["node_id"], top, crest_elevation,
            max(0.0, crest_elevation - float(storage["invert"])), float(storage["max_depth"])))


# ------------------------------------------------------------ verification --

def simulated(out_path, node, weir, downstream, crest):
    """Read the weir behaviour from a SWMM binary output.

    Returns flows in L/s, heads in m, volumes in m³ and the time series
    (elapsed hours, inflow, downstream flow, weir flow, node depth).  The
    activation flow is the downstream flow when the node level first rises
    to the crest (interpolated between report steps).
    """
    from swmm.toolkit import output, shared_enum
    from .flow_direction import FLOW_TO_LPS

    handle = output.init()
    try:
        output.open(handle, str(out_path))
        count = output.get_times(handle, shared_enum.Time.NUM_PERIODS)
        step = output.get_times(handle, shared_enum.Time.REPORT_STEP)
        units = output.get_units(handle)
        length = 0.3048 if units[0] == 0 else 1.0
        factor = FLOW_TO_LPS[units[1]]
        sizes = output.get_proj_size(handle)
        nodes = {output.get_elem_name(handle, shared_enum.ElementType.NODE, i).casefold(): i
                 for i in range(sizes[shared_enum.ElementType.NODE.value])}
        links = {output.get_elem_name(handle, shared_enum.ElementType.LINK, i).casefold(): i
                 for i in range(sizes[shared_enum.ElementType.LINK.value])}

        def link_series(name):
            return [v * factor for v in output.get_link_series(
                handle, links[name.casefold()], shared_enum.LinkAttribute.FLOW_RATE, 0, count - 1)]

        def node_series(attribute):
            return output.get_node_series(handle, nodes[node.casefold()], attribute, 0, count - 1)

        depth = [v * length for v in node_series(shared_enum.NodeAttribute.INVERT_DEPTH)]
        inflow = [v * factor for v in node_series(shared_enum.NodeAttribute.TOTAL_INFLOW)]
        weir_flow = [max(0.0, v) for v in link_series(weir)]
        down = link_series(downstream)
    finally:
        output.close(handle)
    return summarize(depth, inflow, weir_flow, down, crest, step)


def summarize(depth, inflow, weir_flow, down, crest, step_s):
    """Activation flow, max head, max flows and volumes from the time series.

    ``down`` is signed: negative values are backflow from downstream (e.g. a
    storage filling above the node), which reaches the weir as well.
    """
    signed = list(down)
    down = [max(0.0, v) for v in signed]
    activation = None
    for i in range(1, len(depth)):
        if depth[i - 1] < crest <= depth[i]:
            frac = (crest - depth[i - 1]) / max(depth[i] - depth[i - 1], 1e-12)
            activation = down[i - 1] + frac * (down[i] - down[i - 1])
            activation_h = (i - 1 + frac) * step_s / 3600.0
            break
    else:
        activation_h = None
        if depth and depth[0] >= crest:
            activation = down[0]
            activation_h = 0.0
    return {
        "activation_lps": activation, "activation_h": activation_h,
        "max_head_m": max(depth, default=0.0) - crest, "max_depth_m": max(depth, default=0.0),
        "max_inflow_lps": max(inflow, default=0.0), "max_down_lps": max(down, default=0.0),
        "max_weir_lps": max(weir_flow, default=0.0),
        "max_backflow_lps": max([-v for v in signed] + [0.0]),
        "spilled_m3": sum(weir_flow) * step_s / 1000.0,
        "down_m3": sum(down) * step_s / 1000.0,
        "series": {"t_h": [(i + 1) * step_s / 3600.0 for i in range(len(depth))],
                   "inflow_lps": inflow, "down_lps": signed, "weir_lps": weir_flow, "depth_m": depth},
    }


def check(result, target, q_att_lps, length=None):
    """(activation ok, head ok) for a simulation of the designed weir.

    The head is a limit: a weir already at its shortest length (``length``)
    whose head stays below the design head is accepted (the conduit
    downstream takes so much that the level never reaches it)."""
    activation = result["activation_lps"]
    if activation is None:
        # The weir never spilled: correct only if the downstream flow never reached Qatt.
        flow_ok = result["max_down_lps"] <= q_att_lps * (1 + FLOW_TOLERANCE)
        return flow_ok, True
    flow_ok = abs(activation - q_att_lps) <= FLOW_TOLERANCE * q_att_lps
    head_ok = abs(result["max_head_m"] - target["head_m"]) <= HEAD_TOLERANCE * target["head_m"]
    if not head_ok and length is not None and length <= MIN_LENGTH + 1e-6:
        head_ok = result["max_head_m"] <= target["head_m"] * (1 + HEAD_TOLERANCE)
    return flow_ok, head_ok


def corrected(pipe, weir, result, target, history):
    """Next (crest, length) from the last simulation.

    Crest: secant on crest vs simulated activation flow; with one point only,
    the step comes from the uniform-flow relation of the downstream conduit.
    Length: rescaled so the simulated max head becomes the design head.
    """
    q_att = target["q_att_lps"]
    crest, length = weir["crest_m"], weir["length_m"]
    activation = result["activation_lps"]
    if activation is not None and abs(activation - q_att) > FLOW_TOLERANCE * q_att:
        points = [(c, a) for c, a in history if a is not None]
        new_crest = None
        if len(points) >= 2:
            (c1, a1), (c2, a2) = points[-2], points[-1]
            if abs(a2 - a1) > 1e-6:
                new_crest = c2 + (q_att - a2) * (c2 - c1) / (a2 - a1)
        # Too early an activation needs a higher crest, too late a lower one:
        # a secant step the other way (e.g. backwater from downstream makes
        # the activation flow not monotonic in the crest) is not used.
        if new_crest is not None and math.isfinite(new_crest) and \
                (new_crest - crest) * (q_att - activation) < 0:
            new_crest = None
        if new_crest is None or not math.isfinite(new_crest):
            top = capacity(pipe) * 1000.0
            measured = min(max(activation, 1e-3), top * 0.999)
            new_crest = crest + normal_depth(pipe, q_att / 1000.0) - normal_depth(pipe, measured / 1000.0)
        # Never move more than half the crest at once, and keep it above the invert.
        step = max(-0.5 * crest, min(0.5 * max(crest, 0.05), new_crest - crest))
        crest = max(0.01, crest + step)
    head = result["max_head_m"]
    if activation is not None and head > 1e-4 and \
            abs(head - target["head_m"]) > HEAD_TOLERANCE * target["head_m"]:
        length = length_for_head(target["swmm_type"], length, head, target["head_m"])
        length = min(max(length, MIN_LENGTH), MAX_LENGTH, 4.0 * weir["length_m"])
        length = max(length, 0.25 * weir["length_m"])
    return crest, length


def backwater_held(new_crest, target):
    """True when a corrected crest would rise more than the design head above
    the uniform-flow crest.  The crest only corrects local effects: so large a
    rise means the activation is held down by backwater from downstream (a
    storage that fills above the crest, or a pump station too small for the
    flow passed on), which no crest height can cure."""
    return new_crest > target["crest_m"] + target["head_m"]


def downstream_link(weir, links):
    """The link that carries the flow on downstream of the weir's node.

    links: [(link_id, from_node, to_node)] of the model without the weir.
    Returns the first link leaving the weir's upstream node, or None.
    """
    node = str(weir["from_node"]).casefold()
    for link_id, start, _end in links:
        if str(link_id) != str(weir["link_id"]) and str(start).casefold() == node:
            return link_id
    return None
