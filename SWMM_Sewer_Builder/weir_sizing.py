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


def froude(pipe, flow):
    """(depth, Froude number, specific energy) of the uniform flow ``flow``
    [m³/s] in ``pipe``.  Above the uniform-flow capacity the pipe is taken as
    running full (pressurised, so the approach is treated as subcritical)."""
    top = _max_flow_depth(pipe)
    if flow <= 0:
        return 0.0, 0.0, 0.0
    if flow > manning_flow(pipe, top):
        depth = float(pipe["geom1"])
        area, _p = section(pipe["shape"], pipe["geom1"], pipe.get("geom2", 0.0), depth)
        return depth, 0.0, depth + (flow / area) ** 2 / (2.0 * G)
    depth = normal_depth(pipe, flow)
    area, _p = section(pipe["shape"], pipe["geom1"], pipe.get("geom2", 0.0), depth)
    shape = str(pipe["shape"]).upper()
    if shape.startswith("RECT"):
        top_width = float(pipe.get("geom2") or 0.0) or float(pipe["geom1"])
    else:
        d = float(pipe["geom1"])
        top_width = 2.0 * math.sqrt(max(depth * (d - depth), 1e-12))
    velocity = flow / area
    return depth, velocity / math.sqrt(G * area / top_width), depth + velocity ** 2 / (2.0 * G)


def _rect_flow(width, depth, energy):
    """Flow [m³/s] of a rectangular channel at ``depth`` with specific energy ``energy``."""
    return width * depth * math.sqrt(max(0.0, 2.0 * G * (energy - depth)))


def _rect_depth(width, energy, flow, branch):
    """Depth carrying ``flow`` at ``energy``: branch "sub" (y ≥ 2E/3) or "super" (y ≤ 2E/3)."""
    critical = 2.0 * energy / 3.0
    low, high = (critical, energy) if branch == "sub" else (0.0, critical)
    for _ in range(80):
        mid = 0.5 * (low + high)
        above = _rect_flow(width, mid, energy) > flow
        if (branch == "sub") == above:
            low = mid
        else:
            high = mid
    return 0.5 * (low + high)


def momentum(width, flow, depth):
    """Momentum function (spinta totale / γ) of a rectangular section [m³]."""
    return flow ** 2 / (G * width * depth) + width * depth ** 2 / 2.0


def _integrate(q_from, q_to, rate, steps):
    """∫ rate(Q) dQ from q_from up to q_to (trapezoids)."""
    if q_to <= q_from:
        return 0.0
    dq = (q_to - q_from) / steps
    total, previous = 0.0, rate(q_from)
    for i in range(1, steps + 1):
        current = rate(q_from + i * dq)
        total += 0.5 * (previous + current) * dq
        previous = current
    return total


