"""Shared by the 11 sector index builders: the per-ticker company overview
shown as a hover tooltip on each page's ticker / company-name cells.

Blurbs come from company_blurb_cache.json (written by
build_company_blurbs.py). A ticker not in the cache yet - newly added to a
sector since the last blurb run - falls back to the first couple of
sentences of its Yahoo longBusinessSummary, so it still gets a tooltip
until build_company_blurbs.py is re-run.

Each builder appends blurb_js(...) as the LAST element of every DATA row
(index 8 on every sector page) and replaces <<<BLURB_TOOLTIP>>> in its
template with TOOLTIP_HTML. The tooltip script reads the ticker from the
row's .tk link, so the templates' render() functions don't change.
"""
import json
import re

BLURB_CACHE = "company_blurb_cache.json"

# Trailing Yahoo boilerplate that says nothing about the business.
_BOILERPLATE = re.compile(
    r"(formerly known as|changed its name|was incorporated|was founded|is (?:headquartered|based) in"
    r"|together with its subsidiaries,?\s*$)", re.IGNORECASE)
_ABBREV = {"ltd", "inc", "pty", "co", "corp", "no", "st", "mt", "dr", "mr", "u.s", "e.g", "i.e", "approx", "vs"}


def load_blurbs():
    try:
        with open(BLURB_CACHE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _sentences(text):
    out, start = [], 0
    for m in re.finditer(r"[.!?]\s+(?=[A-Z])", text):
        word = re.findall(r"[\w.]+$", text[start:m.start()])
        if word and word[0].lower().rstrip(".") in _ABBREV:
            continue
        out.append(text[start:m.end()].strip())
        start = m.end()
    tail = text[start:].strip()
    if tail:
        out.append(tail)
    return out


def yahoo_fallback(summary, max_sentences=2, max_chars=320):
    text = re.sub(r"\s+", " ", summary or "").strip()
    if not text:
        return ""
    sents = [s for s in _sentences(text) if not _BOILERPLATE.search(s)] or _sentences(text)
    picked = []
    for s in sents[:max_sentences]:
        if picked and len(" ".join(picked + [s])) > max_chars:
            break
        picked.append(s)
    out = " ".join(picked)
    if len(out) > max_chars:
        out = out[:max_chars].rsplit(" ", 1)[0] + "…"
    return out


def blurb_js(blurbs, ticker, summary=None):
    """JS string literal for the row's tooltip text. json.dumps handles
    quotes/backslashes/unicode; '<' is escaped so a summary can never
    close the page's <script> block."""
    text = blurbs.get(ticker) or yahoo_fallback(summary)
    return json.dumps(text, ensure_ascii=False).replace("<", "\\u003c")


TOOLTIP_HTML = r"""<style>
.blurb-tip{position:fixed;z-index:1000;max-width:22rem;padding:.6rem .75rem;background:var(--surface);color:var(--ink);
  border:1px solid var(--border);border-radius:8px;box-shadow:var(--shadow);font-size:.85rem;line-height:1.45;
  pointer-events:none;opacity:0;transition:opacity .12s}
.blurb-tip.show{opacity:1}
.blurb-tip b{display:block;font-family:"IBM Plex Mono",monospace;font-size:.78rem;color:var(--ink-faint);margin-bottom:.2rem}
#matBody td.cname{cursor:help}
.blurb-hint{margin:-.35rem 0 .6rem;font-size:.78rem;color:var(--ink-faint)}
@media (hover:none){.blurb-hint{display:none}}
</style>
<script>
(function(){
  const BLURBS = new Map(DATA.map(r => [r[0], r[8] || '']));
  const NAMES = new Map(DATA.map(r => [r[0], r[1] || '']));
  const tip = document.createElement('div');
  tip.className = 'blurb-tip';
  tip.setAttribute('role', 'tooltip');
  document.body.appendChild(tip);
  let timer = null, cell = null;
  function hide(){ clearTimeout(timer); timer = null; cell = null; tip.classList.remove('show'); }
  function show(td, tk){
    const text = BLURBS.get(tk);
    if(!text) return;
    tip.innerHTML = '';
    const head = document.createElement('b');
    head.textContent = 'ASX:' + tk + (NAMES.get(tk) ? ' · ' + NAMES.get(tk) : '');
    tip.appendChild(head);
    tip.appendChild(document.createTextNode(text));
    const r = td.getBoundingClientRect(), pad = 8;
    tip.style.left = '0px'; tip.style.top = '0px';
    const w = tip.offsetWidth, h = tip.offsetHeight;
    let top = r.bottom + 6;
    if(top + h > window.innerHeight - pad) top = Math.max(pad, r.top - h - 6);
    tip.style.left = Math.min(Math.max(pad, r.left), window.innerWidth - w - pad) + 'px';
    tip.style.top = top + 'px';
    tip.classList.add('show');
  }
  const controls = document.querySelector('.controls');
  if(controls){
    const hint = document.createElement('p');
    hint.className = 'blurb-hint';
    hint.textContent = 'ⓘ Hover over a ticker or company name to see what the company does.';
    controls.insertAdjacentElement('afterend', hint);
  }
  const body = document.getElementById('matBody');
  body.addEventListener('mouseover', e => {
    const td = e.target.closest('td.tk, td.cname');
    if(!td || td === cell) return;
    hide();
    const a = td.closest('tr').querySelector('td.tk a');
    if(!a) return;
    cell = td;
    timer = setTimeout(() => show(td, a.textContent.trim()), 150);
  });
  body.addEventListener('mouseout', e => {
    if(cell && !cell.contains(e.relatedTarget)) hide();
  });
  window.addEventListener('scroll', hide, true);
  document.addEventListener('click', hide);
})();
</script>"""
