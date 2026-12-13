"""
ASX Pre-Breakout Screener
==============================
Scans every listed ASX stock for stocks that are quietly building strength
BEFORE they break out — not stocks already breaking out.

Rebuilt 2026-12-13 around actual bases (see base_setup.py for the rules
and their calibration notes). A ticker qualifies as one of two setups:

  VCP   - trend template (close > SMA50 > SMA150 > SMA200, SMA200 rising,
          30%+ off the 52w low, within 25% of the 52w high) and 2+
          contractions inside the base, each no deeper than the last, with
          rising lows, the final one <= 12%; volume drying up (10d avg <=
          0.8x 50d); OBV rising over the base's right side.
  Flat top - a resistance level tested 2+ times, each pullback since
          holding higher, price tightening within 8% under it.
  Range - flat, height-capped sideways range of 30-120 sessions (no prior
          uptrend needed), price in its top third, more volume on up days
          than down days, OBV rising through the range.

Both need price within 10% under the base's high (the pivot) - status
"Setting up" - or a close above it today on 1.5x+ the 50-day average volume
- status "Breaking out". Plus the liquidity floors: price >= 5c, market
cap >= $50M, 30-day median volume >= 50,000.

The previous criteria (rising 30d OBV, below the 30-day high, 8+ sessions
since the 60-day peak, RSI 45-70, above SMA20/50) still run on the same
scan, unchanged, and publish to the unlinked jake-pre-breakout.html page
(_legacy_criteria below; its streaks stay in seen_tickers.json).

Nothing is ever hidden: every stock that qualifies shows up every run,
tagged with a "Since" stat (how many trading days it's been continuously
flagging). Tracked in seen_tickers.json next to this script - a gap of
more than STREAK_GAP_DAYS trading days between appearances resets the
streak, since that's a new setup, not a continuation of the old one.

Usage:
    python breakout_screener.py                  # full ASX scan
    python breakout_screener.py --workers 20     # faster (more parallel threads)
    python breakout_screener.py --out results    # custom output filename
    python breakout_screener.py --tickers BHP,CBA,RIO  # scan specific tickers only

Requirements:
    pip install yfinance pandas requests tqdm
"""

import argparse
import csv
import io
import json
import math
import os
import re
import statistics
import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, date, timedelta

import pandas as pd
import requests
import yfinance as yf
import openpyxl  # required by pandas to read .xlsx files (Market Index ticker list)
import pdfplumber  # required to read a locally-supplied ASX company list PDF

import base_setup
import price_cache
import rs_utils

warnings.filterwarnings("ignore")

# Save output files next to this script, not in system32
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# ─── CONFIG ──────────────────────────────────────────────────────────────────

DEFAULT_WORKERS     = 15       # parallel threads (increase for speed, risk rate-limits)
OBV_DAYS             = 30      # OBV rising window (trading days)
LOOKBACK_DAYS        = 30      # "N-day high" window for no-breakout check (trading days)
RSI_PERIOD            = 14     # standard RSI period
RSI_MIN               = 45     # RSI floor
RSI_MAX               = 70     # RSI ceiling
SMA_SHORT             = 20     # short moving average
SMA_LONG              = 50     # long moving average
PEAK_LOOKBACK_DAYS    = 60     # window to find the "prior advance" high in, for the pause check below
MIN_DAYS_SINCE_PEAK   = 8      # a stock must have gone at least this many sessions with no new
                                # PEAK_LOOKBACK_DAYS high - distinguishes a stock that's actually
                                # pausing/basing from one still mid-trend making new highs every
                                # few days (KOA/HLS both made their 60-day high only 2-3 sessions
                                # before being flagged, despite technically sitting under the
                                # trailing-30-day high already used by LOOKBACK_DAYS below)
HISTORY_PERIOD       = "1y"    # need enough history for 50-day SMA + 30-day windows, and a 12M chart view
CHART_TRIM_BARS       = 260    # trailing bars embedded per result for the dashboard's mini charts
MIN_PRICE             = 0.05   # minimum price filter (5 cents)
MIN_MARKET_CAP        = 50_000_000  # minimum market cap ($50 million)
MIN_AVG_VOLUME         = 50_000     # filter out illiquid stocks (30-day avg daily volume)
RATE_LIMIT_SLEEP      = 0.05   # seconds between batches to avoid rate limits
# Below this fraction of tickers actually returning usable price data on a
# full-universe scan (not a --tickers test run), treat the whole run as
# broken (Yahoo Finance throttling the source IP, e.g. a GitHub Actions
# runner) rather than a real "quiet day", and abort before publishing -
# found 2026-09-01 on the HH screener's identical fetch pattern: a GitHub
# Actions run silently got real data for only 27/2037 tickers (1.3%).
MIN_FETCH_RATIO       = 0.5
MIN_UNIVERSE_FOR_CHECK = 500

# ─── COOLDOWN / SEEN-TICKER HISTORY ───────────────────────────────────────────
# Avoids re-showing a stock you already reviewed recently. A ticker only gets
# logged here if it actually appeared in your RESULTS (i.e. passed every
# criterion) - not just because the script looked at it while scanning.
HISTORY_FILENAME = 'seen_tickers_base.json'      # new base/breakout criteria
LEGACY_HISTORY_FILENAME = 'seen_tickers.json'    # Jake Pre-Breakout (old criteria) - kept so its streaks carry on

# ─── GET ASX TICKER LIST ──────────────────────────────────────────────────────

ASX_CSV_URL = (
    "https://www.asx.com.au/asx/research/ASXListedCompanies.csv"
)

# NOTE: as of 2026 the ASX's own site blocks scripted downloads of its
# ASXListedCompanies.csv, so a Market Index data-download file is used as the
# primary automated source instead - it's a real spreadsheet of ASX closing
# prices they publish each financial year-end (30 June), so it's usually only
# a few months stale rather than years. The 2020 third-party CSV mirror below
# is kept as a secondary fallback in case this one is ever unavailable.
MARKETINDEX_XLSX_URL = (
    "https://files.marketindex.com.au/files/data-downloads/30-june-2025.xlsx"
)
THIRD_PARTY_ASX_LIST_URL = (
    "https://www.asxlistedcompanies.com/uploads/csv/20200501-asx-listed-companies.csv"
)

