"""Tests for the asset tracker's whole-portfolio figures."""

from datetime import date
from decimal import Decimal

import pytest

from quant import tracker


def D(x) -> Decimal:
    return Decimal(str(x))


def snaps(*pairs):
    return [(d, D(v)) for d, v in pairs]


class TestGrowthIndex:
    def test_single_account_chains_returns(self):
        idx = tracker.growth_index(
            {"a": snaps(("d1", 100), ("d2", 110), ("d3", 121))}, {})

        assert idx == [("d1", 1), ("d2", D("1.1")), ("d3", D("1.21"))]

    def test_deposit_is_not_a_gain(self):
        idx = tracker.growth_index(
            {"a": snaps(("d1", 100), ("d2", 160))},
            {"a": snaps(("d2", 50))})

        assert idx[-1] == ("d2", D("1.1"))

    def test_deposit_on_missed_day_nets_on_next_snapshot(self):
        idx = tracker.growth_index(
            {"a": snaps(("d1", 100), ("d3", 160)), "b": snaps(("d2", 100))},
            {"a": snaps(("d2", 50))})

        # d2: a has no snapshot, b's first snapshot -> no gain yet.
        # d3: a gains 10 on a base of 100 (a) + 100 (b carried).
        assert [v for _, v in idx] == [1, 1, D("1.05")]

    def test_later_account_enlarges_base_without_jump(self):
        idx = tracker.growth_index(
            {"a": snaps(("d1", 100), ("d2", 110), ("d3", 110)),
             "b": snaps(("d2", 1000), ("d3", 1100))}, {})

        # d3: b gains 100 on a base of 110 + 1000.
        assert idx[1] == ("d2", D("1.1"))
        assert idx[2][1] == D("1.1") * (1 + D(100) / D(1110))

    def test_deposit_before_first_snapshot_is_ignored(self):
        idx = tracker.growth_index(
            {"a": snaps(("d2", 100), ("d3", 100))}, {"a": snaps(("d1", 100))})

        assert [v for _, v in idx] == [1, 1]

    def test_empty(self):
        assert tracker.growth_index({}, {}) == []


class TestDrawdown:
    IDX = [("d1", D(1)), ("d2", D("1.2")), ("d3", D("0.9")), ("d4", D("1.5"))]

    def test_series_is_relative_to_running_peak(self):
        assert tracker.drawdown_series(self.IDX) == [
            ("d1", 0), ("d2", 0), ("d3", D("-0.25")), ("d4", 0)]

    def test_max_drawdown(self):
        assert tracker.max_drawdown(self.IDX) == D("-0.25")

    def test_max_drawdown_empty(self):
        assert tracker.max_drawdown([]) is None


class TestVolatility:
    def test_constant_returns_have_zero_vol(self):
        idx = [("d1", D(1)), ("d2", D("1.1")), ("d3", D("1.21"))]
        assert tracker.volatility(idx) == 0

    def test_annualises_sample_stdev(self):
        idx = [("d1", D(1)), ("d2", D("1.01")), ("d3", D("1.01")),
               ("d4", D("1.0201"))]
        # returns 0.01, 0, 0.01: mean 1/150, sample var 1/30000
        expected = (D(1) / D(30000)).sqrt() * D(252).sqrt()
        assert tracker.volatility(idx) == pytest.approx(expected)

    def test_too_few_points(self):
        assert tracker.volatility([("d1", D(1)), ("d2", D(2))]) is None


