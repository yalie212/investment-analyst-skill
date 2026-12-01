#!/usr/bin/env python3
"""
Deterministic SEC EDGAR fetcher for the Filings analyst.

Pulls everything that can be computed without a model:
- the filing index (latest 10-K/10-Q or 20-F/40-F, recent 8-Ks, capital-raising
  registrations, proxy) with direct sec.gov URLs,
- hard flags from 8-K item codes and late-filing notices,
- XBRL metrics from companyfacts (TTM revenue/NI/FCF, SBC, dilution, debt
  maturities, DSO, accruals),
- text signals from the latest annual/quarterly document (controls not
  effective, going-concern language, material weakness mentions),
- risk-factor paragraphs that are new in the latest 10-K vs the prior one.

The Filings analyst (an LLM) reads this plus the filing documents and judges
what matters. Numbers here are authoritative; the model must not recompute them.

SEC requires a contact address in the User-Agent. It is read ONLY from the
SEC_EDGAR_CONTACT env var (set it in Zo Settings > Advanced > Secrets). It is
never written to output. Without it a generic placeholder is used.

CLI: python3 edgar.py TICKER   -> prints the JSON to stdout.
"""

import gzip
import html
import json
import os
import re
import sys
import time
import zlib
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

PLACEHOLDER_CONTACT = "admin@example.com"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "investment-analyst"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc}/{doc}"
INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc}/"
REQUEST_GAP_SECONDS = 0.15
MAX_DOC_BYTES = 20_000_000

ANNUAL_FORMS = ("10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A")
QUARTERLY_FORMS = ("10-Q", "10-Q/A")
CAPITAL_FORMS = ("S-1", "S-1/A", "S-3", "S-3/A", "S-3ASR", "F-1", "F-1/A", "F-3",
                 "F-3/A", "F-3ASR", "424B1", "424B2", "424B3", "424B4", "424B5", "424B7")
LATE_FORMS = ("NT 10-K", "NT 10-Q", "NT 20-F", "NT 10-K/A", "NT 10-Q/A")

ITEM_LABELS = {
    "1.01": "Entry into material agreement",
    "1.02": "Termination of material agreement",
    "1.03": "Bankruptcy or receivership",
    "1.05": "Material cybersecurity incident",
    "2.01": "Acquisition or disposition of assets",
    "2.02": "Results of operations",
    "2.03": "New direct financial obligation",
    "2.04": "Triggering event accelerating an obligation",
    "2.05": "Exit or restructuring costs",
    "2.06": "Material impairment",
    "3.01": "Delisting notice or listing-rule failure",
    "3.02": "Unregistered sale of equity",
    "3.03": "Material modification of security holder rights",
    "4.01": "Change in certifying accountant",
    "4.02": "Non-reliance on previously issued financials",
    "5.01": "Change in control",
    "5.02": "Director or officer departure/appointment",
    "5.03": "Amendment to articles or bylaws",
    "5.07": "Shareholder vote results",
    "7.01": "Regulation FD disclosure",
    "8.01": "Other events",
    "9.01": "Financial statements and exhibits",
}
# Level "block": prior financials or solvency in question. "caution": serious, needs judgment.
HARD_ITEMS = {
    "1.03": "block",
    "4.02": "block",
    "3.01": "block",
    "2.04": "caution",
    "4.01": "caution",
    "1.05": "caution",
    "2.06": "caution",
}

_last_request = 0.0


def contact_status() -> dict:
    """Whether a real contact is configured. Never returns the address itself."""
    configured = bool(os.environ.get("SEC_EDGAR_CONTACT", "").strip())
    return {"configured": configured, "env_var": "SEC_EDGAR_CONTACT"}


def contact_value() -> str:
    """The configured contact, for redaction checks only. Never log or save it."""
    return os.environ.get("SEC_EDGAR_CONTACT", "").strip()


def _user_agent() -> str:
    contact = contact_value() or PLACEHOLDER_CONTACT
    return f"investment-analyst-skill {contact}"