def side_weir(q_in, q_out, crest, depth_end, width, cd, approach=None, steps=400):
    """Side weir by De Marchi with the regime of the approaching flow.

    approach: (depth, Froude, specific energy) of the flow arriving at the
    weir (``froude()`` of the incoming conduit with q_in), or None.

    - Subcritical approach (Fr < 1, or none given): the control is at the
      downstream end of the weir, depth ``depth_end`` with ``q_out``; the
      depth rises along the weir (``de_marchi_length``).
    - Supercritical approach: the specific energy comes from the incoming
      flow and the depth falls along the weir.  The subcritical profile set
      by the downstream end is computed too; a hydraulic jump stands where
      the momentum of the two profiles is equal.  Jump before the weir: all
      subcritical.  Jump along the weir: supercritical reach up to the jump,
      subcritical after it.  No jump: all supercritical (the jump forms
      downstream of the weir).

    Returns a dict: length_m, regime (subcritical | supercritical | jump |
    jump_upstream | choked), froude_in, energy_super_m, depth_upstream_m, depth_end_m,
    length_super_m, length_sub_m, jump_flow_lps, jump_from_start_m.
    """
    b = float(width)
    out = {"froude_in": approach[1] if approach else None, "energy_super_m": None,
           "length_super_m": 0.0, "length_sub_m": None, "jump_flow_lps": None, "jump_from_start_m": None}

    def subcritical(regime):
        length = de_marchi_length(q_in, q_out, crest, depth_end, b, cd, steps)
        energy = depth_end + q_out ** 2 / (2.0 * G * b * b * depth_end * depth_end)
        out.update(regime=regime, length_m=length, length_sub_m=length, depth_end_m=depth_end,
                   depth_upstream_m=_rect_depth(b, energy, q_in, "sub") if q_in > q_out else depth_end)
        return out

    if q_in <= q_out or not approach or approach[1] < 1.0:
        return subcritical("subcritical")
    e_super = float(approach[2])
    if q_in > _rect_flow(b, 2.0 * e_super / 3.0, e_super):
        # The channel along the weir is too narrow for the incoming energy:
        # the flow chokes, a jump forms upstream and the weir runs subcritical.
        return subcritical("choked")
    out["energy_super_m"] = e_super
    e_sub = depth_end + q_out ** 2 / (2.0 * G * b * b * depth_end * depth_end)
    q_crit_sub = _rect_flow(b, 2.0 * e_sub / 3.0, e_sub)

    def gap(flow):
        """Momentum of the subcritical profile minus the supercritical one."""
        if flow > q_crit_sub:
            return -math.inf
        return momentum(b, flow, _rect_depth(b, e_sub, flow, "sub")) - \
            momentum(b, flow, _rect_depth(b, e_super, flow, "super"))

    y_in = _rect_depth(b, e_super, q_in, "super")
    froude_in = q_in / (b * y_in) / math.sqrt(G * y_in)
    out.update(depth_super_m=y_in,
               conjugate_m=0.5 * y_in * (math.sqrt(1.0 + 8.0 * froude_in ** 2) - 1.0))

    def jump_upstream():
        # The jump stands before the weir and the weir runs subcritical.  The
        # subcritical depth at the start must reach the conjugate depth of
        # the incoming flow, or the level rises above the design one.
        subcritical("jump_upstream")
        out["jump_held"] = out["depth_upstream_m"] >= out["conjugate_m"] - 1e-6
        return out

    if gap(q_in) >= 0.0:
        return jump_upstream()
    # First flow, going downstream (falling Q), where the subcritical profile
    # holds the supercritical one: the jump.
    q_jump, previous = None, q_in
    for i in range(1, steps + 1):
        flow = q_in - (q_in - q_out) * i / steps
        if gap(flow) >= 0.0:
            low, high = flow, previous
            for _ in range(60):
                mid = 0.5 * (low + high)
                if gap(mid) >= 0.0:
                    low = mid
                else:
                    high = mid
            q_jump = 0.5 * (low + high)
            break
        previous = flow
    q_super_end = q_jump if q_jump is not None else q_out
    if _rect_depth(b, e_super, q_super_end, "super") <= crest + 1e-6:
        # The supercritical stream falls to the crest before it has spilled
        # enough: the rest backs up from the downstream sewer and pushes the
        # jump upstream of the weir.
        return jump_upstream()

    def rate_super(flow):
        head = max(_rect_depth(b, e_super, flow, "super") - crest, 1e-6)
        return 1.0 / (cd * SQRT_2G * head ** 1.5)

    length_super = _integrate(q_super_end, q_in, rate_super, steps)
    if q_jump is None:
        out.update(regime="supercritical", length_m=length_super, length_super_m=length_super,
                   length_sub_m=0.0, depth_upstream_m=y_in,
                   depth_end_m=_rect_depth(b, e_super, q_out, "super"))
        return out
    length_sub = de_marchi_length(q_jump, q_out, crest, depth_end, b, cd, steps)
    out.update(regime="jump", length_m=length_super + length_sub, length_super_m=length_super,
               length_sub_m=length_sub, jump_flow_lps=q_jump * 1000.0, jump_from_start_m=length_super,
               depth_upstream_m=y_in, depth_end_m=depth_end)
    return out