# Hardcoded fallback list of major ASX stocks in case network fetch fails
FALLBACK_TICKERS = """
A2M,ABB,ABC,ABP,ACF,ACL,ADA,ADH,ADI,ADT,AEF,AEI,AEL,AEM,AFL,
AGE,AGF,AGI,AGY,AHG,AHX,AIA,AIM,AIS,AKE,AKP,ALC,ALK,ALL,ALQ,
ALU,ALX,AMB,AMC,AMH,AMP,AMS,AMX,ANF,ANL,ANP,ANZ,AOF,AOG,APA,
APE,APM,APT,APX,AQZ,ARB,ARF,ARG,ARI,ARQ,ARX,ASB,ASG,ASL,AST,
ASX,ATL,ATM,ATO,ATP,ATR,AUB,AUF,AUI,AUP,AUR,AUT,AVH,AVJ,AVN,
AWC,AWF,AX1,AXE,AXP,AZJ,AZL,AZS,BAL,BAP,BFG,BGA,BHP,BIN,BKL,
BKT,BKW,BLD,BLT,BLX,BMN,BNO,BOE,BOQ,BPT,BRL,BRN,BSE,BSL,BTH,
BUB,BVS,BWP,BXB,CAJ,CAR,CBL,CBO,CCX,CDX,CEL,CFO,CGF,CGL,CGS,
CHC,CHL,CIA,CIM,CIP,CIW,CKF,CLH,CLT,CMM,CMP,CMW,CNB,CNU,COE,
COH,COL,COR,CPU,CQR,CRN,CSL,CSV,CTD,CTP,CU6,CUV,CVN,CWN,CWP,
CXL,CXO,CYC,CYL,DAL,DAN,DBI,DBF,DCN,DGL,DHG,DIO,DJW,DLX,DMP,
DNK,DOW,DRE,DSE,DTC,DTL,DUB,DVP,DXC,DXS,ECF,ECX,EDE,EDV,EFG,
EGL,EHE,ELD,ELO,ELS,ELT,EMB,EMN,EML,EMR,ENE,ENL,EOL,EPD,EPW,
EQT,ERG,ERM,ESS,EVN,EVS,EVO,EWC,EXL,EXP,FAR,FBU,FCL,FDV,FEX,
FFI,FHE,FIN,FLC,FLT,FMG,FNP,FOR,FPH,FRI,GBT,GCY,GEM,GFY,GHC,
GIB,GLE,GLN,GMA,GMD,GMG,GNC,GNG,GNX,GOZ,GPT,GQG,GR1,GRR,GTK,
GTN,GUD,GXY,HAV,HCW,HDN,HEX,HFR,HHV,HIT,HLI,HLS,HMC,HMD,HML,
HNG,HOT,HPG,HRL,HRR,HTA,HUB,HVN,HXL,IAG,IBC,IDR,IEL,IFM,IFN,
IGO,ILU,IMD,INA,INR,INS,IOO,IPD,IPH,IRE,IRI,IRM,ISX,ITD,IVC,
JAN,JBH,JDO,JHG,JHX,JIN,JLG,JMS,JRV,KAR,KBC,KGN,KLA,KLL,KMD,
KRM,KSL,LAU,LBL,LCK,LFG,LGI,LKE,LLC,LLL,LNK,LOT,LPE,LRS,LRK,
LSF,LTR,LYC,LYL,MAD,MFG,MGL,MIN,MLD,MLT,MME,MMS,MNY,MOC,MQA,
MQG,MRK,MRM,MRZ,MSB,MSV,MTR,MTS,MVF,MVL,MYD,NAB,NAM,NAR,NBI,
NBL,NCK,NCM,NEC,NEA,NHF,NHT,NIC,NMT,NNW,NOV,NST,NTO,NUF,NVA,
NVX,NWH,NWL,NWS,OBL,OBM,OCA,OCL,OFX,OGC,OML,ONC,ONT,OPH,OPY,
ORG,ORI,ORL,OZL,PAC,PAI,PAN,PAR,PAT,PBH,PBP,PCK,PDL,PEK,PEV,
PGC,PGL,PGH,PHI,PKS,PLT,PLS,PMC,PNI,PNV,POW,PPM,PPT,PRN,PRO,
PTC,PTM,PVS,QAN,QBE,QIN,QOR,QUB,RBL,RDY,REA,REG,REH,RFF,RFT,
RGN,RGP,RHL,RHP,RIC,RIO,RKN,RMD,RMS,RMY,RND,RNT,ROD,ROG,RRL,
RSG,RVA,RWC,RXP,S32,SAP,SAR,SBM,SCG,SCM,SCQ,SDG,SDF,SDI,SEA,
SEK,SFR,SGF,SGH,SGM,SGP,SGR,SHL,SHM,SHO,SHV,SIG,SIP,SIQ,SKC,
SKI,SKO,SLA,SLC,SLK,SLX,SMP,SNA,SNL,SOL,SOM,SPL,SRG,SRL,SRX,
SSG,SSL,STA,STG,STN,STO,STP,SUL,SUN,SVW,SWM,SXE,SXL,SXY,SYA,
TCG,TCL,TDO,TGR,THL,TIE,TIG,TLG,TLS,TMX,TNE,TOY,TPG,TPW,TRS,
TRY,TSI,TUL,TWE,TYR,UMG,URW,VEA,VER,VGI,VHM,VIP,VML,VMY,VOC,
VUL,WAF,WAM,WAR,WBC,WDS,WEB,WES,WHC,WIA,WLD,WOR,WOW,WPL,WRM,
WRR,WTC,XAM,XRO,YAL,Z1P,ZIM
""".replace('\n', '').replace(' ', '')


LOCAL_ASX_CSV_FILENAMES = [
    'ASXListedCompanies.csv',
    'asx_listed_companies.csv',
]

LOCAL_ASX_PDF_FILENAMES = [
    'ASX_Companies.pdf',
    'asx_listed_companies.pdf',
    'ASXListedCompanies.pdf',
]

# Matches lines like "1 BHP BHP Group Ltd $63.71 -0.22% ..." or
# "23 VAS $112.52 ..." from a Market Index "List of ASX Companies" PDF export
# (Rank, optional '-' watchlist-star column, then the ticker code).
_PDF_ROW_PATTERN = re.compile(r'^(\d+)\s*-?\s*([A-Z0-9]{1,6})\b')


def _parse_asx_pdf(pdf_path):
    """
    Parse a PDF exported from Market Index's 'List of ASX Companies' page
    (https://www.marketindex.com.au/asx-listed-companies -> browser print to
    PDF). Each row looks like:
        "<rank> [-] <CODE> <Company name...> $<price> <chg%> ... <Sector> <MktCap>"
    Long company/sector names sometimes wrap onto a separate line, but that
    wrapped text never starts with a rank number, so matching on lines that
    start with "<digits> <CODE>" and contain a '$' reliably isolates each
    company row without depending on the wrapped text.
    """
    tickers = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ''
            for line in text.split('\n'):
                line = line.strip()
                m = _PDF_ROW_PATTERN.match(line)
                if m and '$' in line:
                    tickers.append(m.group(2).upper())
    # de-duplicate while preserving order
    seen = set()
    unique = []
    for t in tickers:
        if t not in seen:
            seen.add(t)
            unique.append(t)
    return unique


def _parse_asx_csv_text(csv_text):
    """Parse the ASX 'ASXListedCompanies.csv' format and return a ticker list."""
    lines = csv_text.splitlines()
    start = 0
    for i, line in enumerate(lines):
        if 'ASX code' in line or 'Company name' in line:
            start = i
            break
    df = pd.read_csv(io.StringIO('\n'.join(lines[start:])))
    col = [c for c in df.columns if 'code' in c.lower() or 'asx' in c.lower()]
    if not col:
        return []
    tickers = df[col[0]].dropna().astype(str).str.strip().str.upper().tolist()
    tickers = [t for t in tickers if len(t) <= 5 and t.isalpha()]
    return tickers


def _find_ticker_column(columns):
    """Find the most likely 'ASX code / ticker' column name from a list of
    column names, trying a few common variants."""
    candidates = ['asx code', 'code', 'ticker', 'asx ticker', 'symbol']
    lower_map = {str(c).strip().lower(): c for c in columns}
    for cand in candidates:
        if cand in lower_map:
            return lower_map[cand]
    # fallback: any column containing 'code' or 'ticker' or 'symbol'
    for lc, orig in lower_map.items():
        if 'code' in lc or 'ticker' in lc or 'symbol' in lc:
            return orig
    return None


# Populated as a side effect of get_asx_tickers() when the SeaBee source
# succeeds (it already returns industry per ticker, previously discarded).
# analyse_ticker() reads this via get_sector_map() instead of paying for a
# slow, unreliable per-ticker yfinance .info call for every result.
_SECTOR_MAP_CACHE = {}
_NAME_MAP_CACHE = {}


def get_sector_map():
    return _SECTOR_MAP_CACHE


def get_name_map():
    return _NAME_MAP_CACHE


