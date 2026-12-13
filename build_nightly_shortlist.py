"""Builds nightly-shortlist.html: every ticker that gave a NEW signal today
on any of the after-close screeners - the evening "what do I look at
before tomorrow's open" list.

Signals (each screener's own definition, read from the result files this
same scan.yml run just wrote - no extra network calls):
  - HH: Higher-High fired on the daily timeframe this run (hh_daily). A
    fresh new-high event by definition, so it's new every day it fires.
  - Breakout: OBV pre-breakout screener (asx_breakout_results.html).
  - Pullback: Pullback / Zag Zone screener (asx_pullback_results.html).
  - Volume: Volume anomaly screener (asx_volume_anomaly_results.html).
  - RSI D / RSI W: bullish RSI divergence, daily / weekly
    (reversal-rsi.html). Bearish divergences are ignored.

"New today" = the screener's own streak tracker says the ticker's current
streak started today (its card's "Since" stat reads "Today" - see each
screener's first_seen logic and its STREAK/gap tolerance). A ticker that's
been sitting on a list for days is left out; one that dropped off and came
back after the gap tolerance counts as new again.

Unlike conviction-stack.html (2+ signals, includes insider/FA), a single
fresh signal is enough to appear here - rows are ranked by how many of
these signals fired new today.

Only meaningful after a full (after-close) scan.yml run: intraday runs
don't produce the Breakout/Pullback/Volume/RSI files fresh, so scan.yml
only runs this on full_run.
"""
import datetime
import json
import re

from company_blurb import TOOLTIP_HTML, blurb_js, load_blurbs
from dashboard_template import render_nav

TEMPLATE = "nightly_shortlist_template.html"
OUTPUT = "nightly-shortlist.html"

HH_FILE = "asx_hh_results.html"
CARD_FILES = {
    "breakout": "asx_breakout_results.html",
    "pullback": "asx_pullback_results.html",
    "volume": "asx_volume_anomaly_results.html",
    "rsi": "reversal-rsi.html",
}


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


def is_new_today(card):
    return stat(card, "Since") == "Today"


def main():
    info = {}

    def get(r):
        t = r["ticker"]
        if t not in info:
            info[t] = {"name": None, "sector": None, "mcap": None, "price": None,
                       "change1d": None, "sigs": {}}
        d = info[t]
        d["name"] = d["name"] or r.get("name")
        d["sector"] = d["sector"] or r.get("sector")
        d["mcap"] = d["mcap"] or (r.get("market_cap") or None)
        d["price"] = d["price"] if d["price"] is not None else r.get("price")
        d["change1d"] = d["change1d"] if d["change1d"] is not None else r.get("change_1d")
        return d

    counts = {}

    for r in load_json_data(HH_FILE):
        if not r.get("hh_daily"):
            continue
        bits = []
        if r.get("high_tier"):
            bits.append(f"{r['high_tier']} high")
        if r.get("obv_daily"):
            bits.append("OBV confirms")
        get(r)["sigs"]["hh"] = " · ".join(bits)
        counts["hh"] = counts.get("hh", 0) + 1

    for key, path in CARD_FILES.items():
        for c in load_json_data(path):
            if not is_new_today(c):
                continue
            if key == "rsi":
                if c.get("direction") != "bull":
                    continue
                sig = "rsi_" + ("d" if c.get("timeframe") == "daily" else "w")
                detail = f"RSI gap {stat(c, 'RSI Gap')}"
            elif key == "breakout":
                sig, detail = key, f"RSI {stat(c, 'RSI')} · {stat(c, 'Gap')} below high · vol {stat(c, 'Vol')}"
            elif key == "pullback":
                sig, detail = key, f"{stat(c, 'Retrace')} retrace · RSI {stat(c, 'RSI')}"
            else:
                sig, detail = key, f"{stat(c, 'Rel Vol')} rel vol · {stat(c, 'Signal')}"
            get(c)["sigs"][sig] = detail
            counts[sig] = counts.get(sig, 0) + 1

    print("New-today signals:", counts or "none")

    blurbs = load_blurbs()
    rows = sorted(info.items(), key=lambda kv: (-len(kv[1]["sigs"]), kv[0]))
    data_lines = []
    def js(v):
        return json.dumps(v, ensure_ascii=False).replace("<", "\\u003c")

    for tk, d in rows:
        # Index 8 is the company-overview tooltip text (company_blurb.py's
        # contract for every page that uses TOOLTIP_HTML).
        fields = [
            js(tk), js(d["name"] or ""), js(d["sector"] or "Other"), js(len(d["sigs"])),
            js(sorted(d["sigs"])), js(int(d["mcap"]) if d["mcap"] else None), js(d["price"]),
            js(round(d["change1d"], 1) if d["change1d"] is not None else None),
            blurb_js(blurbs, tk), js(d["sigs"]),
        ]
        data_lines.append("[" + ",".join(fields) + "]")
    print(f"{len(rows)} ticker(s) on tonight's shortlist.")

    with open(TEMPLATE) as f:
        template = f.read()
    for ph in ("<<<FULL_DATA>>>", "<<<BLURB_TOOLTIP>>>"):
        assert ph in template, f"template placeholder {ph} missing"
    html = template.replace("<<<FULL_DATA>>>", ",\n".join(data_lines))
    html = html.replace("<<<BUILD_DATE>>>", datetime.date.today().strftime("%a %-d %b %Y"))
    html = html.replace("<<<NAV_HTML>>>", render_nav(OUTPUT))
    html = html.replace("<<<BLURB_TOOLTIP>>>", TOOLTIP_HTML)
    with open(OUTPUT, "w") as f:
        f.write(html)
    print(f"Wrote {OUTPUT} ({len(html)} bytes).")


if __name__ == "__main__":
    main()
