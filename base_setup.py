"""Base / breakout detection for the Pre-Breakout screener (OBV SCREENER.py).

Two kinds of base, each ending the same way - a close above the base's
resistance (the "pivot") on real volume:

  VCP   - Minervini-style volatility contraction inside an existing
          uptrend: trend template (close > SMA50 > SMA150 > SMA200, SMA200
          rising, well off the 52w low, near the 52w high), then 2+
          pullbacks inside the base, each shallower than the last, the
          final one tight, with volume drying up (required: last 10
          sessions <= 0.8x the 50-day average).
  Range - a sideways accumulation range, no prior uptrend needed (catches
          bases after a decline that the VCP trend template rejects):
          flat, height-capped range of 6 weeks-6 months, price pressing
          its upper third, more volume on up days than down days.

  Flat top - a resistance level tested 2+ times (an ascending-triangle /
          double-top retest), each pullback since holding higher, and
          price tightening just under the line - catches a base forming
          into resistance that is neither contracting (VCP) nor flat
          enough to be a Range (SHV, 2026-12-13: 5.18 / 5.17 tops, lows
          3.84 -> 4.81, coiling at 4.94).

All three also require accumulation (OBV rising through the base) and price
within PIVOT_MAX_GAP of the pivot. Status is "setting" (still below the
pivot) or "breaking" (closed above it today on >= BREAKOUT_VOL_MULT x the
50-day average volume).

Pure functions over plain lists - no I/O - so it can be run against the
shared price cache directly for calibration.
"""
import math

PIVOT_MAX_GAP = 10.0        # % below the pivot a "setting up" base may sit
BREAKOUT_VOL_MULT = 1.5     # today's volume vs 50d average for a breakout
MIN_BASE_BARS = 20          # ~4 weeks

# VCP
VCP_LOOKBACK = 126          # ~6 months to find the base's pivot high in
VCP_MIN_BASE_BARS = 15      # ~3 weeks - Minervini's own minimum
VCP_MIN_REVERSAL = 0.04     # zigzag reversal threshold floor for swing detection...
VCP_REVERSAL_ATR = 1.5      # ...or this many ATR(20)s, whichever is larger - a
                            # fixed 3% counted every wiggle as a "contraction"
                            # (calibration 2026-12-13: depth sequences like
                            # [9,5,9,8,23,10,5,...] - no base ever looked shrinking)
VCP_MIN_CONTRACTIONS = 2
VCP_RETEST = 0.05          # a new low within 5% of an earlier one is a retest of
                            # flat support (range), not a deeper contraction - was
                            # 3%, raised 2026-12-13 so a marginal undercut (SHV:
                            # 3.84 vs 3.99, 3.8%) can't turn into a merged "VCP" leg
VCP_MAX_DRYUP = 0.8        # last 10 sessions' avg volume vs the 50-day avg - a VCP's
                            # supply dries up into the final contraction. Required,
                            # not just scored (2026-12-13: KGN 1.02x / SHV 1.42x had
                            # VCP shapes on rising volume and were labelled VCP)
VCP_TOLERANCE = 1.0         # pct points - a contraction may match the previous one
                            # this closely and still count as "not expanding"
VCP_MAX_FIRST = 40.0        # % - a deeper first pullback isn't a VCP base
VCP_MAX_FINAL = 12.0        # % - the last contraction must be tight

# Flat top
FT_LOOKBACK = 126           # ~6 months to find the resistance level in
FT_TOUCH_TOL = 0.03         # a swing high within 3% of the top counts as a test
FT_FRACTAL = 5              # a swing high is the highest bar within +/- this many bars
FT_MIN_SEPARATION = 10      # tests closer than this are one test
FT_LAST_TEST_WITHIN = 40    # the latest test must be recent - the base is forming now
FT_MAX_GAP = 8.0            # % below resistance a forming flat top may sit
FT_MIN_PULLBACK = 8.0       # % - the deepest pullback between tests must be real...
FT_MIN_PULLBACK_ATR = 2.5   # ...or this many ATRs - otherwise it's a pinned stock (CWY,
                            # SDF, BRI at calibration: takeover-pinned, 0.5-1% wide)
