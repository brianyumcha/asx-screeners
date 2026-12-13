"""Writes company_blurb_cache.json - a 2-3 sentence plain-English overview
of every ticker on the 11 sector index pages, shown as a hover tooltip on
each page's ticker/company-name cells (see company_blurb.py).

Each blurb is written by Claude (headless `claude -p`, same as the MtM
call-summary job) from the company's own Yahoo longBusinessSummary - a
rewrite, not a trim: Yahoo's text often buries the current business
under a legacy one (AI1/Adisyn's graphene pivot sat in sentence 4, after
its old IT-services line) or lists every product/segment. The prompt
restricts Claude to facts present in that source text, so a blurb is
only ever as current as Yahoo's summary.

The same pass sanity-checks each ticker's existing sector-page tag
(the *_cache.json classifications HH SCREENER maintains) and records
suggested corrections in blurb_tag_review.json - review those by hand
before applying them to the caches; nothing here edits a tag cache.

Only tickers missing from company_blurb_cache.json are processed, so
re-running just fills in newly-added tickers. Safe to interrupt/resume.

Usage:
  python3 build_company_blurbs.py                # fill all missing
  python3 build_company_blurbs.py --only tech    # one sector
  python3 build_company_blurbs.py --redo AI1,WOW # rewrite specific tickers
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import subprocess
import threading
import time

import yfinance as yf

SECTOR_CACHES = {
    "comms": ("comms_category_cache.json", "Communication Services"),
    "discretionary": ("discretionary_category_cache.json", "Consumer Discretionary"),
    "energy": ("energy_fuel_cache.json", "Energy"),
    "financials": ("financials_category_cache.json", "Financials"),
    "healthcare": ("healthcare_indication_cache.json", "Healthcare"),
    "industrials": ("industrials_category_cache.json", "Industrials"),
    "materials": ("materials_commodity_cache.json", "Materials"),
    "realestate": ("realestate_category_cache.json", "Real Estate"),
    "staples": ("staples_category_cache.json", "Consumer Staples"),
    "tech": ("tech_category_cache.json", "Info Tech"),
    "utilities": ("utilities_category_cache.json", "Utilities"),
}

BLURB_CACHE = "company_blurb_cache.json"
TAG_REVIEW = "blurb_tag_review.json"
SNAPSHOT = ".blurb_work/yahoo_snapshot.json"
BATCH_SIZE = 30
PARALLEL = 4

PROMPT = """You are writing hover-tooltip overviews of ASX-listed companies for an investor's sector screener website.

For EACH company below, using ONLY facts stated in its Yahoo business summary:
1. Write "blurb": 2-3 plain-English sentences (max ~60 words) on what the company does NOW.
   - Lead with the current/main business. If the summary shows a pivot or a newer focus (new segment, acquisition, renamed company), lead with that, and mention the legacy business only briefly.
   - For explorers/developers, name the commodity and the key project(s)/location(s). For biotech/medtech, name the lead product and the condition it targets.
   - You may add a few words of general explanation of a technical term (e.g. what an interconnect is), but NEVER add company-specific facts not in the summary: no revenue, stage, partner, date or number that isn't stated.
   - Drop boilerplate (incorporation year, former names, HQ suburb, "together with its subsidiaries").
   - Don't start with the full legal name; use the short name (e.g. "Adisyn", "Woolworths").
   - If the summary is empty, set blurb to "" (do not guess).
2. Check "current_tag" (the category label this {sector} sector page shows for it). Labels may be compound ("X + Y" means "also does"). If the tag clearly misdescribes the CURRENT main business per the summary, set "suggested_tag" to a better label, preferring labels from this sector's existing vocabulary: {vocab}. Use the same " + " compound form if two genuinely apply. Otherwise set "suggested_tag" to null. Only flag clear mismatches, not stylistic preferences. If you suggest one, give a short "tag_reason".

Return ONLY a JSON object, no prose, no code fences, mapping ticker -> {{"blurb": str, "suggested_tag": str|null, "tag_reason": str|null}}.

