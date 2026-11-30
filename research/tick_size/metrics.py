"""§82 stock-day and stock-month metrics from the raw-price panel.

Assignment variables use t-1 (day) or end of m-1 (month) information only. Days on which the raw/adjusted
ratio moves (split, merge, rights issue) are not valid observations: their raw price change is not a trade.
Outputs scratch/tick_size/daily.pkl and monthly.pkl. Run: .venv/bin/python research/tick_size/metrics.py
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).parent
OUT = HERE.parents[1] / "scratch" / "tick_size"
sys.path.insert(0, str(HERE))
from ticks import tick_size  # noqa: E402

K = 3 - 2 * np.sqrt(2)


def corwin_schultz(h0, l0, h1, l1, c0):
    """Two-day Corwin-Schultz (2012) spread for days (t, t+1), with their overnight-return adjustment."""
    up = np.where(l1 > c0, l1 - c0, 0.0)
    down = np.where(h1 < c0, c0 - h1, 0.0)
    h1, l1 = h1 - up + down, l1 - up + down
    beta = np.log(h0 / l0) ** 2 + np.log(h1 / l1) ** 2
    gamma = np.log(np.maximum(h0, h1) / np.minimum(l0, l1)) ** 2
    alpha = (np.sqrt(2 * beta) - np.sqrt(beta)) / K - np.sqrt(gamma / K)
    s = 2 * (np.exp(alpha) - 1) / (1 + np.exp(alpha))
    return np.maximum(s, 0.0)


def daily(p: pd.DataFrame) -> pd.DataFrame:
    p = p.sort_values(["symbol", "date"]).reset_index(drop=True)
    g = p.groupby("symbol", sort=False)
    prev, nxt = g.shift(1), g.shift(-1)
    ratio = p.close / p.adj_close
    ratio_jump = pd.Series(~np.isclose(ratio, ratio.groupby(p.symbol).shift(1), rtol=1e-3), index=p.index)
    p["corp_action"] = ratio_jump & prev.close.notna()

    p["prev_close"] = prev.close
    p["rt"] = tick_size(prev.close.fillna(1), p.date) / prev.close
    p["valid"] = (p.volume > 0) & (prev.volume > 0) & prev.close.notna() & ~p.corp_action & ~p.ohlc_imprecise
    p["zero_ret"] = (p.close == prev.close).astype(float)
    p["flat_day"] = (p.high == p.low).astype(float)
    moved = p.close != prev.close
    p["move_pct"] = (p.close / prev.close - 1).abs().where(moved)
    p["move_ticks"] = ((p.close - prev.close).abs() / p.tick).where(moved)
    p["park"] = np.log(p.high / p.low)
    p["ltv"] = np.log(p.trading_value.where(p.trading_value > 0))
    p["ret"] = p.adj_close / prev.adj_close - 1
    p["lret"] = np.log1p(p.ret)

    nxt_ratio_jump = ratio_jump.groupby(p.symbol).shift(-1).fillna(True).astype(bool)
    next_ok = (nxt.volume > 0) & ~nxt_ratio_jump & ~nxt.ohlc_imprecise.fillna(True).astype(bool)
    p["cs"] = pd.Series(corwin_schultz(p.high, p.low, nxt.high, nxt.low, p.close)).where(next_ok & p.valid)
    # Abdi-Ranaldo term (c_t - eta_t)(c_t - eta_{t+1}) on log prices; averaged per month below
    eta = (np.log(p.high) + np.log(p.low)) / 2
    p["ar_term"] = ((np.log(p.close) - eta) * (np.log(p.close) - eta.groupby(p.symbol).shift(-1))).where(
        next_ok & p.valid)
    for c in ["zero_ret", "flat_day", "move_pct", "move_ticks", "park", "ltv", "ret", "lret"]:
        p.loc[~p.valid, c] = np.nan
    p["month"] = p.date.dt.to_period("M")
    return p


def monthly(d: pd.DataFrame) -> pd.DataFrame:
    d = d.copy()
    d["lret_lag"] = d.groupby("symbol").lret.shift(1)
    d.loc[d.groupby(["symbol", "month"]).cumcount() == 0, "lret_lag"] = np.nan  # keep pairs inside the month
    g = d.groupby(["symbol", "month"])
    m = g.agg(n_valid=("valid", "sum"), zero_ret=("zero_ret", "mean"), flat_day=("flat_day", "mean"),
              move_pct=("move_pct", "mean"), move_ticks=("move_ticks", "mean"), cs=("cs", "mean"),
              park=("park", "mean"), ltv=("ltv", "mean"), rv=("lret", "std"), ar_mean=("ar_term", "mean"),
              last_close=("close", "last"), last_adj=("adj_close", "last"), mcap_end=("mcap", "last"),
              tv_mean=("trading_value", "mean"), is_pref=("is_pref", "first"), sector=("sector", "first"),
              exits_early=("exits_early", "first"))
    m["ar"] = np.sqrt(np.maximum(4 * m.ar_mean, 0))
    cov = g.apply(lambda x: x.lret.cov(x.lret_lag), include_groups=False)
    ac1 = g.apply(lambda x: x.lret.corr(x.lret_lag), include_groups=False)
    m["ac1"], m["roll"] = ac1, 2 * np.sqrt(np.maximum(-cov, 0))
    m = m.reset_index().sort_values(["symbol", "month"])

    # Assignment and controls from the end of m-1 (previous row must be the previous calendar month)
    first_day = d.groupby("month").date.min()
    s = m.groupby("symbol")
    prev_ok = s.month.shift(1) == m.month - 1
    lc = s.last_close.shift(1).where(prev_ok)
    m["rt"] = tick_size(lc.fillna(1), m.month.map(first_day)) / lc
    m["log_rt"] = np.log(m.rt)
    m["log_p"] = np.log(lc)
    m["log_mcap"] = np.log(s.mcap_end.shift(1).where(prev_ok))
    m["mcap_missing"] = m.log_mcap.isna().astype(float)
    m["log_mcap"] = m.log_mcap.fillna(0)
    m["log_tv"] = np.log(s.tv_mean.shift(1).where(prev_ok & (s.tv_mean.shift(1) > 0)))
    m["ret"] = m.last_adj / s.last_adj.shift(1).where(prev_ok) - 1
    m["ret_lag1"] = m.groupby("symbol").ret.shift(1)
    m["mom"] = m.groupby("symbol").ret.transform(
        lambda r: np.log1p(r).shift(2).rolling(11, min_periods=11).sum().pipe(np.expm1))
    return m.drop(columns=["ar_mean"])


if __name__ == "__main__":
    panel = pd.read_pickle(OUT / "panel.pkl")
    d = daily(panel)
    d.to_pickle(OUT / "daily.pkl")
    m = monthly(d)
    m.to_pickle(OUT / "monthly.pkl")
    v = d[d.valid & ~d.is_pref]
    print(f"daily rows {len(d)}, valid common {len(v)}, corp-action days {int(d.corp_action.sum())}")
    print(f"monthly rows {len(m)}, with rt and >=15 valid days (common) "
          f"{int(((m.n_valid >= 15) & m.rt.notna() & ~m.is_pref).sum())}")