def get_asx_tickers():
    """
    Get the full ASX ticker list, trying sources in this order:
      1. A local PDF next to this script (see README - export it yourself
         from Market Index's "List of ASX Companies" page via your browser's
         Print > Save as PDF. Since your browser renders the live page, this
         is genuinely the most current source available, and doesn't depend
         on any site allowing scripted downloads.)
      2. A local CSV file next to this script, if you've placed one there
      3. Live fetch from the ASX website (as of 2026 this is blocked by ASX's
         own bot protection, but kept here in case that changes)
      4. A Market Index year-end data file (usually only a few months stale)
      5. A third-party mirror of the ASX company list (dated ~2020 but covers
         the vast majority of tickers - delisted ones are auto-skipped later)
      6. A hardcoded list of ~550 major ASX tickers (last resort - NOT the
         full market)
    """
    print("📋 Fetching ASX ticker list...")

    # 1. Local PDF export (most current - captures live rendered page data)
    for fname in LOCAL_ASX_PDF_FILENAMES:
        local_path = os.path.join(SCRIPT_DIR, fname)
        if os.path.isfile(local_path):
            try:
                tickers = _parse_asx_pdf(local_path)
                if len(tickers) > 500:
                    print(f"  ✓ Loaded {len(tickers)} tickers from local PDF: {fname}")
                    return tickers
                else:
                    print(f"  ⚠ Local PDF {fname} only yielded {len(tickers)} tickers - skipping")
            except Exception as e:
                print(f"  ⚠ Failed to read local PDF {fname}: {e}")

    # 2. Local CSV file (works around ASX's bot blocking)
    for fname in LOCAL_ASX_CSV_FILENAMES:
        local_path = os.path.join(SCRIPT_DIR, fname)
        if os.path.isfile(local_path):
            try:
                with open(local_path, 'r', encoding='utf-8-sig') as f:
                    tickers = _parse_asx_csv_text(f.read())
                if len(tickers) > 100:
                    print(f"  ✓ Loaded {len(tickers)} tickers from local file: {fname}")
                    return tickers
            except Exception as e:
                print(f"  ⚠ Failed to read local {fname}: {e}")

  # 3. SeaBee Custom API (JSON)
    try:
        api_url = "https://marketdata.seabee.me/api.php?action=asx_companies_list"
        headers = {"X-API-Key": "deeznuts"}
        
        r = requests.get(api_url, headers=headers, timeout=15)
        if r.status_code == 200:
            json_resp = r.json()
            
            # Verify the API returned a success flag and has the expected data structure
            if json_resp.get("success") and "data" in json_resp and "companies" in json_resp["data"]:
                # The tickers (like "BHP" or "14D") are the keys in the 'companies' dictionary
                raw_tickers = json_resp["data"]["companies"].keys()
                
                # Clean the list (allows alphanumeric codes up to 5 characters)
                tickers = [str(t).strip().upper() for t in raw_tickers if len(str(t).strip()) <= 5 and str(t).strip().isalnum()]

                if len(tickers) > 500:
                    print(f"  ✓ Fetched {len(tickers)} tickers from SeaBee API!")
                    for raw_t, c_info in json_resp["data"]["companies"].items():
                        t = str(raw_t).strip().upper()
                        industry = (c_info or {}).get("industry") or "Other"
                        _SECTOR_MAP_CACHE[t] = rs_utils.SECTOR_MAP.get(industry, "Other")
                        _NAME_MAP_CACHE[t] = (c_info or {}).get("name") or t
                    return tickers
            else:
                print("  ⚠ SeaBee API returned an unexpected JSON structure.")
        else:
            print(f"  ⚠ SeaBee API returned status {r.status_code}")
    except Exception as e:
        print(f"  ⚠ SeaBee API fetch failed: {e}")

    # 4. Market Index year-end xlsx (usually just a few months stale)
    try:
        r = requests.get(MARKETINDEX_XLSX_URL, timeout=20, headers={'User-Agent': 'Mozilla/5.0'})
        if r.status_code == 200:
            xbytes = io.BytesIO(r.content)
            # Try every sheet in the workbook until one yields a usable ticker column
            xls = pd.ExcelFile(xbytes)
            for sheet in xls.sheet_names:
                try:
                    df = xls.parse(sheet)
                except Exception:
                    continue
                col = _find_ticker_column(df.columns)
                if not col:
                    continue
                tickers = df[col].dropna().astype(str).str.strip().str.upper().tolist()
                tickers = [t for t in tickers if 1 <= len(t) <= 5 and t.isalnum()]
                if len(tickers) > 500:
                    print(f"  ✓ Fetched {len(tickers)} tickers from Market Index (30 Jun 2025 data)")
                    return tickers
            print(f"  ⚠ Market Index file downloaded but no usable ticker column found")
        else:
            print(f"  ⚠ Market Index file returned status {r.status_code}")
    except Exception as e:
        print(f"  ⚠ Market Index fetch failed: {e}")

    # 5. Third-party mirror of the ASX company list
    try:
        r = requests.get(THIRD_PARTY_ASX_LIST_URL, timeout=15, headers={'User-Agent': 'Mozilla/5.0'})
        if r.status_code == 200:
            lines = r.text.splitlines()
            # This file's header row starts with "Code,Company,Sector,..."
            start = 0
            for i, line in enumerate(lines):
                if line.strip().startswith('Code,'):
                    start = i
                    break
            df = pd.read_csv(io.StringIO('\n'.join(lines[start:])))
            col = [c for c in df.columns if c.strip().lower() == 'code']
            if col:
                tickers = df[col[0]].dropna().astype(str).str.strip().str.upper().tolist()
                tickers = [t for t in tickers if len(t) <= 5 and t.isalnum()]
                if len(tickers) > 500:
                    print(f"  ✓ Fetched {len(tickers)} tickers from third-party ASX list")
                    print(f"    (Note: this list is dated - delisted tickers are auto-skipped")
                    print(f"    during scanning, so this just means a few extra 'no data found'")
                    print(f"    lines below, not an error.)")
                    return tickers
        else:
            print(f"  ⚠ Third-party ASX list returned status {r.status_code}")
    except Exception as e:
        print(f"  ⚠ Third-party ASX list fetch failed: {e}")

    tickers = [t.strip() for t in FALLBACK_TICKERS.split(',') if t.strip()]
    print(f"  ⚠ Using built-in list of only {len(tickers)} major ASX tickers")
    print(f"    (This is NOT the full ASX. For a full scan, download the official")
    print(f"    ASX company list from your browser and save it next to this script")
    print(f"    as 'ASXListedCompanies.csv' - see README for instructions.)")
    return tickers


# ─── INDICATORS ───────────────────────────────────────────────────────────────

def calc_obv(closes, volumes):
    """Calculate On-Balance Volume series."""
    obv = [0]
    for i in range(1, len(closes)):
        if closes[i] > closes[i - 1]:
            obv.append(obv[-1] + volumes[i])
        elif closes[i] < closes[i - 1]:
            obv.append(obv[-1] - volumes[i])
        else:
            obv.append(obv[-1])
    return obv


def linear_slope(arr):
    """Return linear regression slope of array."""
    n = len(arr)
    if n < 2:
        return 0
    x_mean = (n - 1) / 2
    y_mean = sum(arr) / n
    num = sum((i - x_mean) * (arr[i] - y_mean) for i in range(n))
    den = sum((i - x_mean) ** 2 for i in range(n))
    return num / den if den != 0 else 0


def obv_score(obv_series, price_series, window=30):
    """
    Score OBV strength 0-100. Same formula as the original OBV screener,
    just applied over a 30-day window instead of 10.
    """
    if len(obv_series) < window:
        return 0

    obv_w = obv_series[-window:]
    slope = linear_slope(obv_w)

    mean = sum(obv_w) / len(obv_w)
    variance = sum((v - mean) ** 2 for v in obv_w) / len(obv_w)
    std = math.sqrt(variance) if variance > 0 else 1

    norm_slope = (slope / std) * 50

    p_chg = (price_series[-1] - price_series[-window]) / (abs(price_series[-window]) + 1e-9)
    o_chg = (obv_w[-1] - obv_w[0]) / (abs(obv_w[0]) + 1)
    divergence = 0
    if o_chg > 0.05 and p_chg < 0.01:
        divergence = 20
    elif o_chg > 0.02 and p_chg < 0.05:
        divergence = 10

    accel = 0
    if len(obv_series) >= window + 5:
        short_slope = linear_slope(obv_series[-5:])
        if short_slope > slope * 1.1:
            accel = 10

    raw = 40 + norm_slope + divergence + accel
    return max(0, min(100, round(raw)))