class TestHoldings:
    def test_sums_same_name_across_accounts_and_adds_cash(self):
        rows = [
            {"total": D(1300), "cash": D(100), "positions": [
                {"symbol": "A", "name": "에이", "qty": 2, "price": "500"},
                {"symbol": "B", "name": "비", "qty": 1, "price": "200"}]},
            {"total": D(450), "cash": D(50), "positions": [
                {"symbol": "A", "name": "에이", "qty": 1, "price": "400"}]},
        ]

        assert tracker.holdings(rows) == [
            ("에이", D(1400)), ("비", D(200)), ("현금", D(150))]

    def test_foreign_positions_use_implied_rate(self):
        # 1000 KRW of total is foreign: 2 + 3 USD -> 200 KRW per USD.
        rows = [{"total": D(1500), "cash": D(300), "positions": [
            {"symbol": "K", "name": "케이", "qty": 1, "price": "200"},
            {"symbol": "X", "name": "X", "qty": 1, "price": "2", "currency": "USD"},
            {"symbol": "Y", "name": "Y", "qty": 1, "price": "3", "currency": "USD"}]}]

        assert dict(tracker.holdings(rows)) == {
            "Y": D(600), "X": D(400), "현금": D(300), "케이": D(200)}

    def test_hhi(self):
        assert tracker.hhi([D("0.5"), D("0.5")]) == D("0.5")
        assert tracker.hhi([D(1)]) == 1


class TestMonthsToGoal:
    def test_already_reached(self):
        assert tracker.months_to_goal(D(100), D(100), D(0), D(0)) == 0

    def test_contributions_only(self):
        assert tracker.months_to_goal(D(0), D(100), D(30), D(0)) == 4

    def test_growth_shortens_it(self):
        # 12% a year compounds 100 past 112 just after month 12.
        assert tracker.months_to_goal(D(100), D("111.9"), D(0), D("0.12")) == 12

    def test_unreachable(self):
        assert tracker.months_to_goal(D(100), D(200), D(0), D(0)) is None

    def test_month_after(self):
        assert tracker.month_after(date(2026, 10, 31), 3) == "2027-01"
        assert tracker.month_after(date(2026, 1, 15), 0) == "2026-01"


class TestImpliedRate:
    def test_foreign_share_of_total_over_own_currency_value(self):
        row = {"total": D(1500), "cash": D(300), "positions": [
            {"symbol": "K", "qty": 1, "price": "200"},
            {"symbol": "X", "qty": 2, "price": "2.5", "currency": "USD"}]}
        assert tracker.implied_rate(row) == D(200)

    def test_none_without_foreign_positions(self):
        row = {"total": D(100), "cash": D(0), "positions": [
            {"symbol": "K", "qty": 1, "price": "100"}]}
        assert tracker.implied_rate(row) is None


class TestFxSplit:
    def test_price_and_fx_effects_sum_to_krw_gain(self):
        # Bought $100 at 1,500 (150,000원); now $110 at 1,300 (143,000원).
        [s] = tracker.fx_split([{"symbol": "A", "name": "에이", "qty": 1,
                                 "price": "110", "currency": "USD",
                                 "cost": "100", "cost_krw": "150000"}], D(1300))

        assert s.buy_rate == 1500
        assert s.price_effect == D(15000)       # +$10 at 1,500
        assert s.fx_effect == D(-22000)         # $110 x (1,300 - 1,500)
        assert s.price_effect + s.fx_effect == s.value_krw - s.cost_krw

    def test_skips_krw_and_costless_positions(self):
        positions = [{"symbol": "K", "qty": 1, "price": "100"},
                     {"symbol": "X", "qty": 1, "price": "1", "currency": "USD"}]
        assert tracker.fx_split(positions, D(1300)) == []


class TestBenchmarkSeries:
    # newest-first, like the candle cache; no candle on 10-03 (holiday)
    CANDLES = [{"timestamp": f"2026-10-0{d}T00:00:00.000+09:00", "closePrice": c}
               for d, c in [(5, "110"), (2, "105"), (1, "100")]]

    def test_returns_from_first_date_using_last_close_at_or_before(self):
        dates = ["2026-10-01", "2026-10-03", "2026-10-05"]
        assert tracker.benchmark_series(self.CANDLES, dates) == [
            0, D("0.05"), D("0.1")]

    def test_no_close_before_first_date(self):
        assert tracker.benchmark_series(self.CANDLES, ["2026-09-30"]) == [None]


