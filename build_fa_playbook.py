"""Rebuilds fa-entry-playbook.html: an entry-timing playbook for an FA
watchlist - for each stock, which timing rule gates a position, when that
entry window realistically opens, and the dated milestones (to end-2028)
that open, test or close it.

The source data is kept outside this (public) repo, in the private notes
folder (DATA_PATH below, overridable with FA_PLAYBOOK_DATA). It can carry
private attribution - who said what, on which call - so this script
publishes a cleaned copy: no quotes, no source lists, no people's names,
and milestone sources only when they are company announcements.

Data shape: {"rules": {RULE_ID: {"name", "text"}}, "stocks": [...]} - see
the spec next to the data file.
"""
import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from dashboard_template import render_nav

SYDNEY_TZ = ZoneInfo("Australia/Sydney")
DATA_PATH = os.environ.get(
    "FA_PLAYBOOK_DATA",
    os.path.expanduser(
        "~/Library/CloudStorage/GoogleDrive-briantam86@gmail.com/My Drive/"
        "MtM Academy - Call Summaries/FA Playbook/craig_playbook.json"
    ),
)
TEMPLATE = "fa_playbook_template.html"
OUTPUT = "fa-entry-playbook.html"

LANES = {"open", "upcoming", "wait", "hold"}
EFFECTS = {"opens", "closes", "check", "gate", "risk"}

# Anything naming a person, the academy or a specific call never reaches the
# page. PRIVATE flags it; scrub() rewrites the common phrasings and the build
# fails loudly on anything it couldn't rewrite, rather than leaking it.
PRIVATE = re.compile(
    r"\b(Craig|Dickson|Tapping|Jamie|Frank Watkins|David Bird|MtM|Mastering the Markets|"
    r"Market Mornings|FAQ Fridays|FA Scan|FA in Practice|FA call|Fundamental Analysis Scan|Live Trading Floor)\b",
)  # case-sensitive on purpose: MTM is also a ticker (Metallium)
REWRITES = [
    (r"\bCraig(?:'s)?\s+(?:own\s+)?([A-Z0-9]{3,10})(\s+rule)", r"\1\2"),
    (r"\bwith Craig Bullish now\b", "with a bullish view now"),
    (r"\bSingle-mention Craig view\b", "Single-mention view"),
    (r"\bJamie's chart trigger\b", "Chart trigger"),
    (r"\bJames back on MtM mid-January\b", "Management update mid-January"),
    (r"\bper Craig\b", "per the analyst"),
    (r"\bvs Craig's\b", "vs the analyst's"),
    (r"\bCraig had said\b", "the analyst had said"),
    (r"\bCraig thinks later\b", "the analyst thinks later"),
    (r"^Craig(?:'s)?\s+(\d{1,2}\s+[A-Z][a-z]{2}):", r"Analyst view \1:"),
    (r"(^|[.?!]\s+)Craig:\s*", r"\1Analyst view: "),
    (r"([;,]\s+)Craig:\s*", r"\1analyst view: "),
    (r"(^|[.?!]\s+)Craig's\b", r"\1The analyst's"),
    (r"(^|[.?!]\s+)Craig\b", r"\1The analyst"),
    (r"\bCraig's\b", "the analyst's"),
    (r"\bCraig\b", "the analyst"),
]


def scrub(text):
    if not isinstance(text, str):
        return text
    for pat, rep in REWRITES:
        text = re.sub(pat, rep, text)
    return text


def public_source(src):
    """Company announcements stay; anything that names a call or a person
    becomes the rule it was derived from, or disappears."""
    if not src:
        return ""
    if not PRIVATE.search(src):
        return src
    m = re.search(r"\b([A-Z0-9]{3,10}) rule\b", src)
    return f"{m.group(1)} rule (derived)" if m else ""


def clean(stocks, rules):
    out, problems, seen = [], [], set()
    for s in stocks:
        t = s.get("ticker")
        if not t or t in seen:
            problems.append(f"skipped duplicate/blank ticker {t!r}")
            continue
        if s.get("lane") not in LANES:
            problems.append(f"{t}: unknown lane {s.get('lane')!r}")
            continue
        seen.add(t)
        pub = {
            "ticker": t,
            "name": s.get("name") or "",
            "group": s.get("group") or "Other",
            "stage": s.get("stage") or "",
            "bias": s.get("craig_bias") or s.get("bias") or "",
            "last_reviewed": s.get("last_craig") or s.get("last_reviewed") or "",
            "lane": s["lane"],
            "rules": [r for r in s.get("rules") or [] if r in rules],
            "thesis": scrub(s.get("thesis")),
            "entry_trigger": scrub(s.get("entry_trigger")),
            "window_opens": s.get("window_opens"),
            "window_basis": scrub(s.get("window_basis")),
            "exit_or_trim": scrub(s.get("exit_or_trim")),
            "risks": [scrub(r) for r in s.get("risks") or []],
            "milestones": [],
        }
        for m in s.get("milestones") or []:
            if not (m.get("date") and m.get("label")):
                continue
            pub["milestones"].append({
                "date": m["date"],
                "label": scrub(m["label"]),
                "effect": m.get("effect") if m.get("effect") in EFFECTS else "check",
                "detail": scrub(m.get("detail") or ""),
                "source": public_source(m.get("source")),
                "confirmed": bool(m.get("confirmed")),
            })
        out.append(pub)
    return out, problems


def main():
    data = json.load(open(DATA_PATH, encoding="utf-8"))
    rules = data["rules"]
    stocks, problems = clean(data["stocks"], rules)
    for p in problems:
        print("WARN", p)

    leaks = sorted({m.group(0) for m in PRIVATE.finditer(json.dumps([stocks, rules]))})
    if leaks:
        raise SystemExit(f"Refusing to publish - private names still in the data: {leaks}. Add a rewrite to REWRITES.")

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