def calc_rsi(closes, period=14):
    """Standard Wilder's RSI."""
    if len(closes) < period + 1:
        return None

    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains  = [d if d > 0 else 0 for d in deltas]
    losses = [-d if d < 0 else 0 for d in deltas]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def calc_sma(closes, period):
    if len(closes) < period:
        return None
    return sum(closes[-period:]) / period


# ─── ANALYSE A SINGLE STOCK ───────────────────────────────────────────────────

def _legacy_criteria(closes, highs, volumes, obv_days, lookback_days):
    """The pre-2026-12-13 Pre-Breakout rules, verbatim - now published as the
    unlinked Jake Pre-Breakout page. Returns its metrics, or None if the
    ticker doesn't pass."""
    price = closes[-1]
    # ── Criterion: Rising OBV over 30 days ────────────────────────────
    obv = calc_obv(closes, volumes)
    obv_window = obv[-obv_days:]
    obv_slope = linear_slope(obv_window)
    if obv_slope <= 0:
        return None

    score = obv_score(obv, closes, window=obv_days)

    # ── Criterion: Price has NOT broken the 30-day high ──────────────
    n_day_high = max(highs[-(lookback_days + 1):-1])
    if price >= n_day_high:
        return None

    gap_pct = (n_day_high - price) / n_day_high * 100  # info column only

    # ── Criterion: at least MIN_DAYS_SINCE_PEAK sessions since the
    # prior advance's own high - confirms an actual pause/base is
    # forming, not a stock still making fresh highs every few days.
    # The check above only asks "is price under its 30-day high right
    # now," which a stock satisfies the instant it pulls back even
    # one cent the day after printing that high - true of a name
    # that broke out violently days ago just as much as one that's
    # been quietly basing for weeks. This looks further back
    # (PEAK_LOOKBACK_DAYS, long enough to span the prior advance into
    # the base) and requires real time to have passed since that
    # peak, not just a down day or two.
    peak_window = highs[-PEAK_LOOKBACK_DAYS:]
    peak_idx = max(range(len(peak_window)), key=lambda i: peak_window[i])
    days_since_peak = len(peak_window) - 1 - peak_idx
    if days_since_peak < MIN_DAYS_SINCE_PEAK:
        return None

    # ── Criterion: RSI between 45 and 70 ──────────────────────────────
    rsi = calc_rsi(closes, period=RSI_PERIOD)
    if rsi is None or not (RSI_MIN <= rsi <= RSI_MAX):
        return None

    # ── Criterion: price above 20-day and 50-day SMA ──────────────────
    sma20 = calc_sma(closes, SMA_SHORT)
    sma50 = calc_sma(closes, SMA_LONG)
    if sma20 is None or sma50 is None:
        return None
    if price <= sma20 or price <= sma50:
        return None

    obv_chg_pct = (obv_window[-1] - obv_window[0]) / (abs(obv_window[0]) + 1) * 100
    return {
        'obv_score':    score,
        'obv_chg_pct':  round(obv_chg_pct, 1),
        'rsi':          round(rsi, 1),
        'sma20':        round(sma20, 4),
        'sma50':        round(sma50, 4),
        'thirty_day_high': round(n_day_high, 4),
        'gap_pct':      round(gap_pct, 2),
        'days_since_peak': days_since_peak,
    }


def analyse_ticker(ticker_raw, ticker_frame, obv_days=OBV_DAYS, lookback_days=LOOKBACK_DAYS, latest_date=None, sector_map=None, name_map=None):
    """
    Apply screening criteria to an already-fetched price_cache frame (see
    that module - all three screeners share one cache now, refreshed once
    up front, so this function only does the (much lighter) market-cap/
    sector lookups over the network, not the price history itself).
    Returns dict or None if the ticker doesn't pass.

    Raw (auto_adjust=False) prices, matching HH SCREENER.py's fix - see
    price_cache.py's docstring for why.
    """
    sym = ticker_raw.upper().strip()
    yahoo_sym = sym if sym.endswith('.AX') else sym + '.AX'

    try:
        ticker_obj = yf.Ticker(yahoo_sym)

        try:
            info = ticker_obj.fast_info
            market_cap = getattr(info, 'market_cap', None) or 0
        except Exception:
            market_cap = 0

        if market_cap and market_cap < MIN_MARKET_CAP:
            return None

        min_needed = max(obv_days + 5, lookback_days + 5, SMA_LONG + 5, PEAK_LOOKBACK_DAYS + 5)
        if ticker_frame is None or len(ticker_frame) < min_needed:
            return None

        # Same staleness guard as HH SCREENER.py (added there 2026-09-02,
        # ported here after the same bug pattern showed up in Pullback via
        # SUN - a stale-cache signal genuinely valid as of its last cached
        # session, but price had already moved on by the time this ran).
        if latest_date is not None and ticker_frame["date"].iloc[-1] < latest_date:
            return None

        closes  = ticker_frame['close'].tolist()
        opens   = ticker_frame['open'].tolist()
        highs   = ticker_frame['high'].tolist()
        lows    = ticker_frame['low'].tolist()
        volumes = ticker_frame['volume'].tolist()
        dates   = [d.strftime('%Y-%m-%d') for d in ticker_frame['date'].tolist()]

        price = closes[-1]

        # Filter: price >= 5 cents
        if price < MIN_PRICE:
            return None

        # Filter: market cap >= $50M (fallback via shares outstanding)
        if market_cap == 0:
            try:
                shares = getattr(info, 'shares', None) or 0
                market_cap = shares * price if shares else 0
            except Exception:
                market_cap = 0
        if market_cap > 0 and market_cap < MIN_MARKET_CAP:
            return None

        # Filter: 30-day volume >= 50,000. Median, not mean: a single spike
        # day (a stock otherwise dead most of the month) can drag a 30-day
        # AVERAGE above threshold even when it barely trades - found
        # 2026-09-02 on HH SCREENER.py's identical filter (RAU: mean
        # 49,659 cleared its 20,000 filter; median 0, since 16 of its last
        # 30 days had zero volume). avg_vol (the true mean) is kept too,
        # only for the displayed stat below - the threshold check uses the
        # median.
        avg_vol = sum(volumes[-30:]) / min(30, len(volumes))
        median_vol = statistics.median(volumes[-30:])
        if median_vol < MIN_AVG_VOLUME:
            return None

        # ── Setups: new base/breakout read, and the old criteria (Jake) ───
        base = base_setup.detect(closes, highs, lows, volumes)
        legacy = _legacy_criteria(closes, highs, volumes, obv_days, lookback_days)
        if not base and not legacy:
            return None

        # ── Extra info metrics ─────────────────────────────────────────────
        prev_close = closes[-2]
        change_1d = (price - prev_close) / prev_close * 100

        vol_today = volumes[-1]
        vol_avg20 = sum(volumes[-20:]) / min(20, len(volumes))
        vol_ratio = vol_today / (vol_avg20 + 1)

        # Prefer the bulk SeaBee-derived sector map (already fetched once for
        # the whole universe, keyed by clean GICS-style sector names via
        # SECTOR_MAP) over yfinance's full .info scrape, which is much
        # slower than fast_info and was silently failing/returning nothing
        # useful often enough that every result ended up tagged "Other".
        sector = (sector_map or {}).get(sym)
        if not sector:
            try:
                sector = ticker_obj.info.get('sector') or 'Other'
            except Exception:
                sector = 'Other'

        name = (name_map or {}).get(sym)
        if not name:
            try:
                name = ticker_obj.info.get('longName') or ticker_obj.info.get('shortName') or sym
            except Exception:
                name = sym

        trim = slice(-CHART_TRIM_BARS, None)

        common = {
            'ticker':       sym,
            'name':         name,
            'sector':       sector,
            'price':        round(price, 4),
            'market_cap':   int(market_cap) if market_cap else 0,
            'change_1d':    round(change_1d, 2),
            'vol_ratio':    round(vol_ratio, 2),
            'avg_vol':      int(avg_vol),
            'dates':        dates[trim],
            'opens':        [round(v, 4) for v in opens[trim]],
            'highs':        [round(v, 4) for v in highs[trim]],
            'lows':         [round(v, 4) for v in lows[trim]],
            'closes':       [round(v, 4) for v in closes[trim]],
            'volumes':      [int(v) for v in volumes[trim]],
        }
        new_res = None
        if base:
            new_res = dict(common)
            new_res.update({
                'setup':      base['setup'],
                'status':     base['status'],
                'score':      base_setup.score(base, closes, volumes),
                'pivot':      round(base['pivot'], 4),
                'gap_pct':    round(base['gap_pct'], 2),
                'vol_mult':   round(base['vol_mult'], 2),
                'base_bars':  base['base_bars'],
                'depths':     base.get('depths'),
                'height_pct': base.get('height_pct'),
                'tests':      base.get('tests'),
                'dryup':      base.get('dryup'),
            })
        legacy_res = None
        if legacy:
            legacy_res = dict(common)
            legacy_res.update(legacy)
        return {'new': new_res, 'legacy': legacy_res}

    except Exception:
        return None