class TestContributions:
    @staticmethod
    def snap(date, cash, positions, total=None):
        value = sum((D(p["price"]) * p["qty"] for p in positions), D(0))
        return {"date": date, "cash": D(cash), "positions": positions,
                "total": D(total) if total is not None else D(cash) + value}

    def total(self, rows):
        return sum((r["amount"] for r in rows), D(0))

    def test_price_moves_by_holding_and_sum_matches_gain(self):
        a = [self.snap("d1", 100, [{"symbol": "A", "name": "에이", "qty": 10, "price": "100"},
                                   {"symbol": "B", "name": "비", "qty": 5, "price": "200"}]),
             self.snap("d2", 100, [{"symbol": "A", "name": "에이", "qty": 10, "price": "110"},
                                   {"symbol": "B", "name": "비", "qty": 5, "price": "190"}])]
        rows = tracker.contributions({"x": a}, {}, {}, "d1", "d2")

        assert {(r["name"], r["amount"]) for r in rows} == {("에이", D(100)), ("비", D(-50))}
        assert self.total(rows) == D(50)

    def test_deposit_is_not_gain_and_dividend_has_its_own_row(self):
        a = [self.snap("d1", 100, [{"symbol": "A", "qty": 1, "price": "100"}]),
             self.snap("d2", 1180, [{"symbol": "A", "qty": 1, "price": "100"}])]
        rows = tracker.contributions({"x": a}, {"x": [("d2", D(1000))]},
                                     {"x": [("d2", D(80))]}, "d1", "d2")

        assert [(r["name"], r["kind"], r["amount"]) for r in rows] == [("배당", "dividend", D(80))]

    def test_foreign_split_into_price_and_rate(self):
        # $10 x 10 shares at 1,300 -> $11 at 1,200; $100 cash
        def usd(date, price, rate):
            return {"date": date, "cash": D(100) * D(rate),
                    "total": (D(100) + D(price) * 10) * D(rate),
                    "positions": [{"symbol": "X", "name": "엑스", "qty": 10,
                                   "price": str(price), "currency": "USD"}]}
        rows = tracker.contributions({"o": [usd("d1", 10, 1300), usd("d2", 11, 1200)]},
                                     {}, {}, "d1", "d2")
        got = {(r["name"], r["kind"]): r["amount"] for r in rows}

        assert got[("엑스", "stock")] == D(13000)        # +$10 at 1,300
        assert got[("환율", "fx")] == D(-11000) + D(-10000)  # $110 and $100 cash x -100
        assert self.total(rows) == D(210 * 1200 - 200 * 1300)

    def test_trade_slippage_lands_in_other(self):
        # bought 1 B at 100 (close 100) but cash fell by 103
        a = [self.snap("d1", 1000, []),
             self.snap("d2", 897, [{"symbol": "B", "qty": 1, "price": "100"}])]
        rows = tracker.contributions({"x": a}, {}, {}, "d1", "d2")

        assert [(r["name"], r["amount"]) for r in rows] == [("기타", D(-3))]

    def test_only_steps_ending_in_the_window(self):
        a = [self.snap(d, 0, [{"symbol": "A", "qty": 1, "price": str(p)}])
             for d, p in [("2026-09-30", 100), ("2026-10-01", 110), ("2026-10-02", 130)]]
        rows = tracker.contributions({"x": a}, {}, {}, "2026-10-02", "2026-10-31")
        assert self.total(rows) == D(20)