FT_TIGHT_BARS = 10          # recent action must be tight:
FT_TIGHT_MAX = 10.0         # last FT_TIGHT_BARS sessions' range <= this %...
FT_TIGHT_ATR = 3.0          # ...or this many ATRs, whichever is larger

# Range
RANGE_WINDOWS = (120, 90, 60, 45, 30)   # longest qualifying window wins
RANGE_MIN_HEIGHT = 6.0      # % - flatter than this is a pinned stock (e.g. under a
                            # takeover offer, CWY at 1.7%), not an accumulation range
RANGE_MAX_HEIGHT = 30.0     # % from range low to range high...
RANGE_MAX_HEIGHT_ATR = 8.0  # ...or this many ATR(20)s, whichever is larger - a flat
                            # 30% rejected most small caps, whose normal daily range
                            # alone is 5-10% (383 of ~1000 liquid names at calibration)
RANGE_MAX_DRIFT = 6.0       # % - regression drift across the window ("flat"). Was 10%;
                            # tightened 2026-12-13 after ACL/AUC/ANN/EWC (all +7.9 to
                            # +8.8%) read as ranges but are slow uptrends on the chart -
                            # the clearly flat ones sat under ~5% (EGH 2.6, WQG 2.7)
RANGE_VOL_CAP = 5.0         # cap any one day at this many x the window's median volume
                            # in the up/down volume ratio - EWC's 12 Nov block trade
                            # (967M shares, ~840x normal) alone made it read 26.7x
RANGE_MAX_STEP = 0.25       # if BOTH the highs and the lows of the window's second half
                            # sit more than this fraction of the range height above the
                            # first half's, it's a stair-step trend, not a range (ACL,
                            # 2026-12-13: highs 3.39->3.55, lows 3.06->3.26 inside a
                            # 30-session "range" - a stock making new highs)
RANGE_MIN_POSITION = 0.67   # close in the top third of the range
RANGE_MIN_UPDOWN_VOL = 1.1  # up-day volume / down-day volume
RANGE_FRESH_BARS = 5        # a range's ceiling must be an established level: if the
RANGE_FRESH_TOL = 2.0       # window high was made in its last 5 sessions and sits more
                            # than max(2%, 1 ATR) above the high before them, the window
                            # ended in a breakout/run, not a range - skip it. (COH, 16 Dec
                            # 2026: ran 143.8 -> 164.2 out of a 150-157 range; the 30d
                            # window took yesterday's 164.21 as the "range high" and
                            # flagged a post-breakout pullback as setting up.)


def sma(xs, n, end=None):
    end = len(xs) if end is None else end
    if end < n:
        return None
    return sum(xs[end - n:end]) / n


def slope(xs):
    n = len(xs)
    if n < 2:
        return 0.0
    xm, ym = (n - 1) / 2, sum(xs) / n
    den = sum((i - xm) ** 2 for i in range(n))
    return sum((i - xm) * (xs[i] - ym) for i in range(n)) / den if den else 0.0


def obv_series(closes, volumes):
    out = [0.0]
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        out.append(out[-1] + (volumes[i] if d > 0 else -volumes[i] if d < 0 else 0))
    return out


def atr_pct(closes, highs, lows, n=20):
    """Average true range over the last n bars, as % of the last close."""
    if len(closes) < n + 1:
        return 0.0
    trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
           for i in range(len(closes) - n, len(closes))]
    return sum(trs) / n / closes[-1] * 100 if closes[-1] else 0.0