# ─── SCAN ALL TICKERS ─────────────────────────────────────────────────────────

def run_scan(tickers, obv_days=OBV_DAYS, workers=DEFAULT_WORKERS, sector_map=None, name_map=None):
    total = len(tickers)
    t0 = time.time()

    # Fetched BEFORE the ~2000-ticker bulk refresh below, not after (which
    # is where the RS Leaders benchmark fetch used to happen) - found
    # 2026-09-08 that GitHub Actions runs got "Too Many Requests. Rate
    # limited." on this fetch 100% of the time. Not a symbol-type block:
    # the bulk refresh's ~2000 requests exhaust the runner IP's rate-limit
    # budget for the run, and this used to run only after that. One
    # request while the budget is still fresh has a real chance of
    # succeeding where the same request after 2000 others didn't.
    index_series = rs_utils.get_benchmark_series(SCRIPT_DIR, HISTORY_PERIOD, symbols={rs_utils.BENCHMARK_MARKET})
    print(f"   Got RS benchmark index: {'yes' if rs_utils.BENCHMARK_MARKET in index_series else 'no'}")

    print(f"\n🔄 Refreshing shared price cache for {total} ASX tickers | {workers} threads\n")
    cache, fetched_ok, _ = price_cache.refresh_cache(tickers, workers=workers, max_history=HISTORY_PERIOD)
    min_needed = max(obv_days + 5, LOOKBACK_DAYS + 5, SMA_LONG + 5, PEAK_LOOKBACK_DAYS + 5)
    usable = price_cache.count_usable(cache, tickers, min_days=min_needed)
    latest_date = cache["date"].max() if not cache.empty else None
    print(f"   Cache refresh done in {time.time()-t0:.1f}s  |  Fresh this run: {fetched_ok}/{total}  |  Usable overall: {usable}/{total}")

    results = []          # new base/breakout criteria
    legacy_results = []   # Jake Pre-Breakout (old criteria)
    failed = 0
    done = 0
    t1 = time.time()

    print(f"\n🔍 Scoring {total} ASX tickers  |  {workers} threads  |  OBV window: {obv_days}d\n")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(analyse_ticker, t, price_cache.get_ticker_frame(cache, t), obv_days, latest_date=latest_date, sector_map=sector_map, name_map=name_map): t for t in tickers}

        for fut in as_completed(futures):
            done += 1
            tick = futures[fut]
            try:
                res = fut.result()
                if res:
                    if res['new']:
                        results.append(res['new'])
                    if res['legacy']:
                        legacy_results.append(res['legacy'])
                    n = res['new']
                    flag = (f"  ✅ {tick:8s}  {n['setup']:5s} {n['status']:8s} score={n['score']:3d}  gap={n['gap_pct']:5.1f}%"
                            if n else f"  ·  {tick} (Jake only)")
                else:
                    flag = f"  ·  {tick}"
            except Exception as e:
                failed += 1
                flag = f"  ✗  {tick}  ({e})"

            elapsed = time.time() - t1
            rate    = done / elapsed if elapsed > 0 else 0
            eta     = (total - done) / rate if rate > 0 else 0

            sys.stdout.write(
                f"\r  [{done:4d}/{total}]  {rate:4.1f}/s  ETA {eta:4.0f}s  "
                f"Signals: {len(results):3d}   "
            )
            sys.stdout.flush()

            if done % 50 == 0:
                time.sleep(RATE_LIMIT_SLEEP)

    print(f"\n\n✅ Scan complete in {time.time()-t0:.1f}s")
    print(f"   Scanned: {total}  |  Signals: {len(results)} (Jake: {len(legacy_results)})  |  Got real data: {fetched_ok}  |  Failed: {failed}")
    return results, legacy_results, usable, cache, index_series


# ─── RS LEADERS (RS line new high, price not yet - the Traderlion RS dot) ─────
# Complementary to the OBV pre-breakout list above: instead of "volume is
# building before a breakout," this flags "the stock is quietly beating the
# index before a breakout" - relative strength leading price. Reuses
# whatever's already in the shared price cache from the OBV scan just above.
#
# Market-wide only (vs XJO), not vs sector: HH SCREENER.py's sector-level RS
# is broken on GitHub Actions - not a symbol-type block (see run_scan's
# benchmark-fetch-ordering comment above for the real cause) but ASX simply
# doesn't have a verified full set of matching single-GICS-sector ETFs to
# fetch instead of the "^AX*J" index symbols the way the market-wide
# benchmark was fixed (STW.AX). Rather than ship a second broken/
# inconsistent RS check, this only does the XJO comparison, which works.
RS_LOOKBACK_DAYS = 63   # ~3 months of daily bars - see rs_utils.rs_new_high_signal's
                         # docstring for the tradeoff this window controls
RS_LOOKBACK_WEEKS = 13  # the same ~3-month window, in weekly bars (63/5 trading
                         # days per week ≈ 13) - kept equivalent to the daily
                         # window rather than picked independently, so "weekly"
                         # is a stricter version of the same check (a rarer,
                         # more significant new high - user's steer, weekly
                         # reads as the stronger signal), not a different one.


def scan_rs_leaders(tickers, cache, index_series, lookback_days=RS_LOOKBACK_DAYS, lookback_weeks=RS_LOOKBACK_WEEKS):
    print(f"\n🔎 Scanning for RS leaders (RS new high vs XJO, price not - daily {lookback_days}-bar / weekly {lookback_weeks}-bar) ...")
    market_series = index_series.get(rs_utils.BENCHMARK_MARKET)
    market_series_weekly = None
    if market_series is not None:
        market_series_weekly = rs_utils.resample_weekly_close(market_series.index, market_series.tolist())

    results = []
    for t in tickers:
        frame = price_cache.get_ticker_frame(cache, t)
        if frame is None or len(frame) < lookback_days + 5:
            continue
        closes = frame["close"].tolist()
        price = closes[-1]
        if price < MIN_PRICE:
            continue
        median_vol = statistics.median(frame["volume"].tolist()[-30:])
        if median_vol < MIN_AVG_VOLUME:
            continue

        dates = frame["date"].tolist()
        daily_hit = rs_utils.rs_new_high_signal(dates, closes, market_series, lookback_days)

        weekly_hit = False
        if market_series_weekly is not None:
            wk_closes = rs_utils.resample_weekly_close(dates, closes)
            if len(wk_closes) >= lookback_weeks + 5:
                weekly_hit = rs_utils.rs_new_high_signal(wk_closes.index, wk_closes.tolist(), market_series_weekly, lookback_weeks)

        if not (daily_hit or weekly_hit):
            continue

        timeframe = "Daily + Weekly" if (daily_hit and weekly_hit) else "Weekly" if weekly_hit else "Daily"

        prev_close = closes[-2]
        results.append({
            "ticker": t,
            "price": round(price, 4),
            "change_1d": round((price - prev_close) / prev_close * 100, 2),
            "timeframe": timeframe,
        })

    print(f"   RS leaders found: {len(results)}")
    return results


