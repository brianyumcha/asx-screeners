# Craig D Entry Playbook: how to update craig_playbook.json

`craig_playbook.json` (repo root) drives craig-playbook.html via build_craig_playbook.py. It holds `rules` (Craig's timing rules, don't edit casually) and `stocks` (one record per stock Craig Dickson is actively following). The page is about **when Craig's own rules say a position becomes takeable**, not a catalyst list: every milestone must say what it does to the entry decision.

## When the daily MtM job processes a Craig Dickson FA session
For every ticker in that session's summary:
1. **Already in `stocks`:** update `craig_bias`, `last_craig`, and anything the call changes: lane, `entry_trigger`, `window_opens`/`window_basis`, `craig_quote` (only a real quote), milestones (add new dated ones, fix dates he moved, set a milestone that has now happened to its outcome by editing its `detail`, e.g. "Done 14 Jan, on time"). If his view turns negative, or the thesis is dead, remove the record.
2. **Not in `stocks`:** add it only if it meets the include rule below. Name, group and stage from the summary; check `fa_catalyst_calendar.json` / `bullmap_catalysts.json` for company-stated dates.
3. **Informational / (Unchanged) mentions:** only bump `last_craig`.
4. Also sweep the whole file once per run: any stock whose `window_opens` date has passed with its opening milestone confirmed (e.g. the second clean quarterly is out) moves to `open`; a `wait`/`upcoming` stock whose gate milestone slipped gets its dates pushed and `window_basis` updated. Don't guess outcomes you haven't seen in a summary or announcement.
5. Then run `python3 build_craig_playbook.py` and commit `craig_playbook.json` + `craig-playbook.html` with the other pages.

Keep the file valid JSON (load it with python before committing). Edit with a small python script, not by hand-writing the whole file.

## Include rule
Include a stock only if Craig has an active view with timing logic: a Bullish stance, or a Neutral where he states (or his rules clearly imply) a gate such as ramp-up, waiting for a study, funding, a trial readout, a better price. Skip one-off mentions, Informational-only mentions, takeover/price-query explanations, ETFs, and negative views.

## Step 2: Craig's rulebook (use these rule ids)
- `RAMP`: never open a new position during production ramp-up (85-90% of ramp-ups hit issues). Existing holders take profit at the first-production pop, keep a small residual. Re-entry only on concrete evidence ramp-up is done: about 2 consecutive quarters near nameplate, grade/recovery at design, costs in line with the study, guidance met, no surprise raise.
- `PREPROD`: market attention builds ~6-9 months before first production, especially once financing is secured. Entry window for developers opens once funded / FID, ideally 9-12 months before first production; trim into first production (then RAMP applies).
- `VALUE3`: high-conviction entry needs (1) undervaluation, (2) a clear, dated catalyst, (3) a falling risk profile. No dated catalyst means cheap can stay cheap.
- `STUDY`: compare market cap with the study's post-tax NPV and peers at the same stage. Well below NPV with funding = entry before/around the study; market cap above NPV before a DFS is a warning (IPT collapsed on DFS).
- `RUNWAY`: check quarterly section 8 cash runway. Under ~1 quarter = raise likely, wait for it. A properly sized raise ahead of a defined catalyst is a discounted entry.
- `EXPLORE`: early explorers with no resource: trade the catalyst, small size, enter just ahead of known news flow (assays), not at the start of drilling; prefer patience for a lower price.
- `SPIKE`: after a halt/announcement spike, wait for the price to consolidate and retrace before entering.
- `BIOSTAGE`: biotech stage framework. Preclinical = not an investable near-term thesis. Phase 1 data usually isn't a catalyst (exception: repurposed drugs with prior data). Early regulatory clearances (approval to start a trial) are pump-and-fade, don't chase. After a strong readout, don't pile in: wait for the regulatory meeting / next trial design to be clear. Partnering/licensing interest is the signal to watch.
- `GROWTH`: non-resource growth/turnaround companies: revenue growth must convert to profit (opex not outgrowing revenue, guidance upgraded). Turnarounds: watch several months for evidence before getting interested.
- `FATA`: FA decides what, TA decides when: even with the window open, the entry needs a change of market structure / support on the chart.
- `SIZE`: full size only at value with high conviction; otherwise scale in, or stage entries across two catalysts.
- `AVOIDSTACK`: stacked multi-year operational risk (flooding, repeated downgrades, heavy debt, more raises) = stay out regardless of theme.