def contractions(highs, lows, start, end, rev=VCP_MIN_REVERSAL, with_lows=False):
    """Zigzag over bars [start, end) beginning at the pivot high (start).
    Returns the depth (%) of each successive pullback - the last entry is
    the contraction still in progress if price hasn't reversed up out of it.
    with_lows=True returns (depth, swing_low, swing_high) tuples instead."""
    depths = []
    swing_high = highs[start]
    swing_low = swing_high
    falling = True
    for i in range(start + 1, end):
        if falling:
            if lows[i] < swing_low:
                swing_low = lows[i]
            elif highs[i] >= swing_low * (1 + rev):
                depths.append(((swing_high - swing_low) / swing_high * 100, swing_low, swing_high))
                falling, swing_high = False, highs[i]
        else:
            if highs[i] > swing_high:
                swing_high = highs[i]
            elif lows[i] <= swing_high * (1 - rev):
                falling, swing_low = True, lows[i]
    if falling and swing_low < swing_high:
        depths.append(((swing_high - swing_low) / swing_high * 100, swing_low, swing_high))
    return depths if with_lows else [d[0] for d in depths]


def _status(closes, volumes, pivot):
    """'breaking' / 'setting' / None (above pivot without volume, or too far below)."""
    price = closes[-1]
    vol50 = sma(volumes, 50, len(volumes) - 1) or 0
    vol_mult = volumes[-1] / vol50 if vol50 else 0
    if price > pivot:
        return ("breaking", 0.0, vol_mult) if vol_mult >= BREAKOUT_VOL_MULT else (None, 0.0, vol_mult)
    gap = (pivot - price) / pivot * 100
    return ("setting", gap, vol_mult) if gap <= PIVOT_MAX_GAP else (None, gap, vol_mult)


def detect_vcp(closes, highs, lows, volumes):
    n = len(closes)
    if n < 221:
        return None
    price = closes[-1]
    s50, s150, s200 = sma(closes, 50), sma(closes, 150), sma(closes, 200)
    s200_prev = sma(closes, 200, n - 20)
    if not (price > s50 > s150 > s200 and s200 > s200_prev):
        return None
    lo52, hi52 = min(lows[-252:]), max(highs[-252:])
    if price < lo52 * 1.3 or price < hi52 * 0.75:
        return None

    # Pivot = highest high of the lookback, excluding today (so a breakout
    # today is measured against the base it's leaving).
    lb_start = max(0, n - 1 - VCP_LOOKBACK)
    pivot_idx = max(range(lb_start, n - 1), key=lambda i: highs[i])
    base_bars = (n - 1) - pivot_idx
    if base_bars < VCP_MIN_BASE_BARS:
        return None
    pivot = highs[pivot_idx]

    rev = max(VCP_MIN_REVERSAL, VCP_REVERSAL_ATR * atr_pct(closes, highs, lows) / 100)
    # Merge a pullback into the one before it when its low decisively
    # undercuts that earlier low - the earlier leg wasn't the bottom, so
    # together they're one deeper contraction (KGN 2026-12-13: 4.80->3.62
    # then 3.86->3.14 is really one 35% contraction, then 15%, 8% with
    # rising lows - a textbook VCP). A low that only RETESTS an earlier
    # one (within VCP_RETEST) is flat support - range behaviour, not a VCP
    # (CGS: lows 3.24/3.29/3.22/3.27 - a sideways range it reported as
    # "VCP 12/7%" before this).
    merged = []   # [swing_high, swing_low]
    for _, low, high in contractions(highs, lows, pivot_idx, n - 1, rev, with_lows=True):
        while merged and low < merged[-1][1]:
            if low >= merged[-1][1] * (1 - VCP_RETEST):
                return None
            high = merged.pop()[0]
        merged.append([high, low])
    depths = [(h - l) / h * 100 for h, l in merged]
    # Every contraction across the whole base must be no deeper than the
    # one before (within VCP_TOLERANCE) - judging only the latest run of
    # shrinking pullbacks let expanding bases through.
    if any(depths[i] > depths[i - 1] + VCP_TOLERANCE for i in range(1, len(depths))):
        return None
    if len(depths) < VCP_MIN_CONTRACTIONS:
        return None
    if depths[0] > VCP_MAX_FIRST or depths[-1] > VCP_MAX_FINAL:
        return None
    if depths[-1] > depths[0] * 0.75:
        return None   # no real contraction from first to last

    v10, v50 = sma(volumes, 10, n - 1), sma(volumes, 50, n - 1)
    if not v50 or v10 / v50 > VCP_MAX_DRYUP:
        return None

    status, gap, vol_mult = _status(closes, volumes, pivot)
    if not status:
        return None
    # Accumulation on the right side of the base only - a VCP opens with
    # its deepest pullback, so OBV measured from the pivot falls by
    # construction even when buyers are absorbing supply into the last
    # contractions (calibration: KGN 25/19/15/8%, SHV, CGS, EVT all failed
    # a whole-base OBV check despite textbook shapes).
    obv = obv_series(closes, volumes)
    if slope(obv[max(pivot_idx, n - 30):n]) <= 0:
        return None
    return {"setup": "vcp", "status": status, "pivot": pivot, "gap_pct": gap,
            "vol_mult": vol_mult, "base_bars": base_bars,
            "depths": [round(d, 1) for d in depths], "base_start": pivot_idx}