def build_rs_leaders_section_html(results, lookback_days, lookback_weeks):
    """A small, self-contained table appended to the OBV report - deliberately
    NOT routed through dashboard_template.py's card grid, since that's built
    around the OBV score/cooldown model this section doesn't share (no
    score, no cooldown, different stats). Styled to match its dark theme."""
    # Weekly first, then Daily+Weekly, then Daily - weekly is the rarer,
    # more significant read (a stricter, longer-window version of the same
    # check - see RS_LOOKBACK_WEEKS's comment), so it leads.
    tf_rank = {"Weekly": 0, "Daily + Weekly": 1, "Daily": 2}
    rows = sorted(results, key=lambda r: (tf_rank.get(r["timeframe"], 9), r["ticker"]))
    if not rows:
        body = '<div class="rs-empty">No RS leaders this run.</div>'
    else:
        trs = []
        for r in rows:
            chg_class = "rs-up" if r["change_1d"] > 0 else "rs-dn" if r["change_1d"] < 0 else "rs-flat"
            chg_sign = "+" if r["change_1d"] > 0 else ""
            tv_url = f"https://www.tradingview.com/chart/?symbol=ASX:{r['ticker']}"
            has_weekly = "Weekly" in r["timeframe"]
            dot = '<span class="rs-dot"></span>' if has_weekly else ""
            tf_class = "rs-tf-weekly" if has_weekly else "rs-tf-daily"
            trs.append(f"""<tr>
                <td class="rs-ticker"><a href="{tv_url}" target="_blank" rel="noopener">{r['ticker']}</a></td>
                <td>${r['price']:.3f}</td>
                <td class="{chg_class}">{chg_sign}{r['change_1d']:.1f}%</td>
                <td class="{tf_class}">{dot}{r['timeframe']}</td>
            </tr>""")
        body = f"""<table class="rs-table">
            <thead><tr><th>Ticker</th><th>Price</th><th>1D Chg</th><th>Timeframe</th></tr></thead>
            <tbody>{''.join(trs)}</tbody>
        </table>"""

    daily_months = lookback_days / 21
    weekly_months = lookback_weeks / 4.3
    return f"""
<section class="rs-section">
  <style>
    .rs-section {{ max-width:1400px; margin:2.5rem auto 0; padding:0 1.6rem; font-family:"IBM Plex Sans",-apple-system,sans-serif; }}
    .rs-section h2 {{ font-family:"Fraunces",Georgia,serif; font-size:1.3rem; color:#f5f2e8; margin-bottom:.2rem; }}
    .rs-section .rs-sub {{ font-size:.78rem; color:#c9c2b0; margin-bottom:1rem; line-height:1.6; }}
    .rs-table {{ width:100%; border-collapse:collapse; font-size:.82rem; background:#1c1f24; border:1px solid #454b56; border-radius:10px; overflow:hidden; }}
    .rs-table th {{ text-align:left; padding:.5rem .8rem; font-size:.66rem; color:#c9c2b0; text-transform:uppercase; letter-spacing:.06em; border-bottom:1px solid #454b56; }}
    .rs-table td {{ padding:.45rem .8rem; border-bottom:1px solid rgba(69,75,86,.6); color:#f5f2e8; }}
    .rs-table tr:last-child td {{ border-bottom:none; }}
    .rs-ticker a {{ color:#8fc4db; text-decoration:none; font-weight:700; font-family:"IBM Plex Mono",monospace; }}
    .rs-up {{ color:#a8d491; }} .rs-dn {{ color:#f0998a; }} .rs-flat {{ color:#c9c2b0; }}
    .rs-empty {{ text-align:center; color:#c9c2b0; padding:2rem 0; font-size:.85rem; background:#1c1f24; border:1px solid #454b56; border-radius:10px; }}
    .rs-dot {{ display:inline-block; width:.5rem; height:.5rem; border-radius:50%; background:#ff2d95; margin-right:.4rem; }}
    .rs-tf-weekly {{ color:#ff2d95; font-weight:700; }}
    .rs-tf-daily {{ color:#c9c2b0; }}
  </style>
  <h2>📶 RS Leaders</h2>
  <div class="rs-sub">
    Relative strength making a new high vs the XJO while price hasn't broken out yet - the stock quietly
    outperforming the index before it shows up in the chart. Checked on both daily (~{daily_months:.0f}-month
    lookback) and weekly (~{weekly_months:.0f}-month lookback) closes - weekly is the rarer, more significant
    read (marked with a <span class="rs-dot"></span> pink dot, matching the Traderlion RS indicator's own
    convention) since it takes a much longer stretch of real outperformance to clear a weekly high than a daily
    one. Complementary to the OBV list above, not a replacement for it - not financial advice.
  </div>
  {body}
</section>
"""


# ─── HTML DASHBOARD ────────────────────────────────────────────────────────────
# The card-grid/mini-chart dashboard itself lives in dashboard_template.py,
# shared with PULLBACK SCREENER.py. This just adapts this screener's result
# dicts into the shared card schema.

def _since(r):
    first_seen_date = datetime.strptime(r['first_seen'], '%Y-%m-%d').date()
    days_flagging = _weekdays_between(first_seen_date, date.today())
    since_label = 'Today' if days_flagging == 0 else f'{days_flagging}d'
    return since_label, int(datetime.combine(first_seen_date, datetime.min.time()).timestamp())


def _base_card(r, badges):
    since_label, first_seen_ts = _since(r)
    b = badges.get(r['ticker'], {})
    if r['setup'] == 'vcp':
        setup = 'VCP ' + '/'.join(f"{d:.0f}" for d in r['depths']) + '%'
    elif r['setup'] == 'flattop':
        setup = f"Flat top {r['pivot']:g} · {r['tests']} tests"
    else:
        setup = f"Range {r['height_pct']:.0f}% · {r['base_bars']}d"
    if r['status'] == 'breaking':
        status, status_cls = f"Breaking out {r['vol_mult']:.1f}× vol", 'stat-good'
    else:
        status, status_cls = f"{r['gap_pct']:.1f}% below pivot", ''
    return {
        'ticker': r['ticker'], 'name': r['name'], 'sector': r['sector'],
        'market_cap': r['market_cap'], 'price': r['price'], 'change_1d': r['change_1d'],
        'score': r['score'],
        'setup': r['setup'], 'status': r['status'],   # flat fields for the extra_facets filters
        'pivot': r['pivot'],   # breakout level - read by the nightly [PB] TradingView alert sync
        'fa_badge': b.get('fa'), 'ta_badge': b.get('ta'),
        'first_seen_ts': first_seen_ts,
        'stats': [
            {'label': 'Setup', 'value': setup},
            {'label': 'Status', 'value': status, 'cls': status_cls},
            {'label': 'Dry-up', 'value': f"{r['dryup']:.2f}×" if r.get('dryup') is not None else '—'},
            {'label': 'Since', 'value': since_label},
        ],
        'dates': r['dates'], 'opens': r['opens'], 'highs': r['highs'],
        'lows': r['lows'], 'closes': r['closes'], 'volumes': r['volumes'],
    }


def _legacy_card(r, badges):
    since_label, first_seen_ts = _since(r)
    b = badges.get(r['ticker'], {})
    return {
        'ticker': r['ticker'], 'name': r['name'], 'sector': r['sector'],
        'market_cap': r['market_cap'], 'price': r['price'], 'change_1d': r['change_1d'],
        'score': r['obv_score'],
        'fa_badge': b.get('fa'), 'ta_badge': b.get('ta'),
        'first_seen_ts': first_seen_ts,
        'stats': [
            {'label': 'RSI', 'value': f"{r['rsi']:.0f}"},
            {'label': 'Gap', 'value': f"{r['gap_pct']:.1f}%"},
            {'label': 'Vol', 'value': f"{r['vol_ratio']:.1f}×"},
            {'label': 'Since', 'value': since_label},
        ],
        'dates': r['dates'], 'opens': r['opens'], 'highs': r['highs'],
        'lows': r['lows'], 'closes': r['closes'], 'volumes': r['volumes'],
    }


