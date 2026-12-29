"""Financial statements (재무제표) from SEC EDGAR's free XBRL "company facts" API.

Each number comes from a 10-Q/10-K and carries the date it was filed. A decision for day D only
sees numbers filed BEFORE day D (the filing date has no time, so same-day filings wait a day).
"""
import time
from datetime import date, timedelta

from arena.data.filings import load_cik_map
from arena.http import TIMEOUT

FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

# Several tags mean the same thing; per company the one with the newest period wins.
DURATION = {
    "revenue": ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "RevenuesNetOfInterestExpense",
                "RegulatedAndUnregulatedOperatingRevenue"],
    "op_income": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"],
    "eps": ["EarningsPerShareDiluted"],
    "op_cash": ["NetCashProvidedByUsedInOperatingActivities"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment"],
}
INSTANT = {"debt": ["LongTermDebt", "LongTermDebtNoncurrent"], "equity": ["StockholdersEquity"]}
MAX_AGE_DAYS = 200   # a company with no statement filed for this long is left out (changed tags, merger)


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _visible(facts: dict, tags: list[str], before: date) -> list[dict]:
    """The facts of the best tag, filed before `before`; a restated period keeps its latest filing."""
    best = []
    for tag in tags:
        units = facts.get(tag, {}).get("units", {})
        rows = [r for u in units.values() for r in u if _d(r["filed"]) < before]
        latest = {}
        for r in sorted(rows, key=lambda r: r["filed"]):
            latest[(r.get("start"), r["end"])] = r
        rows = list(latest.values())
        if rows and (not best or max(r["end"] for r in rows) > max(r["end"] for r in best)):
            best = rows
    return best


def _days(r: dict) -> int:
    return (_d(r["end"]) - _d(r["start"])).days


def _period(rows: list[dict]):
    """Latest year-to-date (or full-year) value, the same period a year earlier, and the trailing
    12 months (last annual + this YTD - last year's YTD). Any part may be None."""
    rows = [r for r in rows if r.get("start")]
    if not rows:
        return None
    end = max(r["end"] for r in rows)
    cur = max((r for r in rows if r["end"] == end), key=_days)   # the longest = year to date
    n = _days(cur)

    def near(r, target_end, length):
        return abs((_d(r["end"]) - target_end).days) <= 10 and abs(_days(r) - length) <= 10
    prior = next((r for r in rows if near(r, _d(end) - timedelta(days=364), n)), None)
    if 350 <= n <= 380:
        ttm = cur["val"]
    else:
        annual = next((r for r in rows if near(r, _d(cur["start"]) - timedelta(days=1), 364)), None)
        ttm = annual["val"] + cur["val"] - prior["val"] if annual and prior else None
    growth = cur["val"] / prior["val"] - 1 if prior and prior["val"] and prior["val"] > 0 else None
    return {"end": end, "months": round(n / 30.4), "filed": cur["filed"], "val": cur["val"], "ttm": ttm,
            "growth": growth}


def summarize(company_facts: dict, before: date, close: float | None) -> dict | None:
    facts = company_facts.get("facts", {}).get("us-gaap", {})
    p = {k: _period(_visible(facts, tags, before)) for k, tags in DURATION.items()}
    rev = p.pop("revenue")
    if not rev or not rev["val"] or (before - _d(rev["filed"])).days > MAX_AGE_DAYS:
        return None
    # Only numbers for exactly the same period as revenue: tags go stale when a company switches.
    p = {k: v if v and v["end"] == rev["end"] and v["months"] == rev["months"] else None for k, v in p.items()}
    inst = {}
    for k, tags in INSTANT.items():
        rows = [r for r in _visible(facts, tags, before) if r["end"] == rev["end"]]
        inst[k] = rows[0]["val"] if rows else None

    def margin(k):
        return p[k]["val"] / rev["val"] if p[k] else None
    eps_ttm = p["eps"]["ttm"] if p["eps"] else None
    cash = (p["op_cash"]["val"] - p["capex"]["val"]) if p["op_cash"] and p["capex"] else None
    return {
        "period_end": rev["end"], "months": rev["months"], "filed": rev["filed"],
        "revenue": rev["ttm"] if rev["ttm"] is not None else rev["val"], "revenue_is_ttm": rev["ttm"] is not None,
        "revenue_growth": rev["growth"], "op_margin": margin("op_income"), "net_margin": margin("net_income"),
        "eps_ttm": eps_ttm, "eps_growth": p["eps"]["growth"] if p["eps"] else None,
        "fcf_margin": cash / rev["val"] if cash is not None else None,
        "debt_to_equity": inst["debt"] / inst["equity"] if inst["debt"] is not None and inst["equity"] else None,
        "pe": close / eps_ttm if close and eps_ttm and eps_ttm > 0 else None,
    }


def _money(v: float) -> str:
    return f"${v / 1e9:,.1f}B" if abs(v) >= 1e9 else f"${v / 1e6:,.0f}M"


def fundamentals_line(t: str, s: dict) -> str:
    def pc(v):
        return f"{v * 100:+.0f}%" if v is not None else "n/a"
    span = "last 12 months" if s["revenue_is_ttm"] else f"{s['months']} months"
    parts = [f"revenue {_money(s['revenue'])} ({span}), growth {pc(s['revenue_growth'])} vs the same "
             f"{s['months']} months a year earlier"]
    if s["op_margin"] is not None:
        parts.append(f"operating margin {s['op_margin'] * 100:.0f}%")
    if s["net_margin"] is not None:
        parts.append(f"net margin {s['net_margin'] * 100:.0f}%")
    if s["eps_ttm"] is not None:  # P/E and EPS need the 12-month figure
        parts.append(f"EPS ${s['eps_ttm']:.2f} last 12 months")
    if s["eps_growth"] is not None:
        parts.append(f"EPS growth {pc(s['eps_growth'])}")
    if s["pe"] is not None:
        parts.append(f"P/E {s['pe']:.0f}")
    if s["fcf_margin"] is not None:
        parts.append(f"free cash flow {s['fcf_margin'] * 100:.0f}% of revenue")
    if s["debt_to_equity"] is not None:   # negative equity (big buybacks) makes the ratio meaningless
        parts.append(f"long-term debt/equity {s['debt_to_equity']:.2f}" if s["debt_to_equity"] >= 0
                     else "negative shareholder equity")
    return f"{t} (period to {s['period_end']}, filed {s['filed']}): " + ", ".join(parts)


def load_fundamentals(session, tickers: list[str], before: date, closes: dict[str, float],
                      delay: float = 0.15) -> dict:
    """{ticker: summary} for tickers with usable statements, plus {"errors": {...}}."""
    out, errors = {}, {}
    cik_map = load_cik_map(session)
    for t in tickers:
        cik = cik_map.get(t.upper())
        if cik is None:
            continue   # ETFs like SPY have no statements
        try:
            r = session.get(FACTS_URL.format(cik=cik), timeout=TIMEOUT)
            if r.status_code != 200:
                errors[t] = f"HTTP {r.status_code}"
                continue
            s = summarize(r.json(), before, closes.get(t))
            if s:
                out[t] = s
        except Exception as e:   # one company's odd data must not stop the others
            errors[t] = f"{type(e).__name__}: {e}"[:120]
        if delay:
            time.sleep(delay)
    return {"by_ticker": out, "errors": errors, "as_of_filed_before": before.isoformat()}