def detect_flattop(closes, highs, lows, volumes):
    n = len(closes)
    if n < FT_LOOKBACK + FT_FRACTAL + 2:
        return None
    a, b = n - 1 - FT_LOOKBACK, n - 1          # window excludes today
    top = max(highs[a:b])
    # Swing highs (fractal) close enough to the top to count as tests of it.
    tests = []
    for i in range(a + FT_FRACTAL, b):
        win = highs[max(a, i - FT_FRACTAL):min(b, i + FT_FRACTAL + 1)]
        if highs[i] >= max(win) and highs[i] >= top * (1 - FT_TOUCH_TOL):
            if tests and i - tests[-1] < FT_MIN_SEPARATION:
                if highs[i] > highs[tests[-1]]:
                    tests[-1] = i
                continue
            tests.append(i)
    # A swing high in the last FT_FRACTAL bars can't be confirmed by the
    # window above yet - still count it if it's the highest since then.
    tail = max(range(b - FT_FRACTAL, b), key=lambda i: highs[i])
    if highs[tail] >= top * (1 - FT_TOUCH_TOL) and (not tests or tail - tests[-1] >= FT_MIN_SEPARATION):
        if highs[tail] >= max(highs[tail - FT_FRACTAL:b]):
            tests.append(tail)
    if len(tests) < 2 or (b - 1) - tests[-1] > FT_LAST_TEST_WITHIN:
        return None
    # Each pullback (between tests, and since the last one) holds higher.
    pull_lows = [min(lows[tests[k] + 1:tests[k + 1]]) for k in range(len(tests) - 1)]
    if tests[-1] + 1 < b:
        pull_lows.append(min(lows[tests[-1] + 1:b]))
    if any(pull_lows[k] < pull_lows[k - 1] * 0.99 for k in range(1, len(pull_lows))):
        return None
    if (b - 1) - tests[0] < MIN_BASE_BARS:
        return None
    atr = atr_pct(closes, highs, lows)
    deepest = (top - min(pull_lows)) / top * 100
    if deepest < max(FT_MIN_PULLBACK, FT_MIN_PULLBACK_ATR * atr):
        return None
    rh, rl = max(highs[b - FT_TIGHT_BARS:b]), min(lows[b - FT_TIGHT_BARS:b])
    tight = (rh - rl) / rl * 100 if rl > 0 else 999
    if tight > max(FT_TIGHT_MAX, FT_TIGHT_ATR * atr):
        return None
    status, gap, vol_mult = _status(closes, volumes, top)
    if not status or (status == "setting" and gap > FT_MAX_GAP):
        return None
    obv = obv_series(closes, volumes)
    if slope(obv[n - 30:n]) <= 0:
        return None
    return {"setup": "flattop", "status": status, "pivot": top, "gap_pct": gap,
            "vol_mult": vol_mult, "base_bars": (n - 1) - tests[0], "tests": len(tests),
            "pull_lows": [round(x, 4) for x in pull_lows], "tight_pct": round(tight, 1),
            "base_start": tests[0]}


