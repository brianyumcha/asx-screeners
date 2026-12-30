"""Rebuilds craig-playbook.html: an entry-timing playbook for the stocks Craig
Dickson (MtM FA educator) is actively following - for each one, which of his
own timing rules gates a position, when that entry window realistically
opens, and the dated milestones (to end-2028) that open, test or close it.

Data lives in craig_playbook.json:
  {"rules": {RULE_ID: {"name", "text"}}, "stocks": [ ... ]}
Each stock follows craig_playbook_spec.md (lane, rules, entry_trigger,
window_opens, milestones[...]). The spec is also what the daily MtM job
follows when a new Craig D call changes a stock's status, so the JSON is the
single source of truth and this script only renders it - no live data.
"""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from dashboard_template import render_nav

SYDNEY_TZ = ZoneInfo("Australia/Sydney")
DATA_PATH = "craig_playbook.json"
TEMPLATE = "craig_playbook_template.html"
OUTPUT = "craig-playbook.html"

LANES = {"open", "upcoming", "wait", "hold"}
EFFECTS = {"opens", "closes", "check", "gate", "risk"}


def clean(stocks, rules):
    """Drops malformed entries instead of failing the build - a bad row from
    the daily job shouldn't take the whole page down - and reports them."""
    out, problems = [], []
    seen = set()
    for s in stocks:
        t = s.get("ticker")
        if not t or t in seen:
            problems.append(f"skipped duplicate/blank ticker {t!r}")
            continue
        if s.get("lane") not in LANES:
            problems.append(f"{t}: unknown lane {s.get('lane')!r}")
            continue
        seen.add(t)
        s["rules"] = [r for r in s.get("rules") or [] if r in rules]
        s["milestones"] = [m for m in s.get("milestones") or [] if m.get("date") and m.get("label")]
        for m in s["milestones"]:
            if m.get("effect") not in EFFECTS:
                m["effect"] = "check"
        s.setdefault("group", "Other")
        out.append(s)
    return out, problems


def main():
    data = json.load(open(DATA_PATH, encoding="utf-8"))
    rules = data["rules"]
    stocks, problems = clean(data["stocks"], rules)
    for p in problems:
        print("WARN", p)

    with open(TEMPLATE, encoding="utf-8") as f:
        template = f.read()
    for placeholder in ("<<<DATA>>>", "<<<RULES>>>", "<<<BUILD_DATE>>>", "<<<NAV_HTML>>>", "<<<COUNT>>>", "<<<TODAY_MS>>>"):
        assert placeholder in template, f"template placeholder missing: {placeholder}"

    now_syd = datetime.now(SYDNEY_TZ)
    # </ inside JSON would end the <script> block early
    js = lambda o: json.dumps(o, ensure_ascii=False).replace("</", "<\\/")
    html_out = (template
                .replace("<<<DATA>>>", js(stocks))
                .replace("<<<RULES>>>", js(rules))
                .replace("<<<BUILD_DATE>>>", now_syd.strftime("%-d %b %Y, %-I:%M%p"))
                .replace("<<<NAV_HTML>>>", render_nav(OUTPUT))
                .replace("<<<COUNT>>>", str(len(stocks)))
                .replace("<<<TODAY_MS>>>", str(int(now_syd.timestamp() * 1000))))
    with open(OUTPUT, "w", encoding="utf-8") as f:
        f.write(html_out)
    print(f"Wrote {OUTPUT}: {len(stocks)} stocks ({len(html_out)} bytes).")


if __name__ == "__main__":
    main()