def _get(url: str, max_bytes: int | None = None, retries: int = 2) -> bytes:
    global _last_request
    for attempt in range(retries + 1):
        wait = REQUEST_GAP_SECONDS - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        req = urllib.request.Request(url, headers={
            "User-Agent": _user_agent(),
            "Accept-Encoding": "gzip",
        })
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read(max_bytes + 1 if max_bytes else -1)
                if resp.headers.get("Content-Encoding") == "gzip":
                    if max_bytes:
                        # A size-capped read can cut the stream; decompress what arrived.
                        raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw)
                    else:
                        raw = gzip.decompress(raw)
                return raw
        except (zlib.error, EOFError, gzip.BadGzipFile):
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"unreachable: {url}")


def _get_json(url: str) -> dict:
    return json.loads(_get(url))


def _ticker_map() -> dict:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache = CACHE_DIR / "company_tickers.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < 86400:
        try:
            return json.loads(cache.read_text())
        except json.JSONDecodeError:
            pass
    data = _get_json(TICKERS_URL)
    cache.write_text(json.dumps(data))
    return data


def resolve_cik(ticker: str) -> tuple[str, str] | None:
    """Return (10-digit CIK, entity title) or None if not an SEC registrant."""
    wanted = {ticker.upper(), ticker.upper().replace(".", "-"), ticker.upper().replace("-", ".")}
    for row in _ticker_map().values():
        if str(row.get("ticker", "")).upper() in wanted:
            return str(row["cik_str"]).zfill(10), row.get("title", "")
    return None


# --------------------------------------------------------------------------
# Filing index
# --------------------------------------------------------------------------

def _recent_rows(sub: dict) -> list[dict]:
    r = sub.get("filings", {}).get("recent", {})
    n = len(r.get("form", []))
    keys = ("form", "filingDate", "reportDate", "accessionNumber", "primaryDocument", "items")
    return [{k: (r.get(k) or [None] * n)[i] for k in keys} for i in range(n)]


def _filing_ref(cik: str, row: dict) -> dict:
    acc = (row.get("accessionNumber") or "").replace("-", "")
    cik_int = int(cik)
    doc = row.get("primaryDocument") or ""
    return {
        "form": row.get("form"),
        "filing_date": row.get("filingDate"),
        "report_date": row.get("reportDate") or None,
        "url": ARCHIVE_URL.format(cik_int=cik_int, acc=acc, doc=doc) if doc
        else INDEX_URL.format(cik_int=cik_int, acc=acc),
        "index_url": INDEX_URL.format(cik_int=cik_int, acc=acc),
    }


def _days_ago(d: str | None) -> int | None:
    try:
        return (date.today() - date.fromisoformat(d)).days
    except (TypeError, ValueError):
        return None


def build_index(cik: str, sub: dict) -> dict:
    rows = _recent_rows(sub)
    annual = [r for r in rows if r["form"] in ANNUAL_FORMS and not r["form"].endswith("/A")]
    quarterly = [r for r in rows if r["form"] == "10-Q"]
    filer_type = "domestic" if any(r["form"] == "10-K" for r in annual) or quarterly else (
        "foreign_private" if annual else "unknown")

    eight_ks, hard_flags = [], []
    for r in rows:
        age = _days_ago(r["filingDate"])
        if age is None or age > 365:
            continue
        if r["form"] in ("8-K", "8-K/A", "6-K") and age <= 180:
            codes = [c.strip() for c in (r.get("items") or "").split(",") if c.strip()]
            ref = _filing_ref(cik, r)
            ref["items"] = [{"code": c, "label": ITEM_LABELS.get(c, "Other")} for c in codes]
            eight_ks.append(ref)
        if r["form"] in ("8-K", "8-K/A"):
            for c in (r.get("items") or "").split(","):
                c = c.strip()
                if c in HARD_ITEMS:
                    ref = _filing_ref(cik, r)
                    hard_flags.append({
                        "flag": f"8-K Item {c}: {ITEM_LABELS[c]}",
                        "level": HARD_ITEMS[c],
                        "source": "8-K item code",
                        **ref,
                    })
        if r["form"] in LATE_FORMS:
            hard_flags.append({
                "flag": f"Late filing notice ({r['form']})",
                "level": "block" if age <= 180 else "caution",
                "source": "form type",
                **_filing_ref(cik, r),
            })

    capital = [_filing_ref(cik, r) for r in rows
               if r["form"] in CAPITAL_FORMS and (_days_ago(r["filingDate"]) or 9999) <= 365]
    proxy = next((_filing_ref(cik, r) for r in rows if r["form"] == "DEF 14A"), None)

    return {
        "filer_type": filer_type,
        "latest_annual": _filing_ref(cik, annual[0]) if annual else None,
        "prior_annual": _filing_ref(cik, annual[1]) if len(annual) > 1 else None,
        "latest_quarterly": _filing_ref(cik, quarterly[0]) if quarterly else None,
        "recent_8k": eight_ks[:15],
        "capital_raising_12m": capital[:15],
        "latest_proxy": proxy,
        "hard_flags": hard_flags,
    }


