"""§82 E: intraday price-change frequency from KIS minute bars (H1, direct).

Per stock-day, over continuous-session minutes with volume (the 15:30 closing-auction bar is excluded; the first
bar has no previous minute): chg_freq = share of minutes whose close differs from the previous minute's close,
chg_pct = mean |dp|/p over changed minutes, chg_ticks = the same in ticks.
rt uses the previous trading day's raw close (KIS daily chart, unadjusted), fetched once per symbol.
Writes scratch/tick_size/out/e_intraday.txt and research/tick_size/plots/e_*.png.
Run after e_fetch.py: .venv/bin/python research/tick_size/e_intraday.py
"""
import sqlite3
import sys
import time
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.ticker  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import statsmodels.api as sm  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
from ticks import BOUNDARIES, tick_size  # noqa: E402

MIN = ROOT / "scratch" / "tick_size" / "minute"
OUTDIR, PLOTS = ROOT / "scratch" / "tick_size" / "out", HERE / "plots"
lines: list[str] = []


def out(s: str = "") -> None:
    print(s)
    lines.append(s)


def raw_daily(symbols: list[str]) -> pd.DataFrame:
    """Unadjusted daily close and trading value, 2025-11..2026-11, cached in minute.db (read-only KIS calls)."""
    db = sqlite3.connect(MIN / "minute.db")
    db.execute("create table if not exists daily (symbol text, date text, close real, tv real, primary key (symbol, date))")
    have = {s for (s,) in db.execute("select distinct symbol from daily")}
    todo = [s for s in symbols if s not in have]
    if todo:
        load_dotenv(ROOT / ".env")
        from quant.kis_client import KisClient
        c = KisClient("main")
        for sym in todo:
            rows = {}
            for start, end in [("20251101", "20260228"), ("20260301", "20260630"), ("20260701", "20261031"),
                               ("20261101", "20261130")]:
                r = c.daily_chart(sym, start, end, adjusted=False)
                for x in r.get("output2") or []:
                    if x.get("stck_bsop_date"):
                        rows[x["stck_bsop_date"]] = (float(x["stck_clpr"]), float(x.get("acml_tr_pbmn") or 0))
                time.sleep(0.06)
            db.executemany("insert or replace into daily values (?,?,?,?)",
                           [(sym, d, v[0], v[1]) for d, v in rows.items()])
            db.commit()
    return pd.read_sql("select * from daily", db)


def day_metrics(bars: pd.DataFrame) -> pd.DataFrame:
    b = bars[bars.hhmmss < "153000"].sort_values(["symbol", "date", "hhmmss"]).copy()
    b["prev"] = b.groupby(["symbol", "date"]).close.shift(1)
    b = b[b.prev.notna() & (b.volume > 0)]
    b["chg"] = b.close != b.prev
    b["dp"] = (b.close - b.prev).abs()
    b["tick"] = tick_size(b.prev, pd.to_datetime(b.date))
    g = b.groupby(["symbol", "date"])
    m = g.agg(minutes=("chg", "size"), chg_freq=("chg", "mean"))
    ch = b[b.chg].assign(pct=lambda x: x.dp / x.prev, ticks=lambda x: x.dp / x.tick).groupby(["symbol", "date"])
    m = m.join(ch.agg(chg_pct=("pct", "mean"), chg_ticks=("ticks", "mean")))
    return m.reset_index()


def fit(df: pd.DataFrame, y: str, xs: list[str], fe: str = "date"):
    df = df.dropna(subset=[y, *xs])
    X = pd.concat([df[xs], pd.get_dummies(df[fe]).astype(float)], axis=1)
    return sm.OLS(df[y].values, X.values).fit(cov_type="cluster", cov_kwds={"groups": pd.factorize(df.symbol)[0]}), df


