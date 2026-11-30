"""§82 C: boundary-crossing event study vs placebo levels (0.8c, 1.25c).

Day 0 = the close crosses a level of the period's table. Clean events: the previous 20 closes all on the origin
side, at least 40 trading days after the same stock's previous event (boundary or placebo), full [-20, +20]
window, and the window does not straddle the 2023-01-25 table change.
Writes scratch/tick_size/out/c_event.txt and research/tick_size/plots/c_*.png.
Run: .venv/bin/python research/tick_size/c_event.py
"""
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import statsmodels.api as sm  # noqa: E402

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from ticks import BOUNDARIES, CHANGE_DATE  # noqa: E402

DATA = HERE.parents[1] / "scratch" / "tick_size"
OUTDIR, PLOTS = DATA / "out", HERE / "plots"
PRE_BOUNDS = [1_000, 5_000, 10_000, 50_000, 100_000, 500_000]
W, GAP = 20, 40
METRICS = ["zero_ret", "flat_day", "cs", "park", "ltv"]
lines: list[str] = []


def out(s: str = "") -> None:
    print(s)
    lines.append(s)


def levels(bounds: list[int]) -> list[tuple[float, str, int]]:
    lv = [(float(c), "boundary", c) for c in bounds]
    lv += [(c * 0.8, "placebo", c) for c in bounds] + [(c * 1.25, "placebo", c) for c in bounds]
    assert not {x for x, k, _ in lv if k == "placebo"} & {float(c) for c in bounds}
    return lv


def find_events(d: pd.DataFrame) -> pd.DataFrame:
    """d: common stocks, sorted by symbol/date, one row per stock-day (valid or not)."""
    change = pd.Timestamp(CHANGE_DATE)
    close = d.close.values
    prev = d.groupby("symbol").close.shift(1).values
    pos = d.groupby("symbol").cumcount().values
    n_sym = d.groupby("symbol").symbol.transform("size").values
    cands = []
    for period, bounds, mask in [("P_pre", PRE_BOUNDS, d.date < change), ("P_post", BOUNDARIES, d.date >= change)]:
        for lvl, kind, c in levels(bounds):
            up = (prev < lvl) & (close >= lvl)
            down = (prev >= lvl) & (close < lvl)
            for direction, hit in [("up", up), ("down", down)]:
                idx = np.flatnonzero(hit & mask.values & d.valid.values & (pos >= W) & (pos + W < n_sym))
                cands.append(pd.DataFrame({"i": idx, "period": period, "level": lvl, "kind": kind, "c": c,
                                           "dir": direction}))
    ev = pd.concat(cands, ignore_index=True)
    # Clean origin: the previous W closes all on the origin side of the level
    win = np.stack([close[ev.i.values - k] for k in range(1, W + 1)], axis=1)
    origin_ok = np.where(ev.dir == "up", (win < ev.level.values[:, None]).all(1), (win >= ev.level.values[:, None]).all(1))
    ev = ev[origin_ok]
    # Window must not straddle the table change
    dates = d.date.values
    ev = ev[(dates[ev.i - W] >= np.datetime64(change)) == (dates[ev.i + W] >= np.datetime64(change))]
    ev = ev.assign(symbol=d.symbol.values[ev.i], date=dates[ev.i]).sort_values(["symbol", "i"])
    keep, last = [], {}
    for row in ev.itertuples():
        if row.symbol in last and row.i - last[row.symbol] < GAP:
            continue
        keep.append(row.Index)
        last[row.symbol] = row.i
    return ev.loc[keep].reset_index(drop=True)


def event_panel(d: pd.DataFrame, ev: pd.DataFrame) -> dict[str, np.ndarray]:
    rel = np.arange(-W, W + 1)
    idx = ev.i.values[:, None] + rel[None, :]
    mkt = d[d.valid].groupby("date").ret.mean()
    ar = d.ret.values - d.date.map(mkt).values
    panel = {m: np.where(d.valid.values[idx], d[m].values[idx], np.nan) for m in METRICS}
    panel["ar"] = np.where(d.valid.values[idx], ar[idx], np.nan)
    return panel


def cluster_diff(y: np.ndarray, is_boundary: np.ndarray, groups: np.ndarray) -> tuple[float, float, float, int]:
    ok = ~np.isnan(y)
    X = sm.add_constant(is_boundary[ok].astype(float))
    f = sm.OLS(y[ok], X).fit(cov_type="cluster", cov_kwds={"groups": pd.factorize(groups[ok])[0]})
    return f.params[0], f.params[1], f.tvalues[1], int(ok.sum())


