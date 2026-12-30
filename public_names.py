"""Keeps people's names off the public site. Several pages are built from
private call notes that name the analyst; scrub() rewrites those mentions
into neutral wording, and assert_clean() stops a build that still leaks one.
"""
import re

# Anything naming a person, the academy or a specific call never reaches the
# page. PRIVATE flags it; scrub() rewrites the common phrasings and the build
# fails loudly on anything it couldn't rewrite, rather than leaking it.
PRIVATE = re.compile(
    r"\b(Craig|Dickson|Tapping|Jamie|Frank Watkins|David Bird|MtM|Mastering the Markets|"
    r"Market Mornings|FAQ Fridays|FA Scan|FA in Practice|FA call|Fundamental Analysis Scan|Live Trading Floor)\b",
)  # case-sensitive on purpose: MTM is also a ticker (Metallium)
REWRITES = [
    (r"\bCraig's Bull Map\b", "FA Bullish Map"),
    (r"\bCraig's Bear Map\b", "FA Bearish Map"),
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
    (r"\b([Tt]he analyst(?:'s)?) Dickson('s)?\b", r"\1\2"),
]


def scrub(text):
    """Neutral wording for every mention of the analyst by name."""
    if not isinstance(text, str):
        return text
    for pat, rep in REWRITES:
        text = re.sub(pat, rep, text)
    return text



NAME_ONLY = re.compile(r"\b(Craig|Dickson)\b")


def assert_clean(text, what, pattern=NAME_ONLY):
    leaks = sorted({m.group(0) for m in pattern.finditer(text)})
    if leaks:
        raise SystemExit(f"Refusing to publish {what} - private names still in it: {leaks}. Add a rewrite to public_names.REWRITES.")