class TestOverseasGainsTax:
    def test_net_gain_over_deduction_taxed_at_22_percent(self):
        rows = [{"pnl": "2000", "rate": "1400"},   # 2,800,000
                {"pnl": "-100", "rate": "1300"}]   # -130,000
        t = tracker.overseas_gains_tax(rows)
        assert t["pnl_krw"] == D(2670000)
        assert t["taxable"] == D(170000)
        assert t["tax"] == D(37400)

    def test_under_deduction_is_untaxed(self):
        t = tracker.overseas_gains_tax([{"pnl": "1000", "rate": "1400"}])
        assert (t["taxable"], t["tax"]) == (0, 0)

    def test_buy_rate_converts_cost_at_the_buy_date_rate(self):
        # bought $1000 at 1500, sold for $1200 less $2 fee at 1300:
        # (1198 * 1300) - (1000 * 1500) = 57,400, not 198 * 1300 = 257,400
        row = {"pnl": "198", "rate": "1300", "cost": "1000", "proceeds": "1200",
               "fee": "2", "buy_rate": "1500"}
        assert tracker.overseas_gains_tax([row])["pnl_krw"] == D(57400)

    def test_dollar_gain_can_be_a_won_loss(self):
        row = {"pnl": "50", "rate": "1300", "cost": "1000", "proceeds": "1050",
               "fee": "0", "buy_rate": "1400"}
        assert tracker.sell_pnl_krw(row) == D(1365000 - 1400000)

    def test_missing_buy_rate_falls_back_to_sell_rate(self):
        row = {"pnl": "198", "rate": "1300", "cost": "1000", "proceeds": "1200",
               "fee": "2", "buy_rate": None}
        assert tracker.sell_pnl_krw(row) == D(257400)


class TestBuyRate:
    @staticmethod
    def pos(qty, cost="1000", cost_krw="1500000", symbol="A"):
        return {"symbol": symbol, "qty": qty, "cost": cost, "cost_krw": cost_krw}

    def test_rate_is_krw_cost_over_usd_cost(self):
        snaps = [("2026-10-20", [self.pos(5)])]
        assert tracker.buy_rate(snaps, "A", "2026-10-23", 5) == D(1500)

    def test_takes_the_latest_snapshot_two_days_before(self):
        snaps = [("2026-10-19", [self.pos(5, cost_krw="1400000")]),
                 ("2026-10-21", [self.pos(5)]),
                 # labeled the day before the sale but taken after it
                 ("2026-10-22", [self.pos(5, cost_krw="9999999")])]
        assert tracker.buy_rate(snaps, "A", "2026-10-23", 5) == D(1500)

    def test_skips_a_snapshot_holding_fewer_than_were_sold(self):
        # ON 2026-10-23: 1 share left, cost_krw still the 5-share figure
        snaps = [("2026-10-19", [self.pos(5)]),
                 ("2026-10-21", [self.pos(1, cost="200", cost_krw="1500000")])]
        assert tracker.buy_rate(snaps, "A", "2026-10-23", 4) == D(1500)

    def test_none_without_cost_krw(self):
        snaps = [("2026-03-01", [{"symbol": "A", "qty": 5}]),
                 ("2026-03-02", [self.pos(5, symbol="B")])]
        assert tracker.buy_rate(snaps, "A", "2026-03-17", 5) is None


class TestRollingFan:
    def test_quantiles_over_every_start(self):
        # steady +1%/day: every window k days long returns 1.01^k - 1
        values = [1.01 ** i for i in range(50)]
        fan = tracker.rolling_fan(values, horizon=5, min_paths=10)

        assert fan["days"] == [0, 1, 2, 3, 4, 5]
        assert fan["p50"][3] == pytest.approx(1.01 ** 3 - 1)
        assert fan["p5"][3] == pytest.approx(fan["p95"][3])
        assert fan["n"][5] == 45

    def test_stops_when_too_few_windows(self):
        fan = tracker.rolling_fan([1.0] * 12, horizon=100, min_paths=10)
        assert fan["days"][-1] == 2

    def test_cost_charged_at_start_and_every_period(self):
        fan = tracker.rolling_fan([1.0] * 100, horizon=25, min_paths=10,
                                  cost=0.01, cost_every=20)
        assert fan["p50"][0] == pytest.approx(-0.01)
        assert fan["p50"][19] == pytest.approx(-0.01)
        assert fan["p50"][20] == pytest.approx(0.99 ** 2 - 1)

    def test_percentile_interpolates_and_clamps(self):
        fan = {"days": [10], "p5": [-0.1], "p25": [0.0], "p50": [0.05],
               "p75": [0.1], "p95": [0.2]}
        assert tracker.fan_percentile(fan, 10, 0.025) == pytest.approx(37.5)
        assert tracker.fan_percentile(fan, 10, -0.5) == 0.0
        assert tracker.fan_percentile(fan, 10, 0.5) == 100.0
        assert tracker.fan_percentile(fan, 11, 0.0) is None