## Step 3: lane (one per stock)
- `open`: Craig's conditions look met now; the remaining step is TA timing / sizing.
- `upcoming`: window opens on a specific dated event in the next ~18 months (funding, FID, 9 months pre-production, raise, ahead of assays, after a study).
- `wait`: gated by something longer or uncertain (ramp-up, multi-year study path, trial design); give the earliest realistic date.
- `hold`: Craig holds it / thesis intact and the decision is about trimming or adding at a known event (e.g. trim into first production).

## Record shape (one entry in `stocks`)
```json
{
 "batch": "A",
 "stocks": [
  {
   "ticker": "GLN",
   "name": "Galan Lithium",
   "group": "Lithium",            // primary commodity, or "Biotech", "Medtech", "Tech", "Industrials", "Consumer", "Energy", "Financials", "Other"
   "stage": "Ramp-up",            // Explorer | Resource | Studies | Funding/FID | Construction | Ramp-up | Producer | Clinical P1 | Clinical P2 | Clinical P3 | Regulatory | Commercial | Turnaround | Growth
   "craig_bias": "Neutral",
   "last_craig": "2026-12-29",
   "lane": "wait",
   "rules": ["RAMP", "FATA"],
   "craig_quote": "We don't take a position during ramp up. It's the most difficult time.",   // only a real quote from the notes, else ""
   "thesis": "One short sentence on why Craig likes it.",
   "entry_trigger": "One or two short sentences: the concrete evidence that opens the window.",
   "window_opens": "2027-10",      // YYYY-MM (or YYYY-Qn) earliest realistic; null if open now
   "window_basis": "Two clean quarterlies at ~4,000tpa: Sep-27 quarterly (late Oct 2027) at the earliest.",
   "exit_or_trim": "Short: what Craig's rules say about taking profit, or \"\".",
   "milestones": [
     {"date": "2027-01", "label": "First LiCl shipment", "effect": "check",  "detail": "On time? size, grade", "source": "16 Dec 2026 ASX update", "confirmed": true},
     {"date": "2027-10", "label": "Sep-27 quarterly", "effect": "opens",  "detail": "2nd quarter near nameplate", "source": "Craig RAMP rule", "confirmed": false}
   ],
   "risks": ["Lithium price", "Funding the 5,200tpa expansion"],
   "sources": ["20261229 Market Mornings", "Stocktitan 16 Dec 2026"]
  }
 ],
 "dropped": [{"ticker": "PM1", "reason": "Shell seeking a project"}]
}
```
Milestone `effect` values: `opens` (entry window opens), `closes` (window shuts / take profit / thesis broken), `check` (a test that moves the decision either way), `gate` (must happen before anything else), `risk` (known date for a risk event, e.g. funding deadline, AGM vote).

Rules for milestones:
- Dates between 2027-01 and 2028-12 (a late-Dec 2026 item is fine). Use `YYYY-MM`, `YYYY-MM-DD` when exact, or `YYYY-Qn`.
- 2-6 milestones per stock. Always include the one that opens the window when there is one.
- `confirmed: true` only when a company or Craig states the timing. Derived dates (from his rules) are `confirmed: false`, and `source` says which rule.
- Never invent company facts. If a date isn't known, derive it from a rule and mark it unconfirmed, or leave it out.
- Keep text short: labels <= 6 words, detail <= 15 words.