# --------------------------------------------------------------------------
# XBRL metrics
# --------------------------------------------------------------------------

CONCEPTS = {
    "revenue": ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
                "ifrs:Revenue"],
    "net_income": ["NetIncomeLoss", "ProfitLoss", "ifrs:ProfitLoss"],
    "operating_income": ["OperatingIncomeLoss", "ifrs:ProfitLossFromOperatingActivities"],
    "cfo": ["NetCashProvidedByUsedInOperatingActivities",
            "ifrs:CashFlowsFromUsedInOperatingActivities"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment",
              "PaymentsToAcquireProductiveAssets",
              "ifrs:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"],
    "sbc": ["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense"],
    "interest_expense": ["InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt"],
    "cost_of_revenue": ["CostOfRevenue", "CostOfGoodsAndServicesSold"],
    "goodwill_impairment": ["GoodwillImpairmentLoss"],
    "cash": ["CashAndCashEquivalentsAtCarryingValue", "ifrs:CashAndCashEquivalents"],
    "short_term_investments": ["ShortTermInvestments", "MarketableSecuritiesCurrent"],
    "total_assets": ["Assets", "ifrs:Assets"],
    "receivables": ["AccountsReceivableNetCurrent"],
    "inventory": ["InventoryNet"],
    "debt_current": ["LongTermDebtCurrent", "DebtCurrent"],
    "debt_noncurrent": ["LongTermDebtNoncurrent"],
    "debt_total": ["LongTermDebt"],
    "operating_lease_liability": ["OperatingLeaseLiability"],
    "purchase_obligations": ["UnrecordedUnconditionalPurchaseObligationBalanceSheetAmount",
                             "PurchaseObligation"],
}
MATURITY_CONCEPTS = [
    ("next_12m", "LongTermDebtMaturitiesRepaymentsOfPrincipalInNextTwelveMonths"),
    ("year_2", "LongTermDebtMaturitiesRepaymentsOfPrincipalInYearTwo"),
    ("year_3", "LongTermDebtMaturitiesRepaymentsOfPrincipalInYearThree"),
    ("year_4", "LongTermDebtMaturitiesRepaymentsOfPrincipalInYearFour"),
    ("year_5", "LongTermDebtMaturitiesRepaymentsOfPrincipalInYearFive"),
    ("after_year_5", "LongTermDebtMaturitiesRepaymentsOfPrincipalAfterYearFive"),
]


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _facts_for(facts: dict, concept: str) -> tuple[list[dict], str | None]:
    taxonomy = "us-gaap"
    if concept.startswith("ifrs:"):
        taxonomy, concept = "ifrs-full", concept[5:]
    node = facts.get("facts", {}).get(taxonomy, {}).get(concept)
    if not node:
        return [], None
    units = node.get("units", {})
    unit = "USD" if "USD" in units else next((u for u in units if "/" not in u), None)
    if not unit:
        return [], None
    return units[unit], unit


