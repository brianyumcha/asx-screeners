"""
Shared incremental price-history cache used by all three ASX screeners
(OBV SCREENER.py, PULLBACK SCREENER.py, HH SCREENER.py).

Why this exists (2026-09-01): each screener used to independently fetch
full multi-year daily history for the whole ~2000-ticker ASX universe on
EVERY run. With HH now running 5x/day, that's a huge, repeated request
volume from the same source IP - and on GitHub Actions specifically, Yahoo
Finance was silently throttling almost all of it (confirmed: a run got real
data for only 27/2037 tickers while reporting it as a normal result).

Fix: persist a single shared price-history cache (this file's
CACHE_PATH, committed back to the repo by the workflow, same pattern as
seen_tickers.json) across runs. A ticker already in the cache only needs
its trailing few days re-fetched and merged in - not its whole history -
so after the cache is warm, a run's total data pulled drops by roughly
two orders of magnitude. And since all three screeners share ONE cache,
only the first screener to run in a given job does real fetching; the
other two just read what it already refreshed.

Stores RAW (auto_adjust=False) prices only - not both raw and adjusted -
so there's one unambiguous cache format all three screeners read from.
This also matches TradingView's own default (unadjusted) chart data, and
avoids the class of dividend-adjustment phantom-breakout bug found and
fixed in HH SCREENER.py on 2026-09-01 (see that script's docstring) -
OBV/PULLBACK switched from auto_adjust=True to match, for the same reason.
"""
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd
import yfinance as yf

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(SCRIPT_DIR, "price_cache.parquet")

MAX_HISTORY_DAYS = 3 * 365 + 30   # covers HH's 3y need; OBV/Pullback just slice a shorter tail
REFRESH_TAIL_DAYS = 10            # re-fetched/merged for tickers already cached (covers weekends/holidays + late-arriving revisions)
DEPTH_SLACK_DAYS = 30             # calendar-day slack for weekends/holidays when checking cached depth is "enough"
FETCH_RETRIES = 2
FETCH_RETRY_SLEEP = 1.5


def _period_to_days(period):
    """yfinance period strings, e.g. '3y', '1y', '10d', '6mo'."""
    m = re.match(r"^(\d+)(d|mo|y)$", period)
    if not m:
        return 365
    n, unit = int(m.group(1)), m.group(2)
    return n * {"d": 1, "mo": 31, "y": 366}[unit]

CACHE_COLUMNS = ["ticker", "date", "open", "high", "low", "close", "volume"]


def load_cache():
    if os.path.exists(CACHE_PATH):
        try:
            df = pd.read_parquet(CACHE_PATH)
            if set(CACHE_COLUMNS).issubset(df.columns):
                df["date"] = pd.to_datetime(df["date"])
                return df
        except Exception:
            pass
    return pd.DataFrame(columns=CACHE_COLUMNS)


def save_cache(df):
    df.to_parquet(CACHE_PATH, index=False)


def _fetch_one(yahoo_sym, period, verbose=False):
    """verbose=True prints the actual failure reason (exception, or "empty
    dataframe, no exception") when every retry is exhausted - opt-in
    because this is called both for the ~2000-ticker bulk equity fetch
    (where ~10% failing per run is routine and printing each one would
    flood the log) and for the handful of benchmark/index symbols (where a
    failure is rare and worth seeing - a silent None here gave zero
    visibility into WHY the STW.AX benchmark fetch failed 100% of the time
    on GitHub Actions right after thousands of other .AX tickers had just
    succeeded in the same run, found 2026-09-08)."""
    df = None
    last_error = None
    for attempt in range(FETCH_RETRIES + 1):
        try:
            df = yf.Ticker(yahoo_sym).history(period=period, interval="1d", auto_adjust=False)
        except Exception as e:
            df = None
            last_error = e
        if df is not None and not df.empty:
            return df
        if attempt < FETCH_RETRIES:
            time.sleep(FETCH_RETRY_SLEEP * (attempt + 1))
    if verbose:
        if last_error is not None:
            print(f"    (fetch failed for {yahoo_sym}: {last_error})")
        elif df is not None and df.empty:
            print(f"    (fetch for {yahoo_sym} returned an empty dataframe, no exception)")
    return df


