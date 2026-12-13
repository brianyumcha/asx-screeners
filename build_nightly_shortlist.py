"""Builds nightly-shortlist.html: every ticker that gave a NEW signal today
on any of the after-close screeners - the evening "what do I look at
before tomorrow's open" list.

Signals (each screener's own definition, read from the result files this
same scan.yml run just wrote - no extra network calls):
  - hh: Higher-High fired on the daily timeframe this run (hh_daily). A
    fresh new-high event by definition, so it's new every day it fires.
  - breakout: Pre-Breakout base screener - VCP or accumulation range, setting
    up under its pivot or breaking out on volume (asx_breakout_results.html).
  - pullback: Pullback / Zag Zone screener (asx_pullback_results.html).
  - volume: Volume anomaly screener (asx_volume_anomaly_results.html).
  - rsi_d / rsi_w: bullish (regular) RSI divergence, daily / weekly
    (reversal-rsi.html). Bearish divergences are ignored. Not a double-up
    with Pullback, which scores HIDDEN bullish divergence (a continuation
    signal) inside its own retracement zone.

"New today" = the screener's own streak tracker says the ticker's current
streak started today (its card's "Since" stat reads "Today" - see each
screener's first_seen logic and its gap tolerance). A ticker that's been
sitting on a list for days is left out; one that dropped off and came back
after the gap tolerance counts as new again.

Rendered with dashboard_template.render_dashboard_html, same as the
screener pages: Charts/Table toggle, sector/size filters, and the
signals_present filter row (one pill per signal, multi-select = must have
all selected). Score = number of signals that fired new today x 20.

Only meaningful after a full (after-close) scan.yml run: intraday runs
don't produce the Breakout/Pullback/Volume/RSI files fresh, so scan.yml
only runs this on full_run.
"""
import json
import re

from dashboard_template import render_dashboard_html

OUTPUT = "nightly-shortlist.html"

HH_FILE = "asx_hh_results.html"
CARD_FILES = {
    "breakout": "asx_breakout_results.html",
    "pullback": "asx_pullback_results.html",
    "volume": "asx_volume_anomaly_results.html",
    "rsi": "reversal-rsi.html",
}
SIG_ORDER = ["hh", "breakout", "pullback", "volume", "rsi_d", "rsi_w"]
SIG_SHORT = {"hh": "HH", "breakout": "Breakout", "pullback": "Pullback",
             "volume": "Volume", "rsi_d": "RSI D", "rsi_w": "RSI W"}
BAR_KEYS = ("dates", "opens", "highs", "lows", "closes", "volumes")
RSI_PERIOD = 14


def load_json_data(path, varname="DATA"):
    with open(path) as f:
        html = f.read()
    m = re.search(rf"const {varname} = (.*?);\n", html)
    if not m:
        raise ValueError(f"couldn't find `const {varname} = ...;` in {path}")
    return json.loads(m.group(1))


def stat(card, label):
    for s in card.get("stats", []):
        if s.get("label") == label:
            return s.get("value")
    return None


def wilder_rsi(closes, period=RSI_PERIOD):
    out = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    avg_g, avg_l = gains / period, losses / period
    for i in range(period, len(closes)):
        if i > period:
            d = closes[i] - closes[i - 1]
            avg_g = (avg_g * (period - 1) + max(d, 0)) / period
            avg_l = (avg_l * (period - 1) + max(-d, 0)) / period
        out[i] = 100.0 if avg_l == 0 else round(100 - 100 / (1 + avg_g / avg_l), 2)
    return out