def _pick(facts: dict, names: list[str], kind: str) -> tuple[list[dict], str | None, str | None]:
    """Choose the candidate concept with the most recent data."""
    best, best_end, best_unit, best_name = [], "", None, None
    for name in names:
        rows, unit = _facts_for(facts, name)
        rows = [r for r in rows if ("start" in r) == (kind == "flow")]
        if not rows:
            continue
        end = max(r["end"] for r in rows)
        if end > best_end:
            best, best_end, best_unit, best_name = rows, end, unit, name
    return best, best_unit, best_name


def _dedupe(rows: list[dict]) -> dict:
    out = {}
    for r in sorted(rows, key=lambda x: x.get("filed", "")):
        out[(r.get("start"), r["end"])] = r
    return out


def ttm_flow(facts: dict, names: list[str]) -> dict | None:
    rows, unit, name = _pick(facts, names, "flow")
    if not rows:
        return None
    periods = _dedupe(rows)

    def dur(k):
        return (_d(k[1]) - _d(k[0])).days

    annual = [k for k in periods if 350 <= dur(k) <= 380]
    if not annual:
        return None
    a = max(annual, key=lambda k: k[1])
    a_val = periods[a]["val"]
    ytd = [k for k in periods if _d(k[0]) > _d(a[1]) and 80 <= dur(k) < 350]
    if ytd:
        y = max(ytd, key=lambda k: (k[1], dur(k)))
        y_start, y_end = _d(y[0]), _d(y[1])
        prior = [k for k in periods
                 if abs((_d(k[0]) - (y_start - timedelta(days=365))).days) <= 10
                 and abs((_d(k[1]) - (y_end - timedelta(days=365))).days) <= 10]
        if prior:
            p = prior[0]
            return {
                "value": a_val + periods[y]["val"] - periods[p]["val"],
                "period_end": y[1], "unit": unit, "concept": name,
                "method": f"FY ending {a[1]} + YTD {y[0]}..{y[1]} - prior YTD",
            }
    return {"value": a_val, "period_end": a[1], "unit": unit, "concept": name,
            "method": f"fiscal year ending {a[1]}"}


def prior_year_ttm(facts: dict, names: list[str]) -> dict | None:
    """The fiscal-year value one year before the latest annual, for trend checks."""
    rows, unit, name = _pick(facts, names, "flow")
    periods = _dedupe(rows)
    annual = sorted([k for k in periods if 350 <= (_d(k[1]) - _d(k[0])).days <= 380],
                    key=lambda k: k[1])
    if len(annual) < 2:
        return None
    k = annual[-2]
    return {"value": periods[k]["val"], "period_end": k[1], "unit": unit}


def latest_instant(facts: dict, names: list[str], years_back: int = 0) -> dict | None:
    rows, unit, name = _pick(facts, names, "instant")
    if not rows:
        return None
    periods = _dedupe(rows)
    latest = max(periods, key=lambda k: k[1])
    if years_back:
        target = _d(latest[1]) - timedelta(days=365 * years_back)
        near = [k for k in periods if abs((_d(k[1]) - target).days) <= 45]
        if not near:
            return None
        latest = min(near, key=lambda k: abs((_d(k[1]) - target).days))
    return {"value": periods[latest]["val"], "as_of": latest[1], "unit": unit, "concept": name}


def _shares(facts: dict, years_back: int = 0) -> dict | None:
    """Cover-page shares outstanding. Multi-class filers report one row per class
    on the same date in the same filing; those are summed."""
    node = facts.get("facts", {}).get("dei", {}).get("EntityCommonStockSharesOutstanding")
    rows = (node or {}).get("units", {}).get("shares", [])
    if not rows:
        return None
    latest_accn: dict[str, tuple] = {}
    for r in rows:
        cur = latest_accn.get(r["end"])
        if cur is None or r.get("filed", "") > cur[1]:
            latest_accn[r["end"]] = (r.get("accn"), r.get("filed", ""))
    sums: dict[str, float] = {}
    seen = set()
    for r in rows:
        key = (r["end"], r.get("accn"), r["val"])
        if r.get("accn") != latest_accn[r["end"]][0] or key in seen:
            continue
        seen.add(key)
        sums[r["end"]] = sums.get(r["end"], 0) + r["val"]
    ends = sorted(sums)
    end = ends[-1]
    if years_back:
        target = _d(end) - timedelta(days=365 * years_back)
        near = [e for e in ends if abs((_d(e) - target).days) <= 60]
        if not near:
            return None
        end = min(near, key=lambda e: abs((_d(e) - target).days))
    return {"value": sums[end], "as_of": end}