ENTRY = """---
recorded: 2026-10-19
resolve_by: 2026-12-31
confidence: 50
scored: true
after_the_fact: false
status: open                  # open | resolved
outcome:                      # hit | miss | partial | void
---

# 앤트로픽은 2026년 안에 상장한다

## 예측
- **주장:** 앤트로픽이 2026년 안에 미국 거래소에 상장한다.
"""


class TestPredictions:
    def test_parses_frontmatter_title_and_claim(self):
        e = tracker.parse_prediction(ENTRY)
        assert (e["resolve_by"], e["confidence"], e["status"], e["outcome"]) == (
            "2026-12-31", 50, "open", None)
        assert e["scored"] is True and e["after_the_fact"] is False
        assert e["title"] == "앤트로픽은 2026년 안에 상장한다"
        assert e["claim"] == "앤트로픽이 2026년 안에 미국 거래소에 상장한다."

    def test_stats_count_only_scored_resolved(self):
        def e(outcome, conf, scored=True, status="resolved"):
            return {"outcome": outcome, "confidence": conf, "scored": scored, "status": status}
        entries = [e("hit", 70), e("miss", 75), e("partial", 30), e("void", 50),
                   e("hit", 90, scored=False), e(None, 60, status="open")]
        st = tracker.prediction_stats(entries)
        assert st["resolved"] == 3
        assert st["hit_rate"] == pytest.approx(0.5)
        assert st["by_confidence"] == [{"bucket": 30, "n": 1, "hit_rate": 0.5},
                                       {"bucket": 70, "n": 2, "hit_rate": 0.5}]


class TestIsaPaid:
    DEPOSITS = [("2026-10-20", D(999)), ("2026-11-03", D(1000000)), ("2027-01-05", D(500000))]

    def test_adds_deposits_after_the_entry_date(self):
        p = tracker.isa_paid(D(13510023), D(2000000), "2026-10-23", self.DEPOSITS,
                             date(2026, 12, 1))
        assert (p["total"], p["this_year"], p["added"]) == (D(15010023), D(3000000), D(1500000))

    def test_new_year_counts_only_that_years_deposits(self):
        p = tracker.isa_paid(D(13510023), D(2000000), "2026-10-23", self.DEPOSITS,
                             date(2027, 2, 1))
        assert p["this_year"] == D(500000)

    def test_unknown_this_year_stays_unknown_in_the_entry_year(self):
        p = tracker.isa_paid(D(100), None, "2026-10-23", [], date(2026, 12, 1))
        assert (p["total"], p["this_year"]) == (D(100), None)


class TestExposures:
    ROWS = [
        {"account": "isa", "total": D(3000), "cash": D(500), "positions": [
            {"symbol": "102110", "name": "TIGER 200", "qty": 10, "price": "100"},
            {"symbol": "379790", "name": "유로(H)", "qty": 5, "price": "100"},
            {"symbol": "133690", "name": "나스닥", "qty": 10, "price": "100"}]},
        {"account": "ovs", "total": D(1300 * 15), "cash": D(1300 * 5), "positions": [
            {"symbol": "AMZN", "name": "아마존", "qty": 1, "price": "10", "currency": "USD"}]},
    ]

    def test_etfs_by_table_stocks_by_currency_cash_by_account(self):
        rows = {(r["account"], r["name"]): r for r in tracker.exposures(self.ROWS)}
        assert (rows[("isa", "유로(H)")]["region"], rows[("isa", "유로(H)")]["currency"]) == ("유럽", "KRW")
        assert rows[("isa", "나스닥")]["currency"] == "USD"
        assert rows[("ovs", "아마존")]["value"] == D(13000)
        assert (rows[("ovs", "현금")]["currency"], rows[("ovs", "현금")]["value"]) == ("USD", D(6500))
        assert rows[("isa", "현금")]["currency"] == "KRW"

    def test_breakdown_shares_sum_to_one(self):
        b = dict(tracker.breakdown(tracker.exposures(self.ROWS), "currency"))
        assert sum(b.values()) == 1
        assert b["USD"] == (D(1000) + D(13000) + D(6500)) / (D(3000) + D(19500))