def detect_range(closes, highs, lows, volumes):
    n = len(closes)
    max_height = max(RANGE_MAX_HEIGHT, RANGE_MAX_HEIGHT_ATR * atr_pct(closes, highs, lows))
    for w in RANGE_WINDOWS:
        if n < w + 2:
            continue
        a, b = n - 1 - w, n - 1            # window excludes today
        hi, lo = max(highs[a:b]), min(lows[a:b])
        if lo <= 0:
            continue
        height = (hi - lo) / lo * 100
        if height > max_height or height < RANGE_MIN_HEIGHT:
            continue
        prior_hi = max(highs[a:b - RANGE_FRESH_BARS])
        if hi > prior_hi * (1 + max(RANGE_FRESH_TOL, atr_pct(closes, highs, lows)) / 100):
            continue
        mid = (hi + lo) / 2
        drift = abs(slope(closes[a:b]) * w) / mid * 100
        if drift > RANGE_MAX_DRIFT:
            continue
        m = (a + b) // 2
        step_hi = (max(highs[m:b]) - max(highs[a:m])) / (hi - lo)
        step_lo = (min(lows[m:b]) - min(lows[a:m])) / (hi - lo)
        if step_hi > RANGE_MAX_STEP and step_lo > RANGE_MAX_STEP:
            continue
        status, gap, vol_mult = _status(closes, volumes, hi)
        if not status:
            continue
        position = (closes[-1] - lo) / (hi - lo) if hi > lo else 0
        if status == "setting" and position < RANGE_MIN_POSITION:
            continue
        cap = RANGE_VOL_CAP * (sorted(volumes[a:b])[(b - a) // 2] or 1)
        up = sum(min(volumes[i], cap) for i in range(a + 1, b) if closes[i] > closes[i - 1])
        down = sum(min(volumes[i], cap) for i in range(a + 1, b) if closes[i] < closes[i - 1])
        if down and up / down < RANGE_MIN_UPDOWN_VOL:
            continue
        obv = obv_series(closes, volumes)
        if slope(obv[a:n]) <= 0:
            continue
        return {"setup": "range", "status": status, "pivot": hi, "gap_pct": gap,
                "vol_mult": vol_mult, "base_bars": w, "height_pct": round(height, 1),
                "updown_vol": round(up / down, 2) if down else None, "base_start": a}
    return None


def detect(closes, highs, lows, volumes):
    """Most specific read wins: VCP, then Flat top, then Range."""
    return (detect_vcp(closes, highs, lows, volumes)
            or detect_flattop(closes, highs, lows, volumes)
            or detect_range(closes, highs, lows, volumes))


def score(res, closes, volumes):
    """0-100: accumulation (OBV slope vs its noise over the base), volume
    dry-up (last 10d vs 50d average), and tightness (closeness to pivot, or
    breakout volume on a breakout day)."""
    n = len(closes)
    obv = obv_series(closes, volumes)
    seg = obv[res["base_start"]:n]
    mean = sum(seg) / len(seg)
    sd = math.sqrt(sum((v - mean) ** 2 for v in seg) / len(seg)) or 1
    obv_part = 40 * max(0.0, min(1.0, slope(seg) * len(seg) / sd / 4))
    v10, v50 = sma(volumes, 10, n - 1), sma(volumes, 50, n - 1)
    dry = v10 / v50 if v50 else 1
    dry_part = 30 * max(0.0, min(1.0, (1.2 - dry) / 0.7))
    if res["status"] == "breaking":
        tight_part = 30 * max(0.0, min(1.0, (res["vol_mult"] - 1) / 2))
    else:
        tight_part = 30 * max(0.0, min(1.0, 1 - res["gap_pct"] / PIVOT_MAX_GAP))
    res["dryup"] = round(dry, 2)
    return round(obv_part + dry_part + tight_part)