def main() -> None:
    OUTDIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(MIN / "minute.db")
    bars = pd.read_sql("select * from bar", db)
    sample = pd.read_csv(MIN / "sample.csv", dtype={"symbol": str})
    done = pd.read_sql("select * from done", db)
    out(f"stock-days fetched {len(done)} (empty {int((done.n == 0).sum())}), bars {len(bars)}, "
        f"symbols with data {bars.symbol.nunique()} of {sample.symbol.nunique()}")

    m = day_metrics(bars)
    daily = raw_daily(sorted(sample.symbol.unique())).sort_values(["symbol", "date"])
    daily["prev_close"] = daily.groupby("symbol").close.shift(1)
    daily["prev_tv"] = daily.groupby("symbol").tv.shift(1)
    m = m.merge(daily[["symbol", "date", "close", "prev_close", "prev_tv"]], on=["symbol", "date"], how="left")
    last_bar = bars[bars.hhmmss == "153000"][["symbol", "date", "close"]].rename(columns={"close": "auction_close"})
    m = m.merge(last_bar, on=["symbol", "date"], how="left")
    agree = np.isclose(m.close, m.auction_close)
    out(f"daily raw close == 15:30 auction bar close on {agree.mean() * 100:.1f}% of stock-days "
        f"(mismatches {int((~agree).sum())})")
    m = m[(m.minutes >= 30) & (m.prev_tv > 0)].copy()
    m["rt"] = tick_size(m.prev_close, pd.to_datetime(m.date)) / m.prev_close
    m["log_rt"], m["log_tv"] = np.log(m.rt), np.log(m.prev_tv)
    out(f"analysis sample: {len(m)} stock-days (>= 30 traded minutes), {m.symbol.nunique()} stocks, "
        f"{m.date.nunique()} days; rt median {m.rt.median() * 100:.3f}%")
    out(f"means: chg_freq {m.chg_freq.mean():.3f}, chg_pct {m.chg_pct.mean() * 100:.3f}%, "
        f"chg_ticks {m.chg_ticks.mean():.2f}")

    out("\n[regression] y ~ ln rt + ln prev-day trading value + date FE, SE clustered by stock")
    iqr = m.log_rt.quantile(0.75) - m.log_rt.quantile(0.25)
    res = {}
    for y in ["chg_freq", "chg_pct", "chg_ticks"]:
        f, used = fit(m, y, ["log_rt", "log_tv"])
        res[y] = (f.params[0], f.tvalues[0])
        out(f"  {y:9s} beta {f.params[0]:+.5f} (t {f.tvalues[0]:+.2f}), IQR effect {f.params[0] * iqr:+.5f}, "
            f"N {len(used)}; y mean {used[y].mean():.5f}")

    out("\n[pooled RDD, h=10%] jump above c (boundary-specific intercepts and slopes, date FE not used)")
    parts = []
    for c in BOUNDARIES:
        x = np.log(m.prev_close / c)
        parts.append(m[x.abs() < 0.10].assign(x=x[x.abs() < 0.10], c=c))
    w = pd.concat(parts)
    out("  stock-days by boundary: " + ", ".join(f"{c:,}: {int((w.c == c).sum())}" for c in BOUNDARIES))
    for y in ["chg_freq", "chg_pct"]:
        df = w.dropna(subset=[y])
        D = (df.x >= 0).astype(float)
        b = pd.get_dummies(df.c.astype(str)).astype(float)
        X = pd.concat([D.rename("D"), b, b.mul(df.x, axis=0).add_suffix("_x"), b.mul(df.x * D, axis=0).add_suffix("_Dx")],
                      axis=1)
        f = sm.OLS(df[y].values, X.values).fit(cov_type="cluster", cov_kwds={"groups": pd.factorize(df.symbol)[0]})
        out(f"  {y:9s} jump {f.params[0]:+.5f} (t {f.tvalues[0]:+.2f}), N {len(df)}")

    out(f"\n[E verdict input] chg_freq beta {res['chg_freq'][0]:+.5f} (t {res['chg_freq'][1]:+.2f}); "
        f"chg_pct beta {res['chg_pct'][0]:+.5f} (t {res['chg_pct'][1]:+.2f})")
    plot(m)
    (OUTDIR / "e_intraday.txt").write_text("\n".join(lines) + "\n")


def plot(m: pd.DataFrame) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(10, 3.8))
    for ax, (y, lab, k) in zip(axes, [("chg_freq", "minutes with a price change (%)", 100),
                                      ("chg_ticks", "ticks per price change", 1)], strict=True):
        ax.scatter(m.rt * 100, m[y] * k, s=4, alpha=0.25, color="#3b6ea5")
        bins = m.assign(bin=pd.qcut(m.log_rt, 12, labels=False)).groupby("bin").agg(x=("rt", "median"), y=(y, "mean"))
        ax.plot(bins.x * 100, bins.y * k, "o-", color="#c0582b", ms=4, label="12-bin mean")
        ax.set_xscale("log")
        ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:g}"))
        ax.xaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
        ax.set_xticks([0.05, 0.1, 0.2, 0.3])
        ax.set_xlabel("relative tick (%, log; previous close)")
        ax.set_ylabel(lab)
        ax.grid(alpha=0.3)
        ax.legend(fontsize=8)
    fig.suptitle("Intraday (1-minute) price changes vs relative tick, KOSPI sample near tick boundaries, 2025-12..2026-11",
                 fontsize=10)
    fig.tight_layout()
    fig.savefig(PLOTS / "e_rt_vs_intraday.png", dpi=130)
    plt.close(fig)


if __name__ == "__main__":
    main()
