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


def merge_tv_bars(cache):
    """Overlay the latest daily bar per ticker from TradingView.

    Added 2026-12-16: Yahoo's ASX daily bars arrive late - at 8pm only ~55%
    of tickers had the day's bar, and some it did have were early-session
    snapshots (DOW: 208k shares vs 1.74M actually traded, close 7.845 vs
    7.86, which hid a real HH breakout). The local scan trigger pulls the
    day's final bars from the user's own TradingView app (scanner request,
    one call for the whole exchange) and commits them as tv_latest_bars.json
    before dispatching the full scan.

    Only touches a ticker already in the cache (history stays Yahoo's), and
    only when the TradingView bar's date is the same as or newer than the
    ticker's latest cached date - TradingView wins on that day, everything
    older is left alone. A missing, unreadable or stale (>36h) file is
    ignored, so Yahoo is the fallback for everything.
    """
    import json
    from datetime import datetime, timezone
    if cache.empty or not os.path.isfile(TV_BARS_PATH):
        return cache, 0
    try:
        with open(TV_BARS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        made = datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00"))
        if (datetime.now(timezone.utc) - made).total_seconds() > TV_BARS_MAX_AGE_HOURS * 3600:
            print(f"   TradingView bars file is stale ({data['generated_at']}) - using Yahoo only")
            return cache, 0
        bars = data["bars"]
    except Exception as e:
        print(f"   Could not read {os.path.basename(TV_BARS_PATH)} ({e}) - using Yahoo only")
        return cache, 0
    latest = cache.groupby("ticker")["date"].max()
    rows = []
    for t, b in bars.items():
        if t not in latest.index:
            continue
        d = pd.Timestamp(b["date"])
        if d < latest[t] or not all(isinstance(b.get(k), (int, float)) for k in ("o", "h", "l", "c")):
            continue
        rows.append({"ticker": t, "date": d, "open": b["o"], "high": b["h"], "low": b["l"],
                     "close": b["c"], "volume": b.get("v") or 0})
    if not rows:
        return cache, 0
    cache = pd.concat([cache, pd.DataFrame(rows)], ignore_index=True)
    cache = cache.sort_values(["ticker", "date"]).drop_duplicates(["ticker", "date"], keep="last")
    print(f"   TradingView bars merged: {len(rows)} tickers (file {data['generated_at']})")
    return cache, len(rows)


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
    to_fetch = [t for t in tickers if not already_fresh(t)]
    full_fetched = [t for t in to_fetch if needs_full_fetch(t)]

    fetched_ok = 0
    new_frames = []

    def work(t):
        yahoo_sym = t if t.endswith(".AX") else t + ".AX"
        period = max_history if needs_full_fetch(t) else f"{REFRESH_TAIL_DAYS}d"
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

    cache, _ = merge_tv_bars(cache)

    if not cache.empty:
        cutoff = pd.Timestamp.now().normalize() - pd.Timedelta(days=MAX_HISTORY_DAYS)
        cache = cache[cache["date"] >= cutoff]

    save_cache(cache)
    return cache, fetched_ok, len(tickers)


def get_ticker_frame(cache, ticker, min_days=40):
    """Returns that ticker's cached rows, sorted oldest-first, or None if
    there isn't enough history yet."""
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