def _diluted_quarterly(facts: dict, years_back: int = 0) -> dict | None:
    rows, _, _ = _pick(facts, ["WeightedAverageNumberOfDilutedSharesOutstanding"], "flow")
    q = {k: v for k, v in _dedupe(rows).items() if 80 <= (_d(k[1]) - _d(k[0])).days <= 100}
    if not q:
        return None
    end = max(k[1] for k in q)
    if years_back:
        target = _d(end) - timedelta(days=365 * years_back)
        near = [k for k in q if abs((_d(k[1]) - target).days) <= 45]
        if not near:
            return None
        k = min(near, key=lambda k: abs((_d(k[1]) - target).days))
    else:
        k = max((k for k in q if k[1] == end), key=lambda k: q[k].get("filed", ""))
    return {"value": q[k]["val"], "as_of": k[1]}


MAX_SHARE_AGE_DAYS = 400
MAX_PLAUSIBLE_SHARE_CHANGE = 0.6


def share_series(facts: dict) -> tuple[dict | None, dict | None, str | None]:
    """First share-count series that is current and internally consistent.

    Cover-page dei counts are preferred, then the balance-sheet tag, then
    quarterly diluted weighted shares. A series is rejected if its latest point
    is older than MAX_SHARE_AGE_DAYS, which covers annual-only 20-F filers (SHOP's balance-sheet tag stops in 2015)
    or the YoY change exceeds 60% (BABA mixes share classes across filings).
    """
    candidates = [
        ("dei:EntityCommonStockSharesOutstanding", lambda yb: _shares(facts, yb)),
        ("us-gaap:CommonStockSharesOutstanding",
         lambda yb: latest_instant(facts, ["CommonStockSharesOutstanding"], years_back=yb)),
        ("us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding (quarterly)",
         lambda yb: _diluted_quarterly(facts, yb)),
    ]
    fallback = (None, None, None)
    for name, get in candidates:
        now = get(0)
        if not now or not now.get("value"):
            continue
        if (_days_ago(now["as_of"]) or 9999) > MAX_SHARE_AGE_DAYS:
            continue
        ago = get(1)
        if ago and ago.get("value"):
            change = abs(now["value"] - ago["value"]) / ago["value"]
            if change <= MAX_PLAUSIBLE_SHARE_CHANGE:
                return ({"value": now["value"], "as_of": now["as_of"]},
                        {"value": ago["value"], "as_of": ago["as_of"]}, name)
        if fallback[0] is None:
            fallback = ({"value": now["value"], "as_of": now["as_of"]}, None, name)
    return fallback


def _ratio(a, b, scale=100.0, digits=2):
    try:
        if a is None or b in (None, 0):
            return None
        return round(a / b * scale, digits)
    except (TypeError, ZeroDivisionError):
        return None


def _v(x):
    return x["value"] if isinstance(x, dict) else None