def main() -> None:
    OUTDIR.mkdir(parents=True, exist_ok=True)
    d = pd.read_pickle(DATA / "daily.pkl")
    d = d[~d.is_pref].sort_values(["symbol", "date"]).reset_index(drop=True)
    ev = find_events(d)
    p = event_panel(d, ev)
    pre, post = slice(0, W), slice(W + 1, 2 * W + 1)
    out("Events (clean, de-overlapped):")
    out(ev.groupby(["period", "kind", "dir"]).size().unstack().to_string())
    out(ev[ev.kind == "boundary"].groupby(["period", "c", "dir"]).size().unstack().to_string())

    with np.errstate(all="ignore"):
        chg = {m: np.nanmean(p[m][:, post], 1) - np.nanmean(p[m][:, pre], 1) for m in METRICS}
        car_post = np.nansum(p["ar"][:, post], 1)
        car_pre = np.nansum(p["ar"][:, pre], 1)
    isb = (ev.kind == "boundary").values
    res = {}
    for direction in ["up", "down"]:
        sel = (ev.dir == direction).values
        exp = "+" if direction == "up" else "-"
        out(f"\n[{direction}-crossings] change = mean(+1..+20) - mean(-20..-1); boundary minus placebo, "
            f"SE clustered by stock. Expected sign for zero_ret/cs: {exp}")
        out(f"{'metric':10s} {'placebo chg':>12s} {'boundary-placebo':>17s} {'t':>7s} {'N':>6s}")
        for m in METRICS:
            a, b, t, n = cluster_diff(chg[m][sel], isb[sel], ev.symbol.values[sel])
            out(f"{m:10s} {a:12.5f} {b:17.5f} {t:7.2f} {n:6d}")
            res[(direction, m)] = (b, t)
        for name, car in [("CAR(+1,+20)", car_post), ("CAR(-20,-1)", car_pre)]:
            a, b, t, n = cluster_diff(car[sel], isb[sel], ev.symbol.values[sel])
            out(f"{name:10s} placebo {a * 100:+.3f}%  boundary-placebo {b * 100:+.3f}%  t {t:+.2f}  N {n}")
            res[(direction, name)] = (b, t)
        for period in ["P_pre", "P_post"]:
            ps = sel & (ev.period == period).values
            a, b, t, n = cluster_diff(chg["zero_ret"][ps], isb[ps], ev.symbol.values[ps])
            a2, b2, t2, _ = cluster_diff(car_post[ps], isb[ps], ev.symbol.values[ps])
            out(f"  {period}: zero_ret diff {b:+.4f} (t {t:+.2f}); CAR(+1,+20) diff {b2 * 100:+.3f}% (t {t2:+.2f}); N {n}")

    plot_paths(ev, p)
    (OUTDIR / "c_event.txt").write_text("\n".join(lines) + "\n")


def plot_paths(ev: pd.DataFrame, p: dict[str, np.ndarray]) -> None:
    rel = np.arange(-W, W + 1)
    ar = np.nan_to_num(p["ar"].copy())
    ar[:, W] = 0.0  # day 0 is the crossing itself
    fig, axes = plt.subplots(2, 2, figsize=(10, 6.4), sharex=True)
    for col, direction in enumerate(["up", "down"]):
        for kind, color in [("boundary", "#c0582b"), ("placebo", "#3b6ea5")]:
            s = ((ev.dir == direction) & (ev.kind == kind)).values
            cum = np.cumsum(ar[s], 1)
            cum = cum - cum[:, [W]]  # zero at day 0
            axes[0, col].plot(rel, cum.mean(0) * 100, color=color, label=f"{kind} (n={s.sum()})")
            with np.errstate(all="ignore"):
                z = p["zero_ret"][s]
                base = np.nanmean(z[:, :W], 1, keepdims=True)
                axes[1, col].plot(rel, np.nanmean(z - base, 0) * 100, color=color, label=kind)
        axes[0, col].set_title(f"{direction}-crossings: CAR (%, 0 at day 0; day-0 AR excluded)", fontsize=9)
        axes[1, col].set_title(f"{direction}-crossings: zero-return days minus pre-window mean (%p)", fontsize=9)
        for r in range(2):
            axes[r, col].axvline(0, color="grey", lw=0.6, ls="--")
            axes[r, col].axhline(0, color="grey", lw=0.6)
            axes[r, col].grid(alpha=0.3)
        axes[0, col].legend(fontsize=8)
        axes[1, col].set_xlabel("trading days relative to crossing")
    fig.suptitle("Tick-boundary crossings vs placebo levels (0.8c, 1.25c), KOSPI common 2020-01..2026-09", fontsize=10)
    fig.tight_layout()
    fig.savefig(PLOTS / "c_car.png", dpi=130)
    plt.close(fig)


if __name__ == "__main__":
    main()
