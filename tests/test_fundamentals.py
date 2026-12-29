"""Financial statements: the math, no look-ahead, and only team D sees them."""
import json
from datetime import date, datetime, time, timezone

import pytest

from arena import pipeline
from arena.data.fundamentals import fundamentals_line, summarize
from arena.db.client import MemoryDB
from arena.llm.client import LLMClient
from fakes import FakePriceProvider, FakeResponse, FakeSession


def fact(start, end, val, filed, form="10-Q"):
    return {"start": start, "end": end, "val": val, "filed": filed, "form": form}


def company(extra_revenue=()):
    rev = [fact("2025-01-01", "2025-06-30", 190.0, "2025-08-01"),
           fact("2025-01-01", "2025-09-30", 300.0, "2025-11-01"),
           fact("2026-01-01", "2026-06-30", 215.0, "2026-08-01"),
           fact("2025-01-01", "2025-12-31", 400.0, "2026-02-01", "10-K"),
           fact("2026-01-01", "2026-09-30", 330.0, "2026-11-01"),
           *extra_revenue]
    return {"facts": {"us-gaap": {
        "Revenues": {"units": {"USD": rev}},
        # A tag the company stopped using: its old numbers must not be mixed with new revenue.
        "NetIncomeLoss": {"units": {"USD": [fact("2024-01-01", "2024-12-31", 999.0, "2025-02-01", "10-K")]}},
        "OperatingIncomeLoss": {"units": {"USD": [fact("2026-01-01", "2026-09-30", 66.0, "2026-11-01")]}},
        "EarningsPerShareDiluted": {"units": {"USD/shares": [
            fact("2025-01-01", "2025-09-30", 3.0, "2025-11-01"),
            fact("2025-01-01", "2025-12-31", 4.0, "2026-02-01", "10-K"),
            fact("2026-01-01", "2026-09-30", 3.6, "2026-11-01")]}},
        "LongTermDebt": {"units": {"USD": [{"end": "2026-09-30", "val": 50.0, "filed": "2026-11-01"}]}},
        "StockholdersEquity": {"units": {"USD": [{"end": "2026-09-30", "val": 100.0, "filed": "2026-11-01"}]}},
    }}}


def test_trailing_twelve_months_growth_and_margins():
    s = summarize(company(), date(2026, 12, 1), close=92.0)
    assert s["period_end"] == "2026-09-30" and s["months"] == 9
    assert s["revenue"] == pytest.approx(430.0) and s["revenue_is_ttm"]      # 400 + 330 - 300
    assert s["revenue_growth"] == pytest.approx(0.10)
    assert s["op_margin"] == pytest.approx(0.20)
    assert s["net_margin"] is None                       # stale tag ignored, not mixed in
    assert s["eps_ttm"] == pytest.approx(4.6) and s["pe"] == pytest.approx(20.0)
    assert s["debt_to_equity"] == pytest.approx(0.5)
    assert "revenue $0M (last 12 months), growth +10% vs the same 9 months" in fundamentals_line("AAPL", s)


def test_only_statements_filed_before_the_decision_day_are_used():
    # The 9-month report is filed on the decision day itself: it must wait until tomorrow.
    s = summarize(company(), date(2026, 11, 1), close=None)
    assert s["period_end"] == "2026-06-30" and s["filed"] == "2026-08-01"
    assert s["revenue"] == pytest.approx(425.0)           # 400 + 215 - 190
    # A later annual report (filed after the decision) changes nothing.
    later = fact("2026-01-01", "2026-12-31", 999.0, "2027-02-01", "10-K")
    assert summarize(company([later]), date(2026, 12, 1), None) == summarize(company(), date(2026, 12, 1), None)


def test_only_the_financials_team_sees_statements(monkeypatch):
    import test_daily_simulation as sim
    monkeypatch.setenv("SEC_USER_AGENT", "x test@example.com")
    prompts = []
    orig = LLMClient.json

    def spy(self, role, system, prompt, *a, **kw):
        prompts.append((role, prompt))
        return orig(self, role, system, prompt, *a, **kw)
    monkeypatch.setattr(LLMClient, "json", spy)
    session = FakeSession({
        "https://www.sec.gov/files/company_tickers.json":
            FakeResponse(200, json.dumps({"0": {"ticker": "AAPL", "cik_str": 320193}})),
        "https://data.sec.gov/api/xbrl/companyfacts/": FakeResponse(200, json.dumps(company())),
    })
    db, d = MemoryDB(), sim.DAYS[-1]
    pipeline.run(d, db, dry_run=True, session=session, price_provider=FakePriceProvider(sim.fake_bars()),
                 now=datetime.combine(d, time(23, 30), timezone.utc))
    analyst = [p for role, p in prompts if role == "analyst"]
    assert len(analyst) == 4                                       # A, B, C, D
    with_fin = [p for p in analyst if "FINANCIAL STATEMENTS" in p]
    assert len(with_fin) == 1 and "AAPL (period to 2026-09-30, filed 2026-11-01)" in with_fin[0]