def build_metrics(facts: dict) -> dict:
    m: dict = {}
    for key in ("revenue", "net_income", "operating_income", "cfo", "capex", "sbc",
                "interest_expense", "cost_of_revenue", "goodwill_impairment"):
        m[f"{key}_ttm"] = ttm_flow(facts, CONCEPTS[key])
    for key in ("cash", "short_term_investments", "total_assets", "receivables", "inventory",
                "debt_current", "debt_noncurrent", "debt_total", "operating_lease_liability",
                "purchase_obligations"):
        m[key] = latest_instant(facts, CONCEPTS[key])
    m["receivables_1y_ago"] = latest_instant(facts, CONCEPTS["receivables"], years_back=1)
    m["revenue_prior_fy"] = prior_year_ttm(facts, CONCEPTS["revenue"])

    maturities = {}
    for label, concept in MATURITY_CONCEPTS:
        x = latest_instant(facts, [concept])
        if x:
            maturities[label] = x["value"]
            maturities["as_of"] = x["as_of"]
    m["debt_maturities"] = maturities or None

    sh_now, sh_1y, sh_source = share_series(facts)
    m["shares_outstanding"] = sh_now
    m["shares_outstanding_1y_ago"] = sh_1y
    m["shares_source"] = sh_source

    rev = _v(m["revenue_ttm"])
    cfo, capex = _v(m["cfo_ttm"]), _v(m["capex_ttm"])
    debt = _v(m["debt_total"])
    if debt is None and (m["debt_current"] or m["debt_noncurrent"]):
        debt = (_v(m["debt_current"]) or 0) + (_v(m["debt_noncurrent"]) or 0)
    cash = (_v(m["cash"]) or 0) + (_v(m["short_term_investments"]) or 0) if m["cash"] else None

    derived = {
        "fcf_ttm": cfo - capex if cfo is not None and capex is not None else None,
        "fcf_margin_pct": _ratio(cfo - capex, rev) if cfo is not None and capex is not None else None,
        "sbc_pct_revenue": _ratio(_v(m["sbc_ttm"]), rev),
        "share_change_yoy_pct": (_ratio(_v(sh_now) - _v(sh_1y), _v(sh_1y))
                                 if sh_now and sh_1y else None),
        "total_debt": debt,
        "cash_and_st_investments": cash,
        "net_debt": debt - cash if debt is not None and cash is not None else None,
        "interest_coverage_x": _ratio(_v(m["operating_income_ttm"]), _v(m["interest_expense_ttm"]),
                                      scale=1.0),
        "accruals_ratio_pct": (_ratio(_v(m["net_income_ttm"]) - cfo, _v(m["total_assets"]))
                               if cfo is not None and m["net_income_ttm"] else None),
        "dso_days": _ratio(_v(m["receivables"]), rev, scale=365.0, digits=1),
        "dso_days_1y_ago": _ratio(_v(m["receivables_1y_ago"]), _v(m["revenue_prior_fy"]),
                                  scale=365.0, digits=1),
        "dio_days": _ratio(_v(m["inventory"]), _v(m["cost_of_revenue_ttm"]), scale=365.0, digits=1),
    }
    if m["revenue_prior_fy"] and rev:
        derived["revenue_growth_ttm_vs_prior_fy_pct"] = _ratio(rev - _v(m["revenue_prior_fy"]),
                                                               _v(m["revenue_prior_fy"]))
    m["derived"] = derived
    return m


# --------------------------------------------------------------------------
# Document text signals
# --------------------------------------------------------------------------