class TestAccountRisk:
    def idx(self, *vals):
        return [(f"d{i}", D(v)) for i, v in enumerate(vals)]

    def test_risk_shares_sum_to_one_and_cash_account_adds_nothing(self):
        index = {"a": self.idx(1, 1.02, 0.99, 1.03, 1.0),
                 "b": self.idx(1, 0.99, 1.01, 0.98, 1.0),
                 "cash": self.idx(1, 1, 1, 1, 1)}
        r = tracker.account_risk(index, {"a": D(600), "b": D(300), "cash": D(100)})

        assert set(r["accounts"]) == {"a", "b"}
        assert sum(x["risk_share"] for x in r["accounts"].values()) == pytest.approx(1.0)
        assert r["corr"]["a|b"] < 0          # they move opposite here
        assert r["accounts"]["a"]["weight"] == pytest.approx(0.6)

    def test_only_common_dates_are_used(self):
        index = {"a": [("d0", D(1)), ("d1", D(1.1)), ("d2", D(1.21)), ("d3", D(1.1))],
                 "b": [("d0", D(1)), ("d2", D(1.05)), ("d3", D(1.0))]}
        r = tracker.account_risk(index, {"a": D(1), "b": D(1)})
        assert r["days"] == 2

    def test_too_little_history(self):
        r = tracker.account_risk({"a": self.idx(1, 1.1)}, {"a": D(1)})
        assert r["accounts"] == {} and r["portfolio_vol"] is None


class TestPerformance:
    @staticmethod
    def dates(n, month_every=None):
        """n dates; a new month every `month_every` dates if given."""
        if month_every is None:
            return [f"2026-01-{i + 1:02d}" for i in range(n)]
        return [f"{2020 + (i // month_every) // 12}-{(i // month_every) % 12 + 1:02d}-{i % month_every + 1:02d}"
                for i in range(n)]

    @staticmethod
    def levels(rets):
        out, v = [1.0], 1.0
        for r in rets:
            v *= 1 + r
            out.append(v)
        return out

    def test_recovers_known_betas_and_alpha(self):
        k = [0.01, -0.02, 0.015, 0.005, -0.01, 0.02, -0.005, 0.01, 0.0, -0.015, 0.012, 0.003]
        n = [0.004, 0.01, -0.012, 0.02, 0.006, -0.01, 0.015, -0.004, 0.008, 0.002, -0.006, 0.011]
        acct = [0.001 + 0.5 * a + 0.3 * b for a, b in zip(k, n, strict=True)]   # cash flat
        d = self.dates(len(k) + 1)
        idx = list(zip(d, (D(v) for v in self.levels(acct)), strict=True))
        cum = lambda rs: [D(v - 1) for v in self.levels(rs)]   # noqa: E731
        p = tracker.performance(idx, {"k": cum(k), "n": cum(n)}, [D(0)] * len(d))

        assert p["freq"] == "daily" and p["n"] == 12
        assert p["beta"]["k"] == pytest.approx(0.5, abs=1e-9)
        assert p["beta"]["n"] == pytest.approx(0.3, abs=1e-9)
        assert p["alpha"] == pytest.approx(0.001 * 252, abs=1e-9)
        assert p["r2"] == pytest.approx(1.0)

    def test_sharpe_sortino_and_drawdown(self):
        rets = [0.02, -0.01, 0.03, -0.02, 0.01]
        d = self.dates(6)
        idx = list(zip(d, (D(v) for v in self.levels(rets)), strict=True))
        p = tracker.performance(idx, {}, [D(0)] * 6)
        mean = sum(rets) / 5
        sd = (sum((r - mean) ** 2 for r in rets) / 4) ** 0.5
        down = ((0.01 ** 2 + 0.02 ** 2) / 5) ** 0.5
        assert p["sharpe"] == pytest.approx(mean / sd * 252 ** 0.5)
        assert p["sortino"] == pytest.approx(mean / down * 252 ** 0.5)
        assert p["mdd"] == pytest.approx(-0.02)   # peak after +3%, then -2%

    def test_excess_over_cash(self):
        # Account earns exactly the cash rate: zero excess, so Sharpe ~0.
        cash = [0.001] * 6
        d = self.dates(7)
        idx = list(zip(d, (D(v) for v in self.levels(cash)), strict=True))
        p = tracker.performance(idx, {}, [D(v - 1) for v in self.levels(cash)])
        assert p["cum"] == pytest.approx(1.001 ** 6 - 1)
        assert p["sharpe"] is None or abs(p["sharpe"]) < 1e-6

    def test_switches_to_month_ends(self):
        rets = [0.01 if i % 3 else -0.005 for i in range(13 * 3 - 1)]
        d = self.dates(13 * 3, month_every=3)   # 13 months, 3 dates each
        idx = list(zip(d, (D(v) for v in self.levels(rets)), strict=True))
        p = tracker.performance(idx, {}, [D(0)] * len(d))
        assert p["freq"] == "monthly" and p["n"] == 12
        assert p["end"] == d[-1]

    def test_missing_benchmark_dates_dropped_and_too_short(self):
        d = self.dates(6)
        idx = list(zip(d, (D(1 + i / 100) for i in range(6)), strict=True))
        k = [None, D(0), D(0.01), D(0.02), D(0.01), D(0.03)]
        p = tracker.performance(idx, {"k": k}, [D(0)] * 6)
        assert p["start"] == d[1] and p["n"] == 4
        assert p["beta"] == {}            # too few points for a regression
        assert tracker.performance(idx[:4], {}, [D(0)] * 4) is None


