"""§82 B: regression discontinuity at the tick-table boundaries (H4; H1-H3 supporting).

Unit: valid common stock-day. Running variable x = ln(close_{t-1} / c); above c the tick is 2x or 5x larger.
Local linear on each side, uniform kernel, SE clustered by stock (ITT: assignment by the t-1 close).
Writes scratch/tick_size/out/b_rdd.txt and research/tick_size/plots/b_*.png.
Run: .venv/bin/python research/tick_size/b_rdd.py
"""
import sys
from math import erf, sqrt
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
PERIODS = {"P_post": (BOUNDARIES, lambda d: d >= pd.Timestamp(CHANGE_DATE)),
           "P_pre": ([1_000, 5_000, 10_000, 50_000, 100_000, 500_000], lambda d: d < pd.Timestamp(CHANGE_DATE))}
OUTCOMES = {"zero_ret": +1, "flat_day": +1, "move_pct": +1, "cs": +1, "park": 0, "fwd20": 0}  # 0 = two-sided
BANDS, MAIN_H, DONUT = [0.02, 0.05, 0.10], 0.05, 0.005
lines: list[str] = []


def out(s: str = "") -> None:
    print(s)
    lines.append(s)


def load() -> pd.DataFrame:
    d = pd.read_pickle(DATA / "daily.pkl")
    d["fwd20"] = d.groupby("symbol").adj_close.shift(-20) / d.adj_close - 1
    d = d[d.valid & ~d.is_pref]
    return d[["date", "symbol", "prev_close", "tick", *[o for o in OUTCOMES if o != "fwd20"], "fwd20"]]


def fit(df: pd.DataFrame, y: str, pooled: bool = False) -> tuple[float, float, int]:
    df = df.dropna(subset=[y])
    D = (df.x >= 0).astype(float).values
    if pooled:
        b = pd.get_dummies(df.c.astype(str)).astype(float)
        X = pd.concat([b.mul(df.x.values, axis=0).add_suffix("_x"), b.mul(df.x.values * D, axis=0).add_suffix("_Dx"),
                       b], axis=1)
        X.insert(0, "D", D)
    else:
        X = pd.DataFrame({"const": 1.0, "D": D, "x": df.x.values, "Dx": df.x.values * D}, index=df.index)
    f = sm.OLS(df[y].values, X.values).fit(cov_type="cluster", cov_kwds={"groups": pd.factorize(df.symbol)[0]})
    k = list(X.columns).index("D")
    return f.params[k], f.tvalues[k], len(df)


def holm(pvals: list[float]) -> list[float]:
    order = np.argsort(pvals)
    adj, running = [0.0] * len(pvals), 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (len(pvals) - rank) * pvals[i]))
        adj[i] = running
    return adj


def p_two(t: float) -> float:
    return 2 * (1 - 0.5 * (1 + erf(abs(t) / sqrt(2))))


def window(d: pd.DataFrame, cs: list[int], h: float) -> pd.DataFrame:
    parts = []
    for c in cs:
        x = np.log(d.prev_close / c)
        parts.append(d[x.abs() < h].assign(x=x[x.abs() < h], c=c))
    return pd.concat(parts)


def run_period(d: pd.DataFrame, name: str, cs: list[int]) -> dict:
    out(f"\n===== {name}: {d.date.min().date()}..{d.date.max().date()}, boundaries {cs}")
    w10 = window(d, cs, 0.10)
    res = {}
    for y, sign in OUTCOMES.items():
        out(f"\n[{y}] expected sign above c: {'+' if sign > 0 else 'two-sided'}  "
            f"(jump in level units; mean within +-10% = {w10[y].mean():.4f})")
        out(f"{'c':>8s} {'N(5%)':>8s} | " + " ".join(f"{'h=' + str(int(h * 100)) + '%':>16s}" for h in BANDS)
            + f" {'donut':>16s} | {'Holm p':>7s} confirmed")
        rows, pv = [], []
        for c in cs:
            wc = w10[w10.c == c]
            est = {h: fit(wc[wc.x.abs() < h], y) for h in BANDS}
            donut = fit(wc[(wc.x.abs() < MAIN_H) & (wc.x.abs() >= DONUT)], y)
            b5, t5, n5 = est[MAIN_H]
            signs = {np.sign(e[0]) for e in [*est.values(), donut]}
            if sign:
                ok = sign * t5 > 2 and signs == {sign}
            else:
                ok = abs(t5) > 2 and len(signs) == 1
            rows.append((c, n5, est, donut, ok))
            pv.append(p_two(t5))
        for (c, n5, est, donut, ok), hp in zip(rows, holm(pv), strict=True):
            cells = " ".join(f"{e[0]:+9.4f}({e[1]:+5.1f})" for e in [*est.values(), donut])
            out(f"{c:>8d} {n5:>8d} | {cells} | {hp:7.3f} {'YES' if ok else '-'}")
        pooled = {h: fit(w10[w10.x.abs() < h], y, pooled=True) for h in BANDS}
        out("  pooled: " + "  ".join(f"h={int(h * 100)}% {b:+.4f} (t {t:+.2f}, N {n})" for h, (b, t, n) in pooled.items()))
        res[y] = {"n_confirmed": sum(r[4] for r in rows), "pooled": pooled[MAIN_H],
                  "per_c": {r[0]: r[2][MAIN_H] for r in rows}}
    return res


