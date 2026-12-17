"""
Decides whether the current scheduled workflow trigger should actually run,
and whether it's a "full run" (OBV + Pullback + HH) or "HH only".

GitHub Actions cron triggers are fixed UTC times — there's no native way to
say "10:30am Sydney time, DST-aware". Workaround: scan.yml registers BOTH an
AEST-times and an AEDT-times cron entry for every slot (see comments there).
At runtime, this script checks the real current Australia/Sydney UTC offset
and only lets the entry matching the *actual* current season proceed; the
other season's entry fires too (GitHub doesn't know about DST either) but
gets skipped here as a no-op.

One slot (3:30pm AEST / 4:30pm AEDT) happens to land on the same UTC cron
string in both seasons, so it's marked "always valid" below and never skipped.
"""
import os
from datetime import datetime
from zoneinfo import ZoneInfo

# cron string -> (season it belongs to, is it the full-run slot)
# season: "AEST", "AEDT", or None (valid in both seasons, no gating needed)
SLOTS = {
    "30 0 * * 1-5":  ("AEST", False),  # 10:30am AEST
    "0 3 * * 1-5":   ("AEST", False),  # 1:00pm AEST
    "30 6 * * 1-5":  ("AEST", False),  # 4:30pm AEST
    "0 7 * * 1-5":   ("AEST", True),   # 5:00pm AEST — full run
    "30 23 * * 0-4": ("AEDT", False),  # 10:30am AEDT (crosses into previous UTC day)
    "0 2 * * 1-5":   ("AEDT", False),  # 1:00pm AEDT
    "30 4 * * 1-5":  ("AEDT", False),  # 3:30pm AEDT
    "0 6 * * 1-5":   ("AEDT", True),   # 5:00pm AEDT — full run
    "30 5 * * 1-5":  (None, False),    # 3:30pm AEST == 4:30pm AEDT (same UTC instant)
}

event_name = os.environ["GITHUB_EVENT_NAME"]
schedule = os.environ.get("EVENT_SCHEDULE", "")
is_dst = datetime.now(ZoneInfo("Australia/Sydney")).dst().total_seconds() > 0
current_season = "AEDT" if is_dst else "AEST"

if event_name == "workflow_dispatch":
    # mode=hh: the local hourly HH trigger (ScanTrigger/hh_intraday.sh)
    should_run, full_run = True, os.environ.get("DISPATCH_MODE", "full") != "hh"
else:
    season, full = SLOTS.get(schedule, (None, False))
    should_run = season is None or season == current_season
    full_run = should_run and full
    # GitHub's cron can run many hours late (Dec 2026: ~18h - Monday's 5pm full
    # run started 11am Tuesday and built every screener from partial bars). A
    # late full-run slot landing in market hours would overwrite good pages, so
    # it drops to an HH/LL-only run there. The on-time full run is triggered
    # locally at 4:45pm via workflow_dispatch (launchd, ScanTrigger).
    now = datetime.now(ZoneInfo("Australia/Sydney"))
    if full_run and now.weekday() < 5 and 1000 <= now.hour * 100 + now.minute < 1640:
        full_run = False
        print(f"late full-run slot at {now:%a %H:%M} Sydney (market hours) - HH/LL only")

    # The local hourly trigger dispatches HH runs from TradingView's live bars;
    # when it ran within the last 70 min, a (usually late) cron HH slot adds
    # nothing but Yahoo's partial bars - stand down.
    if should_run and not full_run:
        try:
            import json
            with open("tv_latest_bars.json") as f:
                made = datetime.fromisoformat(json.load(f)["generated_at"].replace("Z", "+00:00"))
            age = (datetime.now(ZoneInfo("UTC")) - made).total_seconds() / 60
            if age < 70:
                should_run = False
                print(f"local hourly HH run {age:.0f} min ago - skipping this cron slot")
        except Exception:
            pass

print(f"event={event_name} schedule={schedule!r} current_season={current_season} "
      f"should_run={should_run} full_run={full_run}")

with open(os.environ["GITHUB_OUTPUT"], "a") as f:
    f.write(f"should_run={'true' if should_run else 'false'}\n")
    f.write(f"full_run={'true' if full_run else 'false'}\n")