Companies:
{companies}
"""

_lock = threading.Lock()


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True, ensure_ascii=False)
    os.replace(tmp, path)


def fetch_summary(ticker):
    # Yahoo rate-limits bursts (YFRateLimitError) - back off and retry
    # rather than silently dropping the ticker. A real 404 (delisted /
    # deferred-settlement code) fails all attempts and is skipped.
    for wait in (0, 5, 20):
        time.sleep(wait)
        try:
            info = yf.Ticker(ticker + ".AX").get_info()
            break
        except Exception as e:
            if "404" in str(e):
                return None
    else:
        return None
    return {
        "name": info.get("longName") or info.get("shortName"),
        "industry": info.get("industry"),
        "summary": info.get("longBusinessSummary"),
    }


def ensure_snapshot(tickers):
    snap = load_json(SNAPSHOT, {})
    missing = [t for t in tickers if t not in snap]
    if missing:
        print(f"Fetching Yahoo summaries for {len(missing)} ticker(s)...")
        with cf.ThreadPoolExecutor(3) as ex:
            for i, (t, res) in enumerate(zip(missing, ex.map(fetch_summary, missing)), 1):
                if res is not None:
                    snap[t] = res
                if i % 100 == 0:
                    print(f"  ...{i}/{len(missing)}")
                    save_json(SNAPSHOT, snap)
        save_json(SNAPSHOT, snap)
    return snap


def sector_vocab(cache):
    labels = set()
    for v in cache.values():
        for part in v.split(" + "):
            labels.add(part.strip())
    return sorted(labels)


def parse_json_reply(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])


def run_batch(sector_key, sector_name, vocab, batch, snap, cache, blurbs, review):
    companies = []
    for t in batch:
        s = snap.get(t, {})
        companies.append(json.dumps({
            "ticker": t,
            "name": s.get("name"),
            "yahoo_industry": s.get("industry"),
            "current_tag": cache[t],
            "yahoo_summary": s.get("summary") or "",
        }, ensure_ascii=False))
    prompt = PROMPT.format(sector=sector_name, vocab="; ".join(vocab), companies="\n".join(companies))
    for attempt in range(2):
        proc = subprocess.run(["claude", "-p", "--output-format", "text"], input=prompt,
                              capture_output=True, text=True, timeout=900)
        try:
            out = parse_json_reply(proc.stdout)
            break
        except Exception:
            if attempt == 1:
                print(f"  ! {sector_key} batch {batch[0]}..{batch[-1]} failed to parse: {proc.stdout[:300]!r} {proc.stderr[:300]!r}")
                return 0
    done = 0
    with _lock:
        for t in batch:
            r = out.get(t)
            if not isinstance(r, dict):
                continue
            blurb = re.sub(r"\s+", " ", (r.get("blurb") or "")).strip()
            if blurb:
                blurbs[t] = blurb
                done += 1
            if r.get("suggested_tag") and r["suggested_tag"].strip() != cache[t].strip():
                review[t] = {"sector": sector_key, "current": cache[t],
                             "suggested": r["suggested_tag"].strip(), "reason": r.get("tag_reason")}
        save_json(BLURB_CACHE, blurbs)
        save_json(TAG_REVIEW, review)
    print(f"  {sector_key}: {batch[0]}..{batch[-1]} -> {done}/{len(batch)}")
    return done


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated sector keys: " + ",".join(SECTOR_CACHES))
    ap.add_argument("--redo", help="comma-separated tickers to rewrite even if cached")
    args = ap.parse_args()

    os.makedirs(os.path.dirname(SNAPSHOT), exist_ok=True)
    blurbs = load_json(BLURB_CACHE, {})
    review = load_json(TAG_REVIEW, {})
    redo = set(args.redo.split(",")) if args.redo else set()
    keys = args.only.split(",") if args.only else list(SECTOR_CACHES)

    jobs = []
    for key in keys:
        path, name = SECTOR_CACHES[key]
        cache = load_json(path, {})
        todo = [t for t in sorted(cache) if t not in blurbs or t in redo]
        if not todo:
            continue
        snap = ensure_snapshot(todo)
        vocab = sector_vocab(cache)
        for i in range(0, len(todo), BATCH_SIZE):
            jobs.append((key, name, vocab, todo[i:i + BATCH_SIZE], snap, cache))

    print(f"{len(jobs)} batch(es) to write.")
    with cf.ThreadPoolExecutor(PARALLEL) as ex:
        futs = [ex.submit(run_batch, *j, blurbs, review) for j in jobs]
        total = sum(f.result() for f in futs)
    print(f"Wrote {total} blurb(s). {len(blurbs)} cached total; {len(review)} tag suggestion(s) in {TAG_REVIEW}.")


if __name__ == "__main__":
    main()
