"""Audit the 2026-12-13 Pre-Breakout rule changes: did they filter out good
candidates?

Reads prebreakout_audit_2026-12-11.json (snapshot taken when the rules were
rebuilt - see that file's 'note') and the shared price cache, then for every
ticker in three groups measures what happened AFTER the snapshot date:

  new          - kept by the new rules (VCP / Flat top / Range)
  legacy_only  - caught by the old rules (now Jake Pre-Breakout) but not the new
  excluded     - named examples removed by a specific rule change, with reason

Per ticker: did it break out (a close above its level on >= 1.5x its 50-day
average volume), the best close and latest close vs the snapshot close.
Level = the base pivot for new-list names, otherwise the higher of the
30-day high and (if recorded) the pivot.

Prints a JSON summary to stdout; writes nothing. Run from the repo root
after `git pull` so price_cache.parquet includes the latest sessions.
"""
import json
import statistics

import pandas as pd

import price_cache as pc

SNAPSHOT = "prebreakout_audit_2026-12-11.json"
VOL_MULT = 1.5


def outcome(cache, ticker, info, since):
    f = pc.get_ticker_frame(cache, ticker, min_days=60)
    if f is None:
        return None
    f = f.reset_index(drop=True)
    after = f.index[f["date"] > since].tolist()
    if not after:
        return None
    level = info.get("pivot") or max(info.get("high_30d") or 0, info.get("pivot") or 0)
    base_close = info["close"]
    broke = None
    for i in after:
        v50 = statistics.mean(f["volume"].iloc[max(0, i - 50):i]) or 1
        if f["close"].iloc[i] > level and f["volume"].iloc[i] >= VOL_MULT * v50:
            broke = {"date": f["date"].iloc[i].strftime("%Y-%m-%d"),
                     "close": round(float(f["close"].iloc[i]), 4),
                     "vol_mult": round(float(f["volume"].iloc[i] / v50), 2)}
            break
    closes = f["close"].iloc[after]
    return {
        "level": level,
        "sessions": len(after),
        "broke_out": broke,
        "closed_above_level": bool((closes > level).any()),
        "best_pct": round((closes.max() / base_close - 1) * 100, 1),
        "latest_pct": round((closes.iloc[-1] / base_close - 1) * 100, 1),
        "latest_date": f["date"].iloc[after[-1]].strftime("%Y-%m-%d"),
    }


def summarise(rows):
    rows = [r for r in rows if r["outcome"]]
    if not rows:
        return {"n": 0}
    o = [r["outcome"] for r in rows]
    return {
        "n": len(rows),
        "broke_out_on_volume": sum(1 for x in o if x["broke_out"]),
        "breakout_rate_pct": round(100 * sum(1 for x in o if x["broke_out"]) / len(o), 1),
        "closed_above_level": sum(1 for x in o if x["closed_above_level"]),
        "median_latest_pct": round(statistics.median(x["latest_pct"] for x in o), 1),
        "median_best_pct": round(statistics.median(x["best_pct"] for x in o), 1),
    }


def main():
    snap = json.load(open(SNAPSHOT))
    since = pd.Timestamp(snap["as_of"])
    cache = pd.read_parquet("price_cache.parquet")
    groups = {
        "new": [(t, i, i.get("setup")) for t, i in snap["new"].items()],
        "legacy_only": [(t, snap["legacy"][t], None) for t in snap["legacy_only"]],
        "excluded": [(t, i, i["reason"]) for t, i in snap["excluded"].items()],
    }
    out = {"snapshot_as_of": snap["as_of"], "latest_cache_date": cache["date"].max().strftime("%Y-%m-%d"),
           "groups": {}, "tickers": {}}
    for g, items in groups.items():
        rows = []
        for t, info, tag in items:
            rows.append({"ticker": t, "tag": tag, "outcome": outcome(cache, t, info, since)})
        out["groups"][g] = summarise(rows)
        if g == "new":
            for setup in ("vcp", "flattop", "range"):
                out["groups"][f"new_{setup}"] = summarise([r for r in rows if r["tag"] == setup])
        out["tickers"][g] = rows
    print(json.dumps(out, indent=1, default=str))


if __name__ == "__main__":
    main()
