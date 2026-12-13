"""Rebuilds industrials-index.html from scratch: reads the Industrials
category classification HH SCREENER already maintains, fetches a fresh
name/market cap/price/yield snapshot for every ticker via yfinance, and
renders the static page from industrials_index_template.html.

Runs on the same schedule as build_materials_index.py/
build_healthcare_index.py/build_energy_index.py/build_tech_index.py/
build_real_estate_index.py/build_financials_index.py/
build_staples_index.py/build_discretionary_index.py (see
.github/workflows/materials_index.yml) as its own isolated job.

Like Real Estate/Financials/Staples/Consumer Discretionary, Industrials
has no natural explorer/producer or clinical-trial lifecycle - nearly
every ticker here is already a revenue-generating engineering, freight or
services business. This index skips Stage entirely and shows dividend
yield instead - the metric that actually matters for this sector.
"""
import datetime
import json
import time

import yfinance as yf
from dashboard_template import render_nav
from company_blurb import TOOLTIP_HTML, blurb_js, load_blurbs

CATEGORY_CACHE = "industrials_category_cache.json"
TEMPLATE = "industrials_index_template.html"
OUTPUT = "industrials-index.html"


def fetch_one(ticker):
    try:
        info = yf.Ticker(ticker + ".AX").get_info()
    except Exception:
        return {"name": None, "mcap": None, "change1d": None,
                "high52w": None, "price": None, "yield": None, "summary": None}
    return {
        "name": info.get("longName") or info.get("shortName"),
        "mcap": info.get("marketCap") or info.get("nonDilutedMarketCap"),
        "change1d": info.get("regularMarketChangePercent"),
        "high52w": info.get("fiftyTwoWeekHigh"),
        "price": info.get("currentPrice") or info.get("regularMarketPrice"),
        "yield": info.get("dividendYield"),
        "summary": info.get("longBusinessSummary"),
    }


def esc_js(s):
    if not s:
        return ""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def main():
    with open(CATEGORY_CACHE) as f:
        category = json.load(f)

    rows = []
    summaries = {}
    blurbs = load_blurbs()
    total = len(category)
    for i, ticker in enumerate(sorted(category), 1):
        label = category[ticker]
        info = fetch_one(ticker)
        summaries[ticker] = info.get("summary")
        mcap = info.get("mcap")
        change1d = info.get("change1d")
        price = info.get("price")
        high52w = info.get("high52w")
        yld = info.get("yield")
        rows.append((ticker, info.get("name"), label, mcap, price, change1d, high52w, yld))
        if i % 50 == 0:
            print(f"  ...{i}/{total} fetched")
        time.sleep(0.1)

    print(f"Fetched {total} tickers.")
    resolved_count = sum(1 for r in rows if r[3] is not None)
    print(f"Resolved market cap for {resolved_count}/{total}.")

    data_lines = []
    for ticker, name, label, mcap, price, change1d, high52w, yld in rows:
        mcap_s = str(int(mcap)) if mcap else "null"
        price_s = str(price) if price is not None else "null"
        chg_s = str(round(change1d, 1)) if change1d is not None else "null"
        high52w_s = str(high52w) if high52w is not None else "null"
        # yfinance's dividendYield is already a percent (e.g. 5.3, not 0.053)
        yield_s = str(round(yld, 2)) if yld is not None else "null"
        data_lines.append(
            f'["{esc_js(ticker)}","{esc_js(name)}","{esc_js(label)}",{mcap_s},{price_s},{chg_s},{high52w_s},{yield_s},{blurb_js(blurbs, ticker, summaries.get(ticker))}]'
        )
    data_block = ",\n".join(data_lines)

    with open(TEMPLATE) as f:
        template = f.read()
    assert "<<<FULL_DATA>>>" in template, "template placeholder missing"
    assert "<<<BLURB_TOOLTIP>>>" in template, "tooltip placeholder missing"
    html = template.replace("<<<FULL_DATA>>>", data_block)
    build_date = datetime.date.today().strftime("%-d %b %Y")
    html = html.replace("<<<BUILD_DATE>>>", build_date)
    html = html.replace("<<<NAV_HTML>>>", render_nav(OUTPUT))
    html = html.replace("<<<BLURB_TOOLTIP>>>", TOOLTIP_HTML)

    with open(OUTPUT, "w") as f:
        f.write(html)
    print(f"Wrote {OUTPUT} ({len(html)} bytes).")


if __name__ == "__main__":
    main()
