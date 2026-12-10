"""Rainfall depth–duration curve (IDF / LSPP) h = a·D^n, in one or two segments.

D is the duration in hours, h the depth in mm.  Italian LSPP curves are often
fitted separately on short storms (below one hour) and on longer storms: with
``two_segment`` the parameters ``a_short`` and ``n_short`` apply to D < 1 h and
``a`` and ``n`` to D ≥ 1 h.  Every design storm of the plugin (rectangular and
Chicago) takes its depths from ``Idf.depth``.

Chicago (Keifer–Chu) hyetograph from any depth–duration curve h(D): with the
peak at r·D, the depth that falls within θ hours before the peak is r·h(θ/r)
and within θ hours after it (1-r)·h(θ/(1-r)).  For h = a·D^n this is the usual
formula i_b = n·a·(θ_b/r)^(n-1), i_a = n·a·(θ_a/(1-r))^(n-1); with two
segments the hyetograph switches to the short-storm parameters near the peak.
"""

THRESHOLD_H = 1.0


class Idf:
    def __init__(self, a, n, a_short=None, n_short=None, two_segment=False, threshold_h=THRESHOLD_H):
        self.a = float(a)
        self.n = float(n)
        self.a_short = float(a if a_short is None else a_short)
        self.n_short = float(n if n_short is None else n_short)
        self.two_segment = bool(two_segment)
        self.threshold_h = float(threshold_h)

    @classmethod
    def from_settings(cls, settings):
        """Curve from scenario settings (spn_ch_a, spn_ch_n, spn_ch_a_short,
        spn_ch_n_short, lspp_two_segment); older settings have one segment."""
        settings = settings or {}
        a = settings.get("spn_ch_a", 46.0)
        n = settings.get("spn_ch_n", 0.487)
        return cls(a, n, settings.get("spn_ch_a_short", a), settings.get("spn_ch_n_short", n),
                   settings.get("lspp_two_segment", False))

    @classmethod
    def from_record(cls, record):
        """Curve stored in a manifest by ``as_dict`` (or the old "a"/"n" keys)."""
        data = (record or {}).get("idf") or {}
        if data:
            return cls(data["a"], data["n"], data.get("a_short"), data.get("n_short"),
                       data.get("two_segment", False), data.get("threshold_h", THRESHOLD_H))
        return cls(record.get("a", 46.0), record.get("n", 0.487))

    def as_dict(self):
        return {"a": self.a, "n": self.n, "a_short": self.a_short, "n_short": self.n_short,
                "two_segment": self.two_segment, "threshold_h": self.threshold_h}

    def params(self, duration_h):
        """(a, n) of the segment that applies to ``duration_h``."""
        if self.two_segment and float(duration_h) < self.threshold_h:
            return self.a_short, self.n_short
        return self.a, self.n

    def depth(self, duration_h):
        """Rain depth [mm] of a storm lasting ``duration_h`` hours."""
        duration_h = float(duration_h)
        if duration_h <= 0.0:
            return 0.0
        a, n = self.params(duration_h)
        return a * duration_h ** n

    def rectangular(self, duration_min):
        """(depth [mm], constant intensity [mm/h]) of the rectangular storm."""
        duration_h = max(float(duration_min) / 60.0, 1e-9)
        depth = self.depth(duration_h)
        return depth, depth / duration_h

    def chicago_blocks(self, duration_min, step_min, r):
        """[(t0, t1, intensity mm/h)] of the Chicago hyetograph in blocks of
        ``step_min`` minutes: the depth of every block is integrated exactly."""
        duration_min = float(duration_min)
        r = min(max(float(r), 0.05), 0.95)
        peak = duration_min * r

        def cumulative(t_min):
            """Depth [mm] fallen from the start to ``t_min``."""
            t_min = min(max(float(t_min), 0.0), duration_min)
            before = r * self.depth(peak / 60.0 / r)
            if t_min <= peak:
                return before - r * self.depth((peak - t_min) / 60.0 / r)
            return before + (1.0 - r) * self.depth((t_min - peak) / 60.0 / (1.0 - r))

        blocks = []
        t = 0
        while t < duration_min:
            t_next = min(duration_min, t + step_min)
            delta_h = cumulative(t_next) - cumulative(t)
            blocks.append((t, t_next, max(0.0, delta_h / max((t_next - t) / 60.0, 1e-9))))
            t += step_min
        return blocks

    def formula(self, lang="en"):
        """Plain-text formula, e.g. 'h = 46·D^0.487' or the two segments."""
        def one(a, n):
            return "h = {:g}·D^{:g}".format(round(a, 3), round(n, 4))
        if not self.two_segment:
            return one(self.a, self.n)
        below, above = ("D < {:g} h", "D ≥ {:g} h") if lang == "en" else ("D < {:g} h", "D ≥ {:g} h")
        return "{} ({}); {} ({})".format(one(self.a_short, self.n_short), below.format(self.threshold_h),
                                         one(self.a, self.n), above.format(self.threshold_h))

    def jump_pct(self):
        """Relative jump [%] of the depth at the threshold duration (0 with one
        segment): a large jump means the two fits do not join."""
        if not self.two_segment:
            return 0.0
        above = self.a * self.threshold_h ** self.n
        below = self.a_short * self.threshold_h ** self.n_short
        return 100.0 * (above - below) / above if above else 0.0