class TestDaysToExit:
    def test_days_at_ten_percent_of_daily_value_slowest_first(self):
        rows = tracker.days_to_exit(
            [{"symbol": "A", "name": "에이", "value": D(1_000_000)},
             {"symbol": "B", "name": "비", "value": D(500_000)},
             {"symbol": "C", "name": "씨", "value": D(1)}],
            {"A": D(100_000_000), "B": D(1_000_000)})
        assert [(r["symbol"], r["days"]) for r in rows] == [("C", None), ("B", D(5)), ("A", D("0.1"))]


class TestRiskGrade:
    def test_boundaries_and_floor(self):
        g = tracker.risk_grade({"single": 0.10, "liquidity": 25})
        assert [i["grade"] for i in g["items"]] == ["A+", "D"]
        assert g["gpa"] == pytest.approx((4.3 + 1.0) / 2)

    def test_mean_maps_down_to_letter(self):
        g = tracker.risk_grade({"single": 0.227, "top5": 0.573, "vol": 0.142,
                                "crisis": 0.216, "currency": 0.56, "liquidity": 0.18})
        assert [i["grade"] for i in g["items"]] == ["B", "B+", "B+", "B+", "A", "A+"]
        assert g["gpa"] == pytest.approx(21.2 / 6)
        assert g["letter"] == "B+"

    def test_missing_measures_skipped(self):
        assert tracker.risk_grade({"vol": None}) == {}
        assert [i["key"] for i in tracker.risk_grade({"crisis": 0.6})["items"]] == ["crisis"]
        assert tracker.risk_grade({"crisis": 0.6})["letter"] == "F"

    def test_cap_headroom(self):
        grades = [tracker.risk_grade({"cap": v})["items"][0]["grade"] for v in (0.76, 0.95, 1.05, 1.2)]
        assert grades == ["A+", "A-", "C", "F"]

    def test_letter_exact_points(self):
        assert tracker.letter(4.3) == "A+" and tracker.letter(3.69) == "B+" and tracker.letter(0.2) == "F"