def build_html_report(results, total_scanned, out_path, rs_leaders=None):
    from dashboard_template import render_dashboard_html
    from call_badges import load_call_badges

    badges = load_call_badges()
    render_dashboard_html(
        cards=[_base_card(r, badges) for r in results],
        total_scanned=total_scanned,
        title='📈 ASX Pre-Breakout Screener',
        subtitle=('Stocks in a real base just under resistance, or breaking out of one on volume. '
                  '<b>VCP</b>: uptrend + shrinking pullbacks (depths shown, e.g. 25/19/15/8%). '
                  '<b>Flat top</b>: a resistance level tested 2+ times with higher lows underneath (level · tests). '
                  '<b>Range</b>: flat accumulation range (height · length), price in its top third. '
                  'Both need OBV rising and price within 10% of the pivot - or a close above it on 1.5×+ volume.'),
        footer_note=(
            'ASX Pre-Breakout Screener · Data via Yahoo Finance (yfinance), ticker universe via SeaBee/Market Index<br>'
            'VCP: close &gt; SMA50 &gt; SMA150 &gt; SMA200 (200 rising), 30%+ off the 52w low, within 25% of the 52w high; '
            '2+ contractions in the base, none deeper than the one before, lows rising (a low within 5% of an earlier one is a range retest, not a VCP), '
            'first ≤ 40%, last ≤ 12%; volume drying up (last 10 sessions ≤ 0.8× the 50-day average); OBV rising over the last 30 sessions. '
            'Flat top: 2+ swing highs within 3% of the 6-month high, the latest in the last 40 sessions; each pullback since holds higher; '
            'deepest pullback ≥ 8% (or 2.5 ATRs); base ≥ 20 sessions; last 10 sessions within 10% (or 3 ATRs); within 8% of the level; OBV rising (30d). '
            'Range: 30-120 sessions, 6%+ tall and no taller than 30% (or 8 ATRs for volatile names), ≤ 6% drift, no stair-stepping highs and lows, '
            'top third of the range, up-day volume ≥ 1.1× down-day volume, OBV rising. '
            'Dry-up = last 10 sessions\' volume vs the 50-day average (lower = quieter base). '
            'Score = OBV accumulation (40) + volume dry-up (30) + closeness to pivot / breakout volume (30). '
            'Floors: price ≥ $0.05, market cap ≥ $50M, 30d median volume ≥ 50,000. '
            'The previous criteria live on at <a href="jake-pre-breakout.html">Jake Pre-Breakout</a>.'
        ),
        out_path=out_path + '.html',
        default_sort_key='first_seen_ts',
        default_sort_dir=-1,
        extra_facets=[
            {'key': 'setup', 'label': 'Setup', 'all_label': 'All setups',
             'options': [['vcp', 'VCP'], ['flattop', 'Flat top'], ['range', 'Range']]},
            {'key': 'status', 'label': 'Status', 'all_label': 'Any status',
             'options': [['setting', 'Setting up'], ['breaking', 'Breaking out']]},
        ],
    )

    if rs_leaders is not None:
        html_path = out_path + '.html'
        with open(html_path, 'r', encoding='utf-8') as f:
            html = f.read()
        section = build_rs_leaders_section_html(rs_leaders, RS_LOOKBACK_DAYS, RS_LOOKBACK_WEEKS)
        html = html.replace('</body>', section + '</body>')
        with open(html_path, 'w', encoding='utf-8') as f:
            f.write(html)

    print(f"  📄 HTML report → {out_path}.html")


def build_jake_html_report(results, total_scanned, out_path):
    """The pre-2026-12-13 Pre-Breakout page, unchanged criteria - unlinked
    from the nav, reachable from the new page's footer."""
    from dashboard_template import render_dashboard_html
    from call_badges import load_call_badges

    badges = load_call_badges()
    render_dashboard_html(
        cards=[_legacy_card(r, badges) for r in results],
        total_scanned=total_scanned,
        title='📈 Jake Pre-Breakout',
        subtitle='OBV rising over 30d · price below its 30-day high · 8+ sessions since the 60-day peak (confirms an actual pause, not a recent spike) · RSI 45-70 · price above SMA20 &amp; SMA50.',
        footer_note=(
            'Jake Pre-Breakout - the original Pre-Breakout criteria, kept as-is · Data via Yahoo Finance (yfinance)<br>'
            'Criteria: rising OBV (30d) AND price below 30-day high AND 8+ sessions since the 60-day high AND RSI 45-70 '
            'AND price above 20d &amp; 50d SMA AND price ≥ $0.05 AND market cap ≥ $50M AND 30d median volume ≥ 50,000.'
        ),
        out_path=out_path + '.html',
        default_sort_key='first_seen_ts',
        default_sort_dir=-1,
    )
    print(f"  📄 Jake HTML report → {out_path}.html")


def build_csv(results, out_path):
    # exclude the embedded chart-series arrays (dates/opens/highs/lows/closes/
    # volumes) from the CSV - those are for the HTML dashboard's mini charts,
    # not useful as spreadsheet columns.
    array_fields = {'dates', 'opens', 'highs', 'lows', 'closes', 'volumes'}
    fieldnames = ['ticker', 'sector', 'price', 'market_cap', 'change_1d', 'obv_score',
                  'obv_chg_pct', 'rsi', 'sma20', 'sma50', 'thirty_day_high',
                  'gap_pct', 'vol_ratio', 'avg_vol']
    if results:
        fieldnames = [k for k in results[0].keys() if k not in array_fields]
    with open(out_path + '.csv', 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in results:
            w.writerow({k: v for k, v in r.items() if k not in array_fields})
    print(f"  📊 CSV export  → {out_path}.csv")


def build_tradingview_watchlist(results, out_path):
    """
    Export a plain-text, comma-separated list of tickers prefixed with
    'ASX:' so it can be pasted directly into TradingView's
    Watchlist -> Import list feature.
    """
    tv_tickers = [f"ASX:{r['ticker']}" for r in results]
    with open(out_path + '_tradingview_watchlist.txt', 'w', encoding='utf-8') as f:
        f.write(','.join(tv_tickers))
    print(f"  📥 TradingView watchlist → {out_path}_tradingview_watchlist.txt")


# ─── STREAK HISTORY (first-seen tracking, not a hide/cooldown) ─────────────
# A stock that keeps qualifying run after run is more interesting, not
# less - persistence is part of the signal itself. So this no longer
# hides recently-seen tickers; it tracks how long each one has been
# continuously flagging (a "Since" stat on the card) instead. A gap of
# more than STREAK_GAP_DAYS trading days between appearances resets the
# streak - that's a new setup, not a continuation of the old one.

STREAK_GAP_DAYS = 5


def _weekdays_between(d1, d2):
    """
    Approximate trading-day count between two dates (Mon-Fri only). This
    ignores public holidays - a full ASX trading calendar would be needed for
    perfect accuracy, but for a streak-continuity check this is close enough
    (off by at most a day or two around a holiday, never enough to matter
    here).
    """
    if d2 < d1:
        d1, d2 = d2, d1
    days = 0
    cur = d1
    while cur < d2:
        cur += timedelta(days=1)
        if cur.weekday() < 5:  # Mon=0 ... Fri=4
            days += 1
    return days


def load_seen_history(filename=HISTORY_FILENAME):
    """Load the {ticker: {first_seen, last_seen}} history from disk.
    Returns {} if the file doesn't exist yet (e.g. first ever run) or
    can't be read."""
    path = os.path.join(SCRIPT_DIR, filename)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"  ⚠ Could not read {filename}, starting fresh: {e}")
        return {}


def save_seen_history(history, filename=HISTORY_FILENAME):
    path = os.path.join(SCRIPT_DIR, filename)
    try:
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(history, f, indent=2, sort_keys=True)
    except Exception as e:
        print(f"  ⚠ Could not save {filename}: {e}")


