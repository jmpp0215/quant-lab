"""Build the KOSPI stock-day panel on actually-traded (raw) prices.

Inputs (read-only, local):
- scratch/_survivorship.db pead_price_raw: daily OHLCV 2020-01-02.., 994 KOSPI symbols incl. 51 that stop
  before 2026-09 (delisted etc.). Prices are split-adjusted as of the 2026-09-02/03 backfill
  (research/pbr.md §23), and rows from 2026-09-14 on carry Naver's unified-quote close (§24), so the panel
  ends 2026-09-11.
- scratch/_raw_prices.db raw: KIS raw closes for the 322 symbols whose stored prices are adjusted.
  r = raw close / stored close restores O/H/L/C (x r) and volume (/ r).
- pead_quarterly_normalized issued_shares (DART, by filing date): point-in-time shares for market cap.
- FinanceDataReader KRX-DESC: industry (KSIC; its Sector column is empty), current snapshot only, so
  delisted symbols are "unknown" (cached to scratch/tick_size/sector.csv).

Output: scratch/tick_size/panel.pkl. Run: .venv/bin/python research/tick_size/panel.py
"""
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
OUT = ROOT / "scratch" / "tick_size"
sys.path.insert(0, str(HERE))
from ticks import tick_size  # noqa: E402

END = "20260911"
OFF_GRID_SYMBOL_MAX = 0.01  # symbols with more off-grid closes than this are adjusted series we can't restore


def ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def sectors() -> pd.DataFrame:
    cache = OUT / "sector.csv"
    if not cache.exists():
        import FinanceDataReader as fdr
        df = fdr.StockListing("KRX-DESC")
        df[df.Market == "KOSPI"][["Code", "Industry"]].to_csv(cache, index=False)
    return pd.read_csv(cache, dtype={"Code": str}).rename(columns={"Code": "symbol", "Industry": "sector"})


def build() -> tuple[pd.DataFrame, dict]:
    db = ro(ROOT / "scratch" / "_survivorship.db")
    p = pd.read_sql(f"select * from pead_price_raw where date <= '{END}'", db)
    raw = pd.read_sql("select symbol, date, close as raw_close from raw", ro(ROOT / "scratch" / "_raw_prices.db"))
    p = p.merge(raw, on=["symbol", "date"], how="left")
    p["r"] = p.raw_close.div(p.close).where(p.symbol.isin(set(raw.symbol)), 1.0)
    stats = {"rows_in": len(p), "symbols_in": p.symbol.nunique(), "restored_symbols": raw.symbol.nunique(),
             "restored_rows_missing_raw": int(p.r.isna().sum())}
    p = p.dropna(subset=["r"])

    p["date"] = pd.to_datetime(p.date)
    stored_close = p.close.copy()
    for c in ["open", "high", "low", "close"]:
        p[c] = p[c] * p.r
    p["volume"] = p.volume / p.r
    p["tick"] = tick_size(p.close, p.date)
    p["on_grid"] = np.isclose(np.round(p.close / p.tick) * p.tick, p.close, atol=1e-6)

    off_share = 1 - p.groupby("symbol").on_grid.mean()
    bad = off_share[off_share > OFF_GRID_SYMBOL_MAX].index
    stats["dropped_off_grid_symbols"] = sorted(bad)
    stats["dropped_off_grid_rows"] = int((~p.on_grid & ~p.symbol.isin(bad)).sum())
    keep = ~p.symbol.isin(bad) & p.on_grid
    p, stored_close = p[keep].copy(), stored_close[keep]

    # Restored O/H/L inherit the stored series' won rounding (up to 0.5 x r won), so they fall off the grid and
    # can end up below the exact raw close. Snap them to the tick grid where that error is under half a tick
    # (r < tick); otherwise the day's range is unknowable and the row is flagged.
    restored = ~np.isclose(p.r, 1.0, rtol=1e-3)
    for c in ["open", "high", "low"]:
        t = tick_size(p[c], p.date)
        p[c] = np.where(restored, np.round(p[c] / t) * t, p[c])
    p["high"] = p[["high", "open", "close"]].max(axis=1)
    p["low"] = p[["low", "open", "close"]].min(axis=1)
    p["ohlc_imprecise"] = (restored & (p.r >= p.tick)) | (p.low <= 0)
    stats["ohlc_imprecise_rows"] = int(p.ohlc_imprecise.sum())

    # Market cap at t from the latest filing strictly before t, carried across later splits:
    # raw_t x shares_t = stored_t x (shares_filing x r_filing) while only splits/merges happen.
    sh = pd.read_sql("select symbol, rcept_dt, quarterly_value as shares from pead_quarterly_normalized "
                     "where metric = 'issued_shares' and quarterly_value > 0", db)
    sh["rcept"] = pd.to_datetime(sh.rcept_dt) + pd.Timedelta(days=1)  # usable from the next day
    r_at = p[["symbol", "date", "r"]].sort_values("date")
    sh = pd.merge_asof(sh.sort_values("rcept"), r_at.rename(columns={"date": "rcept"}),
                       on="rcept", by="symbol", direction="backward")
    sh["shares_stored_basis"] = sh.shares * sh.r.fillna(1.0)
    # On the stored basis only issuance/buybacks move the count; a filing 5x off the symbol's median is a
    # unit or parsing error in the DART value (e.g. 229640 implied a 2,860-trillion-won cap).
    rel = sh.shares_stored_basis / sh.groupby("symbol").shares_stored_basis.transform("median")
    stats["bad_share_filings"] = int((~rel.between(0.2, 5)).sum())
    sh = sh[rel.between(0.2, 5)]
    p = p.assign(stored_close=stored_close).sort_values("date")
    p = pd.merge_asof(p, sh[["symbol", "rcept", "shares_stored_basis"]].sort_values("rcept"),
                      left_on="date", right_on="rcept", by="symbol", direction="backward")
    p["mcap"] = p.stored_close * p.shares_stored_basis

    sec = sectors().set_index("symbol").sector
    # Preferred shares aren't in the listing; they take their common stock's industry (code ending in 0).
    p["sector"] = p.symbol.map(sec).fillna((p.symbol.str[:5] + "0").map(sec))
    p["sector"] = p.sector.fillna("unknown")
    p["is_pref"] = p.symbol.str[5] != "0"
    last = p.groupby("symbol").date.transform("max")
    p["exits_early"] = last < pd.Timestamp(END) - pd.Timedelta(days=14)

    p = p.sort_values(["symbol", "date"]).reset_index(drop=True)
    p["adj_close"] = p.stored_close  # split-adjusted as of the backfill: use for returns, never for ticks
    cols = ["date", "symbol", "open", "high", "low", "close", "adj_close", "volume", "trading_value", "tick", "mcap",
            "sector", "is_pref", "exits_early", "ohlc_imprecise"]
    p = p[cols]
    stats.update(rows_out=len(p), symbols_out=p.symbol.nunique(),
                 mcap_missing_rows=float(p.mcap.isna().mean()),
                 exits_early_symbols=int(p[p.exits_early].symbol.nunique()),
                 pref_symbols=int(p[p.is_pref].symbol.nunique()),
                 sector_unknown_symbols=int(p[p.sector == "unknown"].symbol.nunique()))
    return p, stats


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    panel, stats = build()
    panel.to_pickle(OUT / "panel.pkl")
    for k, v in stats.items():
        print(f"{k}: {v}")