def main():
    info = {}

    def get(r):
        t = r["ticker"]
        if t not in info:
            info[t] = {"ticker": t, "sigs": {}, "bars": None, "rsi": None}
        d = info[t]
        for k in ("name", "sector", "market_cap", "price", "change_1d", "fa_badge", "ta_badge"):
            if d.get(k) in (None, "", 0) and r.get(k) not in (None, ""):
                d[k] = r[k]
        # Keep the longest bar history available (screener cards carry ~260
        # bars + volume; HH rows only ~130 and no volume).
        if r.get("closes") and (d["bars"] is None or len(r["closes"]) > len(d["bars"]["closes"])):
            d["bars"] = {k: r.get(k) or [0] * len(r["closes"]) for k in BAR_KEYS}
            if r.get("rsi"):
                d["rsi"] = r["rsi"]
        return d

    counts = {}

    for r in load_json_data(HH_FILE):
        if not r.get("hh_daily"):
            continue
        bits = [b for b in (f"{r['high_tier']} high" if r.get("high_tier") else None,
                            "OBV confirms" if r.get("obv_daily") else None) if b]
        get(r)["sigs"]["hh"] = " · ".join(bits)
        counts["hh"] = counts.get("hh", 0) + 1

    for key, path in CARD_FILES.items():
        for c in load_json_data(path):
            if stat(c, "Since") != "Today":
                continue
            if key == "rsi":
                if c.get("direction") != "bull":
                    continue
                sig = "rsi_" + ("d" if c.get("timeframe") == "daily" else "w")
                detail = f"gap {stat(c, 'RSI Gap')}"
            elif key == "volume":
                sig = key
                direction = stat(c, "Signal") or ""
                detail = f"{stat(c, 'Rel Vol')} {'▲' if 'Up' in direction else '▼' if 'Down' in direction else '·'}"
            elif key == "pullback":
                sig, detail = key, f"{stat(c, 'Retrace')}"
            else:
                sig, detail = key, f"{stat(c, 'Setup')} · {stat(c, 'Status')}"
            get(c)["sigs"][sig] = detail
            counts[sig] = counts.get(sig, 0) + 1

    print("New-today signals:", counts or "none")

    cards = []
    for d in info.values():
        if not d["bars"]:
            continue  # no chart data from any source - can't render a card
        sigs = [s for s in SIG_ORDER if s in d["sigs"]]
        labels = " · ".join(SIG_SHORT[s] for s in sigs)
        details = " · ".join(f"{SIG_SHORT[s]} {d['sigs'][s]}".strip() for s in sigs if d["sigs"][s])
        card = {
            "ticker": d["ticker"],
            "name": d.get("name") or "",
            "sector": d.get("sector") or "Other",
            "market_cap": int(d.get("market_cap") or 0),
            "price": d.get("price") or d["bars"]["closes"][-1],
            "change_1d": d.get("change_1d") or 0.0,
            "score": min(100, 20 * len(sigs)),
            "first_seen_ts": 0,
            "signals_present": sigs,
            "stats": [
                {"label": "Signals", "value": str(len(sigs))},
                {"label": "New today", "value": labels},
                {"label": "Detail", "value": details or "—"},
            ],
            "rsi": d["rsi"] or wilder_rsi(d["bars"]["closes"]),
            **d["bars"],
        }
        for k in ("fa_badge", "ta_badge"):
            if d.get(k):
                card[k] = d[k]
        cards.append(card)

    print(f"{len(cards)} ticker(s) on tonight's shortlist.")

    render_dashboard_html(
        cards,
        total_scanned=len(cards),
        title="Nightly Shortlist",
        subtitle=("Every ticker with a <b>new</b> signal today on the after-close screeners — "
                  "Higher-High, Pre-Breakout (VCP / flat top / range base), Pullback, Volume Anomaly and bullish RSI "
                  "divergence (daily / weekly). Score = signals fired × 20."),
        footer_note=("\"New\" = the ticker's streak on that screener started today; names that have "
                     "been sitting on a list are left out. HH: fresh daily Higher-High (tier, and "
                     "whether OBV confirmed). Breakout: Pre-Breakout base (VCP pullback depths or range height/length, and pivot status). "
                     "Pullback: in the 38.2–61.8% zone (retrace %). Volume: relative-volume anomaly "
                     "(▲ up / ▼ down day). RSI D/W: regular bullish RSI divergence, daily/weekly "
                     "(RSI gap). Pullback's own hidden-divergence check is a different signal. "
                     "Not financial advice."),
        out_path=OUTPUT,
        default_sort_key="score",
        default_mode="table",
    )
    print(f"Wrote {OUTPUT}.")


if __name__ == "__main__":
    main()
