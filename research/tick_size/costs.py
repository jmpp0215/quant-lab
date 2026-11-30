"""§82 H2 supporting, descriptive only: our own PBR fills vs the day's VWAP, against relative tick.

Signed cost = side x (avg fill / VWAP - 1), side +1 buy / -1 sell; VWAP = trading value / volume from
data/quant.db (KIS raw prices). rt from the previous trading day's close. No verdict (pre-registered).
Writes scratch/tick_size/out/costs.txt and research/tick_size/plots/costs_rt.png.
"""
import sqlite3
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import statsmodels.api as sm  # noqa: E402

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
from ticks import tick_size  # noqa: E402

OUTDIR, PLOTS = ROOT / "scratch" / "tick_size" / "out", HERE / "plots"


def ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def main() -> None:
    o = pd.read_sql("select trade_date, symbol, side, filled_qty, avg_fill_price from pbr_orders where filled_qty > 0",
                    ro(ROOT / "data" / "pbr_live.db"))
    o["date"] = o.trade_date.str.replace("-", "")
    px = pd.read_sql("select date, symbol, close, volume, trading_value from pead_price_raw where date >= '20260901'",
                     ro(ROOT / "data" / "quant.db")).sort_values(["symbol", "date"])
    px["prev_close"] = px.groupby("symbol").close.shift(1)
    o = o.merge(px, on=["date", "symbol"], how="left")
    o["vwap"] = o.trading_value / o.volume
    o["fill"] = o.avg_fill_price.astype(float)
    o["sign"] = np.where(o.side == "BUY", 1, -1)
    o["cost"] = o.sign * (o.fill / o.vwap - 1)
    o["rt"] = tick_size(o.prev_close.fillna(1), pd.to_datetime(o.date)) / o.prev_close
    o["rt_fill"] = tick_size(o.fill, pd.to_datetime(o.date)) / o.fill  # same-day tick, for reference
    ok = o.dropna(subset=["cost", "rt"])
    lines = [f"filled orders {len(o)}, with VWAP and rt {len(ok)} (BUY {int((ok.sign > 0).sum())}, SELL {int((ok.sign < 0).sum())})",
             f"signed cost vs VWAP: mean {ok.cost.mean() * 1e4:+.1f} bp, median {ok.cost.median() * 1e4:+.1f} bp",
             f"rt: median {ok.rt.median() * 100:.3f}%, range {ok.rt.min() * 100:.3f}..{ok.rt.max() * 100:.3f}%"]
    X = sm.add_constant(np.log(ok.rt))
    f = sm.OLS(ok.cost.values, X).fit(cov_type="HC1")
    lines.append(f"OLS cost ~ ln rt (HC1): slope {f.params.iloc[1] * 1e4:+.1f} bp per unit ln rt (t {f.tvalues.iloc[1]:+.2f}), "
                 f"R2 {f.rsquared:.3f}")
    ok = ok.assign(q=pd.qcut(ok.rt, 3, labels=["low", "mid", "high"]))
    for q, g in ok.groupby("q", observed=True):
        lines.append(f"  rt tercile {q}: n {len(g)}, rt median {g.rt.median() * 100:.3f}%, mean cost {g.cost.mean() * 1e4:+.1f} bp")
    print("\n".join(lines))
    OUTDIR.mkdir(parents=True, exist_ok=True)
    (OUTDIR / "costs.txt").write_text("\n".join(lines) + "\n")

    fig, ax = plt.subplots(figsize=(5.5, 3.8))
    for s, c, lab in [(1, "#c0582b", "buy"), (-1, "#3b6ea5", "sell")]:
        g = ok[ok.sign == s]
        ax.scatter(g.rt * 100, g.cost * 1e4, s=14, color=c, label=lab, alpha=0.8)
    xs = np.linspace(np.log(ok.rt.min()), np.log(ok.rt.max()), 20)
    ax.plot(np.exp(xs) * 100, (f.params.iloc[0] + f.params.iloc[1] * xs) * 1e4, color="k", lw=1)
    ax.set_xscale("log")
    ax.axhline(0, color="grey", lw=0.6)
    ax.set_xlabel("relative tick (%, log)")
    ax.set_ylabel("signed cost vs day VWAP (bp)")
    ax.set_title(f"Own PBR fills 2026-09..11 (n={len(ok)}), descriptive only", fontsize=9)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(PLOTS / "costs_rt.png", dpi=130)
    plt.close(fig)


if __name__ == "__main__":
    main()