def regime_text(design, lang="en"):
    """One line on the approach regime of a lateral weir, or "" (frontal, or
    no incoming conduit known)."""
    profile = (design or {}).get("side_weir") or {}
    regime, fr = profile.get("regime"), profile.get("froude_in")
    if not regime or fr is None:
        return ""
    it = lang == "it"
    fr_text = "Fr {:.2f}".format(fr).replace(".", "," if it else ".")

    def n(value, digits=2):
        text = "{:.{}f}".format(value, digits)
        return text.replace(".", ",") if it else text

    if regime == "subcritical":
        return ("corrente lenta in arrivo ({})" if it else "subcritical approach ({})").format(fr_text)
    if regime == "choked":
        return ("corrente veloce in arrivo ({}), strozzata dal canale: risalto a monte, soglia in corrente lenta"
                if it else "supercritical approach ({}) choked by the channel: jump upstream, subcritical weir"
                ).format(fr_text)
    if regime == "jump_upstream":
        return ("corrente veloce in arrivo ({}), risalto a monte della soglia, soglia in corrente lenta{}"
                if it else "supercritical approach ({}), jump upstream of the weir, subcritical weir{}").format(
            fr_text, "" if profile.get("jump_held") else (
                " (risalto non trattenuto al carico di progetto)" if it else
                " (jump not held at the design head)"))
    if regime == "jump":
        return ("corrente veloce in arrivo ({}), risalto a {} m dall'inizio: tratto veloce {} m + tratto lento {} m"
                if it else "supercritical approach ({}), jump {} m from the start: supercritical {} m + "
                "subcritical {} m").format(fr_text, n(profile["jump_from_start_m"]), n(profile["length_super_m"]),
                                           n(profile["length_sub_m"]))
    return ("corrente veloce lungo tutta la soglia ({}), risalto a valle" if it else
            "supercritical along the whole weir ({}), jump downstream").format(fr_text)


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
           q_down_max_lps=None, node_depth=None, incoming=None):
    """Hydraulic design of the weir.

    pipe: downstream conduit (shape, geom1, geom2, slope, n).
    width: lateral weirs, width of the channel along the weir (default: the
    diameter of the downstream conduit; the plugin passes the incoming one).
    q_att_lps: activation flow; q_design_lps: design inflow to the node.
    max_head: allowed head on the crest [m] (franco available).
    q_down_max_lps: optional largest flow allowed downstream while spilling.
    node_depth: depth of the manhole (invert to ground) for the opening height.
    incoming: lateral weirs, the conduit bringing the flow (shape, geom1,
    geom2, slope, n): its uniform flow at Qp gives the approach regime.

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
    profile, regime = None, None
    if kind == "frontal":
        length = frontal_length(spill, head, cd)
        de_marchi = None
    else:
        channel = float(width or 0.0) or float(pipe["geom1"])
        approach = froude(incoming, q_design) if incoming else None
        profile = side_weir(q_design, q_down, crest, crest + head, channel, cd, approach)
        de_marchi = profile["length_m"]
        length = de_marchi
        regime = profile["regime"]
        if regime == "choked":
            warnings.append(
                "The flow arrives supercritical (Fr {:.2f}) but the {:.2f} m channel along the weir is too "
                "narrow for it: it chokes, a jump forms upstream and the weir is sized in subcritical "
                "flow.".format(profile["froude_in"], channel))
        elif regime == "jump_upstream" and profile.get("jump_held"):
            warnings.append(
                "The flow arrives supercritical (Fr {:.2f}): the hydraulic jump stands upstream of the weir "
                "and the weir runs subcritical.".format(profile["froude_in"]))
        elif regime == "jump_upstream":
            warnings.append(
                "The flow arrives supercritical (Fr {:.2f}) and cannot spill enough before the jump: the jump "
                "is pushed upstream of the weir, which runs subcritical. At the design head the depth at the "
                "start of the weir is {:.2f} m, below the {:.2f} m conjugate depth that holds the jump there: "
                "the level in the manhole will rise above the design head. Allow a larger head or reduce the "
                "slope of the incoming sewer.".format(profile["froude_in"], profile["depth_upstream_m"],
                                                       profile["conjugate_m"]))
        elif regime == "jump":
            warnings.append(
                "The flow arrives supercritical (Fr {:.2f}): hydraulic jump {:.2f} m from the start of the "
                "weir ({:.1f} L/s still in the channel); supercritical reach {:.2f} m, subcritical reach "
                "{:.2f} m.".format(profile["froude_in"], profile["jump_from_start_m"], profile["jump_flow_lps"],
                                   profile["length_super_m"], profile["length_sub_m"]))
        elif regime == "supercritical":
            warnings.append(
                "The flow arrives supercritical (Fr {:.2f}) and stays supercritical along the whole weir: the "
                "jump forms downstream of it, in the manhole or the downstream sewer. Supercritical side "
                "weirs spill little and are unstable: widen the channel or reduce the slope of the incoming "
                "sewer to bring the flow back to subcritical.".format(profile["froude_in"]))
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
        "coeff": coeff, "height_m": height, "warnings": warnings, "regime": regime,
        "side_weir": profile,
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


def length_held(target):
    """True when the SWMM check must keep the De Marchi length: with a
    supercritical reach along the weir (regime supercritical or jump) the
    single node level SWMM sees is not the head that sets the length, so the
    check corrects the coefficient Cw instead of the crest length."""
    return bool(target) and target.get("regime") in ("supercritical", "jump")


def hold_length(target, length, new_length, coeff):
    """(length, coeff) for the next round.  Where the length is held, the
    length correction becomes the same correction of Cw (Q ∝ Cw·L^a), so SWMM
    sees the same weir law."""
    if not length_held(target) or length <= 0:
        return new_length, coeff
    exponent = EXPONENTS[target["swmm_type"]][0]
    return length, coeff * (new_length / length) ** exponent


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