def density(d: pd.DataFrame, cs: list[int], name: str) -> None:
    out(f"\n[density {name}] stock-days per 0.5% bin of x; log-count jump at c (local linear, +-10%)")
    fig, axes = plt.subplots(1, len(cs), figsize=(3.0 * len(cs), 2.8), sharey=False)
    for ax, c in zip(axes, cs, strict=True):
        x = np.log(d.prev_close / c)
        x = x[x.abs() < 0.10]
        edges = np.arange(-0.10, 0.1001, 0.005)
        cnt, _ = np.histogram(x, edges)
        mid = (edges[:-1] + edges[1:]) / 2
        df = pd.DataFrame({"x": mid, "y": np.log(np.maximum(cnt, 1)), "symbol": np.arange(len(mid))})
        Dv = (df.x >= 0).astype(float)
        X = np.column_stack([np.ones(len(df)), Dv, df.x, df.x * Dv])
        f = sm.OLS(df.y.values, X).fit(cov_type="HC1")
        out(f"  c={c:>7d}: N={len(x):>7d}  log jump {f.params[1]:+.3f} (t {f.tvalues[1]:+.2f})  "
            f"count just below {cnt[19]}, just above {cnt[20]}")
        ax.bar(mid * 100, cnt, width=0.45, color=np.where(mid < 0, "#7a9cc6", "#d9895b"))
        ax.axvline(0, color="k", lw=0.8)
        ax.set_title(f"{c:,}", fontsize=9)
        ax.set_xlabel("ln(p/c) %", fontsize=8)
        ax.tick_params(labelsize=7)
    fig.suptitle(f"Stock-day density around boundaries ({name})", fontsize=10)
    fig.tight_layout()
    fig.savefig(PLOTS / f"b_density_{name}.png", dpi=130)
    plt.close(fig)


def rdd_plot(d: pd.DataFrame, cs: list[int], y: str, label: str, name: str) -> None:
    fig, axes = plt.subplots(1, len(cs), figsize=(3.0 * len(cs), 2.9))
    w = window(d, cs, 0.10)
    for ax, c in zip(axes, cs, strict=True):
        wc = w[w.c == c].dropna(subset=[y])
        wc = wc.assign(bin=(np.floor(wc.x / 0.005) * 0.005 + 0.0025))
        b = wc.groupby("bin")[y].mean()
        ax.scatter(b.index * 100, b.values * 100, s=10, color=np.where(b.index < 0, "#3b6ea5", "#c0582b"))
        for side in (wc.x < 0, wc.x >= 0):
            s = wc[side]
            coef = np.polyfit(s.x, s[y], 1)
            xs = np.linspace(s.x.min(), s.x.max(), 20)
            ax.plot(xs * 100, np.polyval(coef, xs) * 100, color="k", lw=1)
        ax.axvline(0, color="grey", lw=0.6, ls="--")
        ax.set_title(f"{c:,}", fontsize=9)
        ax.set_xlabel("ln(p_{t-1}/c) %", fontsize=8)
        ax.tick_params(labelsize=7)
    axes[0].set_ylabel(label, fontsize=8)
    fig.suptitle(f"RDD at tick boundaries: {label} ({name}, 0.5% bins, linear fit each side within 10%)", fontsize=10)
    fig.tight_layout()
    fig.savefig(PLOTS / f"b_rdd_{y}_{name}.png", dpi=130)
    plt.close(fig)


def main() -> None:
    OUTDIR.mkdir(parents=True, exist_ok=True)
    d = load()
    summary = {}
    for name, (cs, in_period) in PERIODS.items():
        dp = d[in_period(d.date)]
        summary[name] = run_period(dp, name, cs)
        density(dp, cs, name)
        for y, lab in [("zero_ret", "zero-return days (%)"), ("cs", "Corwin-Schultz spread (%)"),
                       ("move_pct", "|move| on non-zero days (%)")]:
            rdd_plot(dp, cs, y, lab, name)

    out("\n[H4 verdict inputs] (P_post: pooled h=5% t, boundaries confirmed of 6; P_pre pooled for replication)")
    for y in ["zero_ret", "cs", "move_pct", "fwd20"]:
        po, pr = summary["P_post"][y], summary["P_pre"][y]
        out(f"  {y:9s} P_post pooled {po['pooled'][0]:+.4f} (t {po['pooled'][1]:+.2f}), confirmed {po['n_confirmed']}/6 | "
            f"P_pre pooled {pr['pooled'][0]:+.4f} (t {pr['pooled'][1]:+.2f}), confirmed {pr['n_confirmed']}/6")
    (OUTDIR / "b_rdd.txt").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