def _html_to_text(raw: bytes) -> str:
    s = raw.decode("utf-8", errors="ignore")
    s = re.sub(r"(?is)<(script|style|ix:header)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html.unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s)


def fetch_text(url: str) -> str | None:
    try:
        raw = _get(url, max_bytes=MAX_DOC_BYTES)
    except Exception:
        return None
    return _html_to_text(raw[:MAX_DOC_BYTES])


_HYPOTHETICAL = re.compile(r"\b(could|may|might|would|if|whether|cannot assure|no assurance)\b", re.I)
_GOING_CONCERN = re.compile(
    r"substantial doubt (?:about|regarding|as to) (?:the company['’]s|our|its|the group['’]s) "
    r"ability to continue as a going concern", re.I)
_CONTROLS_NOT_EFFECTIVE = re.compile(
    r"(disclosure controls and procedures|internal control over financial reporting)"
    r"[^.]{0,160}?\b(were|was|are|is) not effective", re.I)
_MATERIAL_WEAKNESS = re.compile(r"material weakness(?:es)?", re.I)


def _snippet(text: str, start: int, end: int, pad: int = 220) -> str:
    return re.sub(r"\s+", " ", text[max(0, start - pad):end + pad]).strip()


def _sentence_before(text: str, pos: int, limit: int = 400) -> str:
    """Text from the start of the sentence containing pos, capped at `limit` chars."""
    window = text[max(0, pos - limit):pos]
    cut = max(window.rfind(". "), window.rfind(".\n"), window.rfind("\n\n"))
    return window[cut + 1:] if cut >= 0 else window


def text_signals(text: str, ref: dict) -> tuple[list[dict], list[dict]]:
    """Return (hard_flags, signals) found in one document."""
    hard, signals = [], []
    for m in _GOING_CONCERN.finditer(text):
        before = _sentence_before(text, m.start())
        after = text[m.end():m.end() + 160]
        if _HYPOTHETICAL.search(before) or re.search(r"alleviat", after, re.I):
            signals.append({"signal": "going_concern_language_hypothetical",
                            "snippet": _snippet(text, m.start(), m.end()), **_short(ref)})
            continue
        hard.append({"flag": "Going-concern doubt disclosed", "level": "block",
                     "source": "document text", "snippet": _snippet(text, m.start(), m.end()),
                     **_short(ref)})
        break
    for m in _CONTROLS_NOT_EFFECTIVE.finditer(text):
        # Check the whole sentence up to the match: risk factors say failures
        # "could result in ... a determination that our disclosure controls ...
        # are not effective", with the hedge well before the matched phrase.
        before = _sentence_before(text, m.start())
        if _HYPOTHETICAL.search(before) or re.search(r"determination that", before, re.I):
            signals.append({"signal": "controls_not_effective_hypothetical",
                            "snippet": _snippet(text, m.start(), m.end()), **_short(ref)})
            continue
        hard.append({"flag": "Controls concluded not effective", "level": "caution",
                     "source": "document text", "snippet": _snippet(text, m.start(), m.end()),
                     **_short(ref)})
        break
    mw = list(_MATERIAL_WEAKNESS.finditer(text))
    if mw:
        signals.append({"signal": "material_weakness_mentions", "count": len(mw),
                        "snippets": [_snippet(text, x.start(), x.end(), 160) for x in mw[:3]],
                        **_short(ref)})
    return hard, signals


def _short(ref: dict) -> dict:
    return {k: ref.get(k) for k in ("form", "filing_date", "url")}


_RF_START = re.compile(r"item\s*1a\.?\s*[\-–—:.]?\s*risk\s+factors", re.I)
_RF_END = re.compile(r"item\s*1b\.?|item\s*1c\.?\s*[\-–—:.]?\s*cybersecurity|item\s*2\.?\s*[\-–—:.]?\s*properties", re.I)


_RF_HEADING = re.compile(r"(?im)^\s*risk factors\s*$")
_RF_NEXT_SECTION = re.compile(
    r"(?im)^\s*(unresolved staff comments|cybersecurity|properties|legal proceedings|"
    r"other key information|quantitative and qualitative disclosures about market risk)\s*$")


def _is_heading(text: str, pos: int) -> bool:
    line_start = text.rfind("\n", 0, pos) + 1
    return not text[line_start:pos].strip()


def risk_factor_section(text: str) -> str | None:
    """Body of Item 1A. Starts must be headings (line-initial), which skips
    cross-references like 'see Item 1A. Risk Factors'. For each end marker the
    nearest preceding start wins, so a table of contents can't swallow Item 1."""
    starts = [m for m in _RF_START.finditer(text) if _is_heading(text, m.start())]
    ends = [m.start() for m in _RF_END.finditer(text) if _is_heading(text, m.start())]
    best = ""
    for e in ends:
        before = [m for m in starts if m.end() < e]
        if before and e - before[-1].end() > len(best):
            best = text[before[-1].end():e]
    if len(best) > 2000:
        return best
    # Cross-reference-index 10-Ks (e.g. Intel) have no "Item 1A" heading in the body.
    starts = [m.end() for m in _RF_HEADING.finditer(text)]
    ends = [m.start() for m in _RF_NEXT_SECTION.finditer(text)]
    for st in starts:
        e = next((x for x in ends if x > st), None)
        if e and e - st > len(best):
            best = text[st:e]
    return best if len(best) > 2000 else None


def _shingles(s: str, k: int = 8) -> set:
    w = re.findall(r"[a-z0-9]+", s.lower())
    return {" ".join(w[i:i + k]) for i in range(max(0, len(w) - k + 1))}


def new_risk_factors(latest: str, prior: str, limit: int = 12) -> list[str]:
    prior_sh = _shingles(prior)
    paras = [p.strip() for p in re.split(r"\n\s*\n", latest) if len(p.split()) >= 25]
    out = []
    for p in paras:
        sh = _shingles(p)
        if not sh:
            continue
        overlap = len(sh & prior_sh) / len(sh)
        if overlap < 0.35:
            out.append(re.sub(r"\s+", " ", p)[:600])
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def fetch_filings(ticker: str, read_documents: bool = True) -> dict:
    """Everything deterministic about the ticker's SEC filings, or a reasoned null."""
    out: dict = {
        "available": False,
        "reason": None,
        "fetched_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "contact": contact_status(),
    }
    try:
        hit = resolve_cik(ticker)
    except Exception as e:
        out["reason"] = f"EDGAR ticker lookup failed: {e}"
        return out
    if not hit:
        out["reason"] = (f"{ticker} is not in SEC's ticker list. It may be listed only outside "
                         "the US, delisted, or an OTC name without SEC registration.")
        return out
    cik, title = hit
    try:
        sub = _get_json(SUBMISSIONS_URL.format(cik=cik))
    except Exception as e:
        out["reason"] = f"EDGAR submissions fetch failed: {e}"
        return out

    out.update({
        "available": True,
        "cik": cik,
        "entity_name": sub.get("name") or title,
        "sic_description": sub.get("sicDescription"),
        "fiscal_year_end": sub.get("fiscalYearEnd"),
        "state_of_incorporation": sub.get("stateOfIncorporation"),
        "edgar_url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}",
    })
    out.update(build_index(cik, sub))

    try:
        facts = _get_json(FACTS_URL.format(cik=cik))
        out["metrics"] = build_metrics(facts)
        out["metrics_source"] = FACTS_URL.format(cik=cik)
    except Exception as e:
        out["metrics"] = None
        out["metrics_error"] = f"companyfacts unavailable: {e}"

    out["text_signals"] = []
    out["new_risk_factors"] = []
    if read_documents:
        latest_annual_text = None
        for key in ("latest_quarterly", "latest_annual"):
            ref = out.get(key)
            if not ref:
                continue
            text = fetch_text(ref["url"])
            if not text:
                continue
            if key == "latest_annual":
                latest_annual_text = text
            hard, sig = text_signals(text, ref)
            out["hard_flags"].extend(hard)
            out["text_signals"].extend(sig)
        prior = out.get("prior_annual")
        if (latest_annual_text and prior and out["latest_annual"]["form"].startswith("10-K")):
            prior_text = fetch_text(prior["url"])
            a, b = risk_factor_section(latest_annual_text), risk_factor_section(prior_text or "")
            if a and b:
                out["new_risk_factors"] = new_risk_factors(a, b)
                out["risk_factor_diff_basis"] = (f"{out['latest_annual']['form']} filed "
                                                 f"{out['latest_annual']['filing_date']} vs "
                                                 f"{prior['form']} filed {prior['filing_date']}")
            else:
                out["risk_factor_diff_basis"] = "Item 1A could not be isolated in one or both 10-Ks."
        elif out.get("filer_type") == "foreign_private":
            out["risk_factor_diff_basis"] = "Not computed for 20-F/40-F filers."
    out["gating_level"] = gating_level(out["hard_flags"])
    return out


def gating_level(flags: list[dict]) -> str:
    levels = {f.get("level") for f in flags}
    if "block" in levels:
        return "block"
    if "caution" in levels:
        return "caution"
    return "none"


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: edgar.py TICKER [--no-docs]", file=sys.stderr)
        sys.exit(2)
    data = fetch_filings(sys.argv[1], read_documents="--no-docs" not in sys.argv)
    if not data["contact"]["configured"]:
        print("WARN: SEC_EDGAR_CONTACT not set; using a placeholder User-Agent contact.",
              file=sys.stderr)
    print(json.dumps(data, indent=2, default=str))