TV_BARS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tv_latest_bars.json")
TV_BARS_MAX_AGE_HOURS = 36
FORCE_TAIL_MARKER = os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), ".price_cache_tail_forced")
# Set after the first Yahoo refresh in a GitHub Actions job: the job's later
# screeners skip the Yahoo tail fetch (a re-fetch minutes later returns the
# same data) and only fetch what they genuinely lack (new tickers / not deep
# enough). Before this (Dec 2026) each of the job's 3 refreshes re-fetched
# the ~900 tickers with no bar for the day - about 18 of a 30-minute run.
# RUNNER_TEMP is per-job, so this never carries into the next run; local
# runs (no GITHUB_ACTIONS) are unaffected.
JOB_REFRESHED_MARKER = (os.path.join(os.environ["RUNNER_TEMP"], ".price_cache_job_refreshed")
                        if os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_TEMP") else None)
# Tickers already given a full-history fetch earlier in this job, with the
# depth asked for ("TICKER days" per line). Without it the ~900 tickers that
# never come back deep enough (recent listings, delisted/suspended codes)
# were re-pulled in full by every screener - 282s of Pullback's 319s on
# 17 Dec 2026. A later caller needing no deeper history skips them.
JOB_FULL_TRIED = (os.path.join(os.environ["RUNNER_TEMP"], ".price_cache_full_tried")
                  if JOB_REFRESHED_MARKER else None)


def _load_full_tried():
    tried = {}
    if JOB_FULL_TRIED and os.path.exists(JOB_FULL_TRIED):
        with open(JOB_FULL_TRIED) as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2:
                    tried[parts[0]] = max(tried.get(parts[0], 0), int(parts[1]))
    return tried


def _expected_session():
    """The ASX session a full run should have: today after ~4:15pm Sydney
    on a weekday, otherwise the previous weekday. A public holiday makes
    this a day with no bars, so the TradingView file just looks behind and
    Yahoo is used as before - safe, only slower."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Australia/Sydney"))
    d = now.date()
    if not (d.weekday() < 5 and (now.hour, now.minute) >= (16, 15)):
        d -= timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
    return pd.Timestamp(d)


def fetch_tv_bars_public(tickers=()):
    """Pull the same file the local trigger makes (format 3: last 3 daily
    bars + the known-ticker list) straight from TradingView's public scanner
    - no login, 20-minute-delayed data, which after the close is identical.
    The fallback when the user's Mac/TradingView didn't supply a current
    file. Writes TV_BARS_PATH; returns False on any failure (Yahoo then)."""
    import json
    import urllib.request
    from datetime import datetime, timezone
    from collections import Counter
    from zoneinfo import ZoneInfo
    url = "https://scanner.tradingview.com/australia/scan"
    cols = ["name", "type"] + [f"{f}[{k}]" if k else f for k in (0, 1, 2)
                               for f in ("time", "open", "high", "low", "close", "volume")]

    def scan(body):
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r).get("data") or []
    try:
        rows = scan({"filter": [{"left": "exchange", "operation": "equal", "right": "ASX"}],
                     "markets": ["australia"], "symbols": {"query": {"types": []}, "tickers": []},
                     "columns": cols, "range": [0, 8000]})
        if not rows:
            return False
        names = {r["d"][0] for r in rows}
        extra = [t for t in tickers if t not in names]
        if extra:
            rows += scan({"symbols": {"tickers": ["ASX:" + t for t in extra]}, "columns": cols})
    except Exception as e:
        print(f"   Public TradingView pull failed ({e}) - using Yahoo")
        return False
    syd = ZoneInfo("Australia/Sydney")
    bars, known = {}, set()
    for r in rows:
        d = r["d"]
        known.add(d[0])
        if d[1] not in ("stock", "fund", "dr"):
            continue
        lst = []
        for k in (2, 1, 0):
            t, o, h, l, c, v = d[2 + k * 6: 8 + k * 6]
            if t and all(isinstance(x, (int, float)) for x in (o, h, l, c)):
                lst.append({"date": datetime.fromtimestamp(t, syd).strftime("%Y-%m-%d"),
                            "o": o, "h": h, "l": l, "c": c, "v": v or 0})
        if lst:
            bars[d[0]] = lst
    session = Counter(l[-1]["date"] for l in bars.values()).most_common(1)[0][0]
    with open(TV_BARS_PATH, "w", encoding="utf-8") as f:
        json.dump({"generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                   "session": session, "source": "TradingView public scanner (20-min delayed)",
                   "format": 3, "known": sorted(known), "bars": bars}, f)
    global _TRADABLE
    _TRADABLE = "unset"
    print(f"   Public TradingView pull: {len(bars)} tickers, session {session}")
    return True


def load_tv_bars():
    """{ticker: [bar, ...] oldest first} from tv_latest_bars.json, plus the
    file's session and creation time, or ({}, None, None) if it's missing, unreadable or stale
    (>36h). Format 3 files hold the last 3 daily bars per ticker (the
    scanner's [0]/[1]/[2]); older files held just the latest one."""
    import json
    from datetime import datetime, timezone
    if not os.path.isfile(TV_BARS_PATH):
        return {}, None, None
    try:
        with open(TV_BARS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        made = datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00"))
        if (datetime.now(timezone.utc) - made).total_seconds() > TV_BARS_MAX_AGE_HOURS * 3600:
            print(f"   TradingView bars file is stale ({data['generated_at']}) - using Yahoo only")
            return {}, None, None
        bars = {}
        for t, b in data["bars"].items():
            lst = b if isinstance(b, list) else [b]
            lst = [x for x in lst if all(isinstance(x.get(k), (int, float)) for k in ("o", "h", "l", "c"))]
            if lst:
                bars[t] = lst
        return bars, pd.Timestamp(data["session"]), made
    except Exception as e:
        print(f"   Could not read {os.path.basename(TV_BARS_PATH)} ({e}) - using Yahoo only")
        return {}, None, None


_TRADABLE = "unset"
TRADABLE_MAX_AGE_DAYS = 5      # covers a weekend + Monday's intraday runs
TRADABLE_STALE_DAYS = 14       # suspended this long = dropped too


def tradable_tickers():
    """Tickers the screeners should consider: ones TradingView knows (the
    user can't chart anything else - hybrids, deferred-settlement codes and
    delisted names are dropped), minus any whose last TradingView bar is
    more than 2 weeks before the session (suspended). None = no usable list
    (file missing, older than 5 days, or pre-'known' format), so nothing is
    filtered."""
    global _TRADABLE
    if _TRADABLE != "unset":
        return _TRADABLE
    _TRADABLE = None
    import json
    from datetime import datetime, timezone
    try:
        with open(TV_BARS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        made = datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00"))
        if "known" in data and (datetime.now(timezone.utc) - made).days <= TRADABLE_MAX_AGE_DAYS:
            cutoff = (pd.Timestamp(data["session"]) - pd.Timedelta(days=TRADABLE_STALE_DAYS)).strftime("%Y-%m-%d")
            bars = data["bars"]
            _TRADABLE = {t for t in data["known"]
                         if t not in bars or (bars[t] if isinstance(bars[t], list) else [bars[t]])[-1]["date"] >= cutoff}
    except Exception:
        pass
    return _TRADABLE


def merge_tv_bars(cache, tv=None):
    """Overlay TradingView's last few daily bars per ticker.

    Added 2026-12-16: Yahoo's ASX daily bars arrive late - at 8pm only ~55%
    of tickers had the day's bar, and some it did have were early-session
    snapshots (DOW: 208k shares vs 1.74M actually traded, close 7.845 vs
    7.86, which hid a real HH breakout). The local scan trigger pulls the
    day's final bars from the user's own TradingView app (scanner request,
    one call for the whole exchange) and commits them as tv_latest_bars.json
    before dispatching the full scan.

    Only touches a ticker already in the cache, and TradingView wins on the
    dates it covers (the last 3 sessions); everything older is left alone.
    A missing, unreadable or stale (>36h) file is ignored.
    """
    bars = tv if tv is not None else load_tv_bars()[0]
    if cache.empty or not bars:
        return cache, 0
    have = set(cache["ticker"].unique())
    rows = [{"ticker": t, "date": pd.Timestamp(b["date"]), "open": b["o"], "high": b["h"], "low": b["l"],
             "close": b["c"], "volume": b.get("v") or 0}
            for t, lst in bars.items() if t in have for b in lst]
    if not rows:
        return cache, 0
    cache = pd.concat([cache, pd.DataFrame(rows)], ignore_index=True)
    cache = cache.sort_values(["ticker", "date"]).drop_duplicates(["ticker", "date"], keep="last")
    n = len({r["ticker"] for r in rows})
    print(f"   TradingView bars merged: {n} tickers")
    return cache, n


def refresh_cache(tickers, workers=15, max_history="3y"):
    """
    Ensures the on-disk cache has reasonably fresh, sufficiently-deep data
    for every ticker in `tickers`. A ticker not yet cached, OR cached but
    not going back far enough for `max_history` (e.g. OBV/Pullback only
    need 1y and might seed a ticker at that depth before HH needs 3y for
    the same ticker), gets a full `max_history` fetch; a ticker already
    cached deep enough only gets its trailing REFRESH_TAIL_DAYS re-fetched
    and merged in. Saves the updated cache back to disk before returning.

    Returns (cache_df, fetched_ok, total) - fetched_ok is how many tickers
    actually got real data back this call, for the caller's own circuit
    breaker (a healthy run should get real data for nearly all of them,
    since most only need a ~10-day tail fetch, not a full history pull).
    """
    cache = load_cache()
    needed_days = _period_to_days(max_history)
    depth_cutoff = pd.Timestamp.now().normalize() - pd.Timedelta(days=needed_days - DEPTH_SLACK_DAYS)
    earliest_by_ticker = cache.groupby("ticker")["date"].min() if not cache.empty else pd.Series(dtype="datetime64[ns]")
    latest_by_ticker = cache.groupby("ticker")["date"].max() if not cache.empty else pd.Series(dtype="datetime64[ns]")
    cache_max_date = cache["date"].max() if not cache.empty else None

    def needs_full_fetch(t):
        if t not in earliest_by_ticker.index:
            return True
        return earliest_by_ticker[t] > depth_cutoff

    def already_fresh(t):
        # All three screeners share this one cache and each calls
        # refresh_cache() independently at the start of their own run - if
        # OBV already refreshed a ticker to today's session a minute ago,
        # Pullback and HH re-requesting it too just triples the volume
        # sent to Yahoo within the same job for zero benefit (and likely
        # makes the throttling worse, not better). Skip anything that's
        # already current AND already deep enough for this caller's needs.
        if needs_full_fetch(t):
            return full_tried.get(t, 0) >= needed_days
        if cache_max_date is None or t not in latest_by_ticker.index:
            return False
        # Full (after-close) runs set PRICE_CACHE_FORCE_TAIL: an intraday HH
        # run earlier that day cached PARTIAL bars for today, which made
        # every such ticker look "fresh" so the full run never re-fetched
        # it (DOW, 16 Dec 2026, stuck on an early-session bar). Force one
        # tail re-fetch per job - the marker stops the job's later
        # screeners repeating it.
        if os.environ.get("PRICE_CACHE_FORCE_TAIL") == "1" and not os.path.exists(FORCE_TAIL_MARKER):
            return False
        if JOB_REFRESHED_MARKER and os.path.exists(JOB_REFRESHED_MARKER):
            return True
        return latest_by_ticker[t] >= cache_max_date

    full_tried = _load_full_tried()

    # TradingView covers the tail (Dec 2026): on a full run whose TV file is
    # for the current session, a ticker whose cached history reaches TV's
    # oldest bar needs nothing from Yahoo - TV's bars are merged on top.
    # Yahoo is still used for: gaps (2+ missed runs), tickers TV doesn't
    # list, new tickers, and re-basing after a split. Shallow-history and
    # dead codes get their full Yahoo re-pull once a week (Friday session)
    # instead of every run. Intraday HH runs (no FORCE_TAIL) are unchanged.
    # Intraday HH runs dispatched by the local hourly trigger (Dec 2026) carry
    # a TV file pulled minutes earlier with today's live bar - same skip
    # applies. An older file (or one for another day) leaves intraday runs on
    # Yahoo as before.
    full = os.environ.get("PRICE_CACHE_FORCE_TAIL") == "1"

    def tv_current(session, made):
        if session is None:
            return False
        if full:
            return session >= _expected_session()
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        return (session == pd.Timestamp(datetime.now(ZoneInfo("Australia/Sydney")).date())
                and (datetime.now(timezone.utc) - made).total_seconds() < 70 * 60)

    tv, tv_session, tv_made = load_tv_bars()
    use_tv = tv_current(tv_session, tv_made)
    # No current file from the user's TradingView (Mac asleep, app closed, or a
    # cron slot): fetch the public delayed feed ourselves - GitHub runs only.
    # Tried once per job (marker): if TradingView blocks or hangs, the job's
    # other screeners go straight to Yahoo instead of each waiting it out.
    tried = JOB_REFRESHED_MARKER and os.path.join(os.path.dirname(JOB_REFRESHED_MARKER), ".tv_public_tried")
    if not use_tv and tried and not os.path.exists(tried):
        open(tried, "w").close()
        if fetch_tv_bars_public(sorted(cache["ticker"].unique()) if not cache.empty else ()):
            tv, tv_session, tv_made = load_tv_bars()
            use_tv = tv_current(tv_session, tv_made)
    weekly = use_tv and full and tv_session.weekday() == 4
    split_suspect = set()
    tv_ok = set()
    if use_tv and not cache.empty:
        close_at = cache.drop_duplicates(["ticker", "date"], keep="last").set_index(["ticker", "date"])["close"]
        for t in tickers:
            lst = tv.get(t)
            if not lst or t not in latest_by_ticker.index:
                continue
            if latest_by_ticker[t] < pd.Timestamp(lst[0]["date"]):
                continue  # gap TV can't fill - Yahoo tail
            # TV's history is split-adjusted; a cached close on the same day
            # that's off by >15% means a split/consolidation (or a bad row)
            # - re-pull full history from Yahoo to re-base, as the Yahoo
            # tail's 'Stock Splits' check used to.
            bad = False
            for b in lst:
                key = (t, pd.Timestamp(b["date"]))
                # sub-cent stocks skipped: Yahoo's 0.0015 vs TV's 0.001 is tick
                # rounding, not a split
                if key in close_at.index and close_at[key] >= 0.01 and abs(b["c"] / close_at[key] - 1) > 0.15:
                    bad = True
            if bad:
                split_suspect.add(t)
            else:
                tv_ok.add(t)
    base_fresh = already_fresh

    tradable = tradable_tickers()

    def already_fresh(t):
        if tradable is not None and t not in tradable:
            return True   # not chartable on TradingView - never fetched
        if use_tv:
            if t in split_suspect:
                return full_tried.get(t, 0) >= needed_days
            if needs_full_fetch(t):
                # shallow (young listing) or dead code: weekly re-pull only,
                # and only if it's not already in the cache at all daily
                if t not in latest_by_ticker.index and t in tv:
                    return full_tried.get(t, 0) >= needed_days
                return not weekly or full_tried.get(t, 0) >= needed_days
            if t in tv_ok:
                return True
            # TV lists every live ASX stock/fund; one it doesn't list that
            # hasn't traded in a week is a dead/deferred code - weekly only
            if (t not in tv and t in latest_by_ticker.index
                    and latest_by_ticker[t] < tv_session - pd.Timedelta(days=7)):
                return not weekly or base_fresh(t)
        return base_fresh(t)

    to_fetch = [t for t in tickers if not already_fresh(t)]
    if use_tv:
        print(f"   TradingView covers {len(tv_ok)} tickers - Yahoo for {len(to_fetch)}"
              f" (split checks: {len(split_suspect)}{', weekly deep pass' if weekly else ''})")
    full_fetched = [t for t in to_fetch if needs_full_fetch(t) or t in split_suspect]

    fetched_ok = 0
    new_frames = []

    def work(t):
        yahoo_sym = t if t.endswith(".AX") else t + ".AX"
        period = max_history if needs_full_fetch(t) or t in split_suspect else f"{REFRESH_TAIL_DAYS}d"
        df = _fetch_one(yahoo_sym, period)
        # A stock split/consolidation inside the tail window (Yahoo flags it
        # via the 'Stock Splits' column .history() already returns for
        # free - no extra request) re-bases Yahoo's OWN price scale from
        # here on, but our older cached rows were fetched before the split
        # happened and are still on the old scale - merging just the tail
        # on top of them leaves a discontinuity frozen in the cache forever
        # (confirmed 2026-11-09: AUZ's 1-for-5 consolidation made every
        # pre-split close read 5x too low, so HH SCREENER's high_tier()
        # saw a trivial "12-month high" that wasn't a real breakout at
        # all). A fresh FULL history pull re-bases the whole series
        # consistently, which is what actually fixes it - so re-fetch full
        # history instead of just the tail whenever a split shows up in
        # it. Only costs an extra request for a ticker actually mid-split,
        # not on every normal run.
        if df is not None and not df.empty and "Stock Splits" in df.columns and (df["Stock Splits"] != 0).any():
            df = _fetch_one(yahoo_sym, max_history)
        return t, df

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, t): t for t in to_fetch}
        for fut in as_completed(futures):
            t, df = fut.result()
            if df is None or df.empty:
                continue
            fetched_ok += 1
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            df = df.dropna(subset=["Open", "High", "Low", "Close"])
            if df.empty:
                continue
            frame = pd.DataFrame({
                "ticker": t,
                "date": pd.to_datetime(df.index).tz_localize(None),
                "open": df["Open"].values,
                "high": df["High"].values,
                "low": df["Low"].values,
                "close": df["Close"].values,
                "volume": df["Volume"].fillna(0).values,
            })
            new_frames.append(frame)

    if new_frames:
        incoming = pd.concat(new_frames, ignore_index=True)
        # concat with incoming LAST + keep='last' on the dedupe below means a
        # freshly-fetched row always wins over a stale cached one for the
        # same ticker+date (handles corrections without a separate lookup)
        cache = pd.concat([cache, incoming], ignore_index=True)
        cache = cache.sort_values(["ticker", "date"]).drop_duplicates(["ticker", "date"], keep="last")

    if os.environ.get("PRICE_CACHE_FORCE_TAIL") == "1" and not os.path.exists(FORCE_TAIL_MARKER):
        open(FORCE_TAIL_MARKER, "w").close()
    if JOB_REFRESHED_MARKER and not os.path.exists(JOB_REFRESHED_MARKER):
        open(JOB_REFRESHED_MARKER, "w").close()
    if JOB_FULL_TRIED and full_fetched:
        with open(JOB_FULL_TRIED, "a") as f:
            f.writelines(f"{t} {needed_days}\n" for t in full_fetched)

    if split_suspect:
        # the full re-pull replaces the old-scale rows outright
        refetched = {f["ticker"].iat[0] for f in new_frames if f["ticker"].iat[0] in split_suspect}
        if refetched:
            keep = cache["ticker"].isin(refetched)
            fresh = pd.concat([f for f in new_frames if f["ticker"].iat[0] in refetched], ignore_index=True)
            cache = pd.concat([cache[~keep], fresh], ignore_index=True)
    # a split suspect whose Yahoo re-pull failed keeps its old-scale rows -
    # leave TV's bars off it so tomorrow's check flags it again
    unbased = split_suspect - {f["ticker"].iat[0] for f in new_frames}
    cache, _ = merge_tv_bars(cache, {t: l for t, l in tv.items() if t not in unbased} if use_tv else None)

    if not cache.empty:
        cutoff = pd.Timestamp.now().normalize() - pd.Timedelta(days=MAX_HISTORY_DAYS)
        cache = cache[cache["date"] >= cutoff]

    save_cache(cache)
    return cache, fetched_ok, len(tickers)


def get_ticker_frame(cache, ticker, min_days=40):
    """Returns that ticker's cached rows, sorted oldest-first, or None if
    there isn't enough history yet, or TradingView doesn't list it."""
    tradable = tradable_tickers()
    if tradable is not None and ticker not in tradable:
        return None
    sub = cache[cache["ticker"] == ticker]
    if len(sub) < min_days:
        return None
    return sub.sort_values("date").reset_index(drop=True)


def count_usable(cache, tickers, min_days=40):
    """How many of `tickers` have enough cached data to actually be used,
    regardless of whether THIS run's refresh_cache() call freshened them or
    they're relying on an earlier run's still-recent fetch. This - not
    refresh_cache()'s own fetched_ok - is what a caller's circuit breaker
    should check: a run that mostly reused good cached data because today's
    fresh fetches got throttled is still a healthy, publishable run; only a
    run where the cache itself doesn't cover the universe is broken."""
    if cache.empty:
        return 0
    counts = cache[cache["ticker"].isin(tickers)].groupby("ticker").size()
    return int((counts >= min_days).sum())