def apply_streaks(history, results, gap_days=STREAK_GAP_DAYS):
    """Tags each result with 'first_seen' (the date its current streak
    started) and updates `history` in place - no filtering, every result
    stays in the list. A ticker continues its streak if it last appeared
    within `gap_days` trading days; otherwise today counts as a fresh
    first sighting."""
    today = date.today()
    today_str = today.strftime('%Y-%m-%d')
    for r in results:
        ticker = r['ticker']
        entry = history.get(ticker)
        first_seen = today_str
        if entry:
            try:
                last_seen = datetime.strptime(entry['last_seen'], '%Y-%m-%d').date()
                if _weekdays_between(last_seen, today) <= gap_days:
                    first_seen = entry['first_seen']
            except Exception:
                pass
        r['first_seen'] = first_seen
        history[ticker] = {'first_seen': first_seen, 'last_seen': today_str}
    return history


# ─── MAIN ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description='ASX Pre-Breakout Screener')
    parser.add_argument('--days', type=int, default=OBV_DAYS,
                        help=f'OBV / lookback window in trading days (default: {OBV_DAYS})')
    parser.add_argument('--workers', type=int, default=DEFAULT_WORKERS,
                        help=f'Parallel threads (default: {DEFAULT_WORKERS})')
    parser.add_argument('--out', type=str, default='asx_breakout_results',
                        help='Output filename without extension (default: asx_breakout_results)')
    parser.add_argument('--tickers', type=str, default='',
                        help='Comma-separated ticker list (overrides full ASX scan)')
    parser.add_argument('--no-open', action='store_true',
                        help="Don't auto-open the HTML report in a browser tab when done")
    parser.add_argument('--min-vol', type=int, default=MIN_AVG_VOLUME,
                        help=f'Min 30-day avg daily volume filter (default: {MIN_AVG_VOLUME})')
    parser.add_argument('--min-price', type=float, default=MIN_PRICE,
                        help=f'Min price filter in dollars (default: {MIN_PRICE})')
    parser.add_argument('--min-mcap', type=float, default=MIN_MARKET_CAP,
                        help=f'Min market cap in dollars (default: {MIN_MARKET_CAP:,.0f})')
    args = parser.parse_args()

    import __main__ as _m
    _m.MIN_PRICE = args.min_price
    _m.MIN_MARKET_CAP = args.min_mcap
    _m.MIN_AVG_VOLUME = args.min_vol

    print("=" * 60)
    print("  ASX PRE-BREAKOUT SCREENER")
    print("=" * 60)
    print(f"  Filters: price ≥ ${args.min_price:.2f}  |  mkt cap ≥ ${args.min_mcap/1e6:.0f}M  |  avg vol ≥ {args.min_vol:,}")
    print("  Criteria: VCP or accumulation-range base, within 10% of pivot or breaking out on volume (see base_setup.py)")

    if args.tickers:
        tickers = [t.strip().upper() for t in args.tickers.split(',') if t.strip()]
        print(f"  Using custom list: {len(tickers)} tickers")
    else:
        tickers = get_asx_tickers()

    results, legacy_results, usable, cache, index_series = run_scan(tickers, obv_days=args.days, workers=args.workers, sector_map=get_sector_map(), name_map=get_name_map())

    # Circuit breaker: on a full-universe run, if the shared price cache
    # doesn't have usable data for most of the universe - whether from
    # today's fetches or an earlier run's still-recent ones - the pipeline
    # is broken (Yahoo Finance throttling the source IP with nothing decent
    # cached yet), not "a quiet day" - abort instead of publishing a
    # near-empty report. Skipped for --tickers test runs, which are too
    # small for this ratio to mean anything.
    if not args.tickers and len(tickers) >= MIN_UNIVERSE_FOR_CHECK:
        usable_ratio = usable / len(tickers)
        if usable_ratio < MIN_FETCH_RATIO:
            print(f"\n❌ Only {usable}/{len(tickers)} tickers ({usable_ratio:.0%}) have usable cached "
                  f"price data - likely Yahoo Finance throttling this machine/IP with nothing decent "
                  f"cached yet. Aborting WITHOUT writing a report, so the last good one stays live.")
            sys.exit(1)

    history = load_seen_history(HISTORY_FILENAME)
    history = apply_streaks(history, results)
    save_seen_history(history, HISTORY_FILENAME)
    legacy_history = load_seen_history(LEGACY_HISTORY_FILENAME)
    legacy_history = apply_streaks(legacy_history, legacy_results)
    save_seen_history(legacy_history, LEGACY_HISTORY_FILENAME)

    # Most-recently-flagged setups first (today's new signals ahead of ones
    # that have been building for days), score descending as the tiebreak
    # within same-day cohorts - matches the page's default "Recency" sort.
    results.sort(key=lambda x: (x['first_seen'], x['score']), reverse=True)
    legacy_results.sort(key=lambda x: (x['first_seen'], x['obv_score']), reverse=True)

    if results:
        print(f"\n{'─'*60}")
        print(f"  MOST RECENT SIGNALS\n")
        print(f"  {'TICKER':<8} {'SETUP':<6} {'STATUS':<9} {'SCORE':>5} {'GAP%':>6}")
        for r in results[:20]:
            print(f"  {r['ticker']:<8} {r['setup']:<6} {r['status']:<9} {r['score']:>5} {r['gap_pct']:>5.1f}%")
        if len(results) > 20:
            print(f"  ... and {len(results)-20} more in the report")

    out_base  = os.path.join(SCRIPT_DIR, 'asx_breakout_results')
    html_path = out_base + '.html'
    csv_path  = out_base + '.csv'
    tv_path   = out_base + '_tradingview_watchlist.txt'

    print(f"\n💾 Saving to:\n   {html_path}\n   {csv_path}\n   {tv_path}\n")

    try:
        rs_leaders = scan_rs_leaders(tickers, cache, index_series)
    except Exception as e:
        print(f"  ⚠ RS leaders scan error: {e}")
        rs_leaders = []

    try:
        build_html_report(results, len(tickers), out_base, rs_leaders)
    except Exception as e:
        print(f"  ⚠ HTML save error: {e}")

    try:
        build_jake_html_report(legacy_results, len(tickers), os.path.join(SCRIPT_DIR, 'jake_pre_breakout'))
    except Exception as e:
        print(f"  ⚠ Jake HTML save error: {e}")

    try:
        build_csv(results, out_base)
    except Exception as e:
        print(f"  ⚠ CSV save error: {e}")

    try:
        build_tradingview_watchlist(results, out_base)
    except Exception as e:
        print(f"  ⚠ TradingView watchlist save error: {e}")

    html_ok = os.path.isfile(html_path)
    csv_ok  = os.path.isfile(csv_path)
    tv_ok   = os.path.isfile(tv_path)

    print(f"\n{'='*60}")
    print(f"  {'✅' if html_ok else '❌'} HTML → {html_path}")
    print(f"  {'✅' if csv_ok  else '❌'} CSV  → {csv_path}")
    print(f"  {'✅' if tv_ok   else '❌'} TradingView watchlist → {tv_path}")
    print(f"{'='*60}")

    if html_ok and not args.no_open:
        try:
            import webbrowser
            webbrowser.open(html_path)
            print(f"\n  🌐 Opening HTML report in your browser...")
        except Exception:
            print(f"\n  Open manually: {html_path}")


def _pause_and_exit(code=0):
    """Always pause before exit so the terminal window stays open."""
    print("\n  Press Enter to exit...")
    try:
        input()
    except (EOFError, KeyboardInterrupt):
        pass
    sys.exit(code)


if __name__ == '__main__':
    try:
        main()
    except SystemExit:
        _pause_and_exit()
    except Exception as e:
        import traceback
        print("\n" + "="*60)
        print("  ❌ UNEXPECTED ERROR — details below:")
        print("="*60)
        traceback.print_exc()
        print("="*60)
        print("  The report may still have been saved.")
        print("  Copy the error above and send it for help.")
        _pause_and_exit(1)
