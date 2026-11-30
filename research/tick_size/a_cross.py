"""§82 A: cross-section of relative tick (H1, H2, H3).

Writes scratch/tick_size/out/a_cross.txt and research/tick_size/plots/a_*.png.
Run: .venv/bin/python research/tick_size/a_cross.py
"""
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.ticker  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import statsmodels.api as sm  # noqa: E402
import statsmodels.formula.api as smf  # noqa: E402

HERE = Path(__file__).parent
DATA = HERE.parents[1] / "scratch" / "tick_size"
OUTDIR, PLOTS = DATA / "out", HERE / "plots"
NXT_START = pd.Period("2025-03", "M")
CHANGE = pd.Period("2023-01", "M")  # January 2023 is assigned on the old table (first day of the month)

OUTCOMES = ["zero_ret", "flat_day", "move_pct", "cs", "ar", "rv", "park", "ac1", "roll"]
CONTROLS = "log_mcap + mcap_missing + log_tv + C(month) + C(sector)"
lines: list[str] = []


def out(s: str = "") -> None:
    print(s)
    lines.append(s)


def sample(m: pd.DataFrame, pref: bool = False) -> pd.DataFrame:
    s = m[m.rt.notna() & m.log_tv.notna()]
    return s if pref else s[~s.is_pref]


def micro(m: pd.DataFrame) -> pd.DataFrame:
    return sample(m)[lambda x: x.n_valid >= 15]


def fe_reg(df: pd.DataFrame, y: str, extra: str = "") -> tuple[float, float, int]:
    d = df.dropna(subset=[y]).copy()
    d["month"] = d.month.astype(str)
    f = smf.ols(f"{y} ~ log_rt {extra} + {CONTROLS}", d).fit(
        cov_type="cluster", cov_kwds={"groups": pd.factorize(d.symbol)[0]})
    return f.params["log_rt"], f.tvalues["log_rt"], int(f.nobs)


def quintile_table(s: pd.DataFrame) -> pd.DataFrame:
    s = s.copy()
    s["q"] = s.groupby("month").log_rt.transform(lambda x: pd.qcut(x.rank(method="first"), 5, labels=False) + 1)
    per_month = s.groupby(["month", "q"])[["rt"] + OUTCOMES].mean()
    return per_month.groupby("q").mean()


def nw_mean(x: pd.Series, lags: int = 3) -> tuple[float, float, float]:
    x = x.dropna()
    f = sm.OLS(x.values, np.ones(len(x))).fit(cov_type="HAC", cov_kwds={"maxlags": lags})
    return f.params[0], f.tvalues[0], f.bse[0]


def h3(m: pd.DataFrame, label: str) -> dict:
    s = sample(m).dropna(subset=["ret"]).copy()
    s["q"] = s.groupby("month").log_rt.transform(lambda x: pd.qcut(x.rank(method="first"), 5, labels=False) + 1)
    ew = s.groupby(["month", "q"]).ret.mean().unstack()
    vs = s[s.mcap_missing == 0].assign(w=lambda x: np.exp(x.log_mcap))
    vw = vs.groupby(["month", "q"]).apply(lambda x: np.average(x.ret, weights=x.w), include_groups=False).unstack()
    res = {}
    out(f"\n[H3 {label}] quintile portfolio monthly returns (%), months={len(ew)}")
    out("  EW " + "  ".join(f"Q{q}={ew[q].mean() * 100:+.2f}" for q in ew.columns))
    out("  VW " + "  ".join(f"Q{q}={vw[q].mean() * 100:+.2f}" for q in vw.columns))
    for name, tab in [("EW", ew), ("VW", vw)]:
        b, t, se = nw_mean(tab[5] - tab[1])
        res[name] = (b, t)
        out(f"  {name} Q5-Q1 = {b * 100:+.3f}%/mo  NW t = {t:+.2f}  MDE(2.8se) = {2.8 * se * 100:.3f}%/mo")

    fm = s.dropna(subset=["ret_lag1", "mom"])
    for spec, xs in [("(i)", ["log_rt", "log_mcap", "mcap_missing", "log_tv", "ret_lag1", "mom"]),
                     ("(ii)+log_p", ["log_rt", "log_p", "log_mcap", "mcap_missing", "log_tv", "ret_lag1", "mom"])]:
        coefs = []
        for mo, g in fm.groupby("month"):
            if len(g) < 50:
                continue
            X = sm.add_constant(g[xs].astype(float), has_constant="add")
            coefs.append(sm.OLS(g.ret.values, X).fit().params.rename(mo))
        c = pd.DataFrame(coefs)
        b, t, se = nw_mean(c.log_rt)
        res[f"FM{spec}"] = (b, t)
        out(f"  Fama-MacBeth {spec}: log_rt coef = {b * 100:+.3f}%/mo per unit ln rt  NW t = {t:+.2f}  "
            f"MDE = {2.8 * se * 100:.3f}  months = {len(c)}")
    return res


def binned_plot(s: pd.DataFrame, ys: list[tuple[str, str]], fname: str, title: str) -> None:
    s = s.copy()
    s["bin"] = pd.qcut(s.log_rt, 20, labels=False)
    b = s.groupby("bin").agg(x=("rt", "median"), **{y: (y, "mean") for y, _ in ys})
    fig, axes = plt.subplots(1, len(ys), figsize=(4.2 * len(ys), 3.6))
    for ax, (y, lab) in zip(np.atleast_1d(axes), ys, strict=True):
        ax.plot(b.x * 100, b[y] * 100, "o-", ms=4)
        ax.set_xscale("log")
        ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:g}"))
        ax.xaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
        ax.set_xticks([0.05, 0.1, 0.2, 0.3, 0.5])
        ax.set_xlabel("relative tick (%, log scale)")
        ax.set_ylabel(lab)
        ax.grid(alpha=0.3)
    fig.suptitle(title)
    fig.tight_layout()
    fig.savefig(PLOTS / fname, dpi=130)
    plt.close(fig)


def main() -> None:
    OUTDIR.mkdir(parents=True, exist_ok=True)
    PLOTS.mkdir(parents=True, exist_ok=True)
    m = pd.read_pickle(DATA / "monthly.pkl")
    s = micro(m)
    iqr = s.log_rt.quantile(0.75) - s.log_rt.quantile(0.25)
    out(f"A sample: common stock-months with >=15 valid days: {len(s)}, stocks {s.symbol.nunique()}, "
        f"months {s.month.nunique()} ({s.month.min()}..{s.month.max()})")
    out("rt quantiles (%): " + ", ".join(f"p{int(q * 100)}={s.rt.quantile(q) * 100:.3f}"
                                         for q in [0.01, 0.25, 0.5, 0.75, 0.99]) + f"; IQR of ln rt = {iqr:.3f}")

    out("\n[quintiles of rt] time-series mean of monthly cross-sectional means (rates in %)")
    qt = quintile_table(s)
    out((qt * 100).round(3).to_string())

    out("\n[FE regressions] y ~ ln rt + ln mcap + mcap_missing + ln tv(m-1) + month FE + industry FE, SE clustered by stock")
    out(f"{'y':10s} {'mean':>8s} | {'(i) beta':>9s} {'t':>7s} {'IQR eff':>9s} {'N':>6s} | {'(ii)+ln p beta':>14s} {'t':>7s}")
    for y in OUTCOMES:
        b, t, n = fe_reg(s, y)
        b2, t2, _ = fe_reg(s, y, "+ log_p")
        out(f"{y:10s} {s[y].mean():8.4f} | {b:9.4f} {t:7.2f} {b * iqr:9.4f} {n:6d} | {b2:14.4f} {t2:7.2f}")

    out("\n[robustness, spec (i)] beta (t) by subsample")
    subs = {"P_pre (to 2022-12)": s[s.month < CHANGE], "P_post (2023-02..)": s[s.month > CHANGE],
            "post, pre-NXT": s[(s.month > CHANGE) & (s.month < NXT_START)], "post, NXT era": s[s.month >= NXT_START],
            "incl. preferred": sample(m, pref=True)[lambda x: x.n_valid >= 15]}
    out(f"{'y':10s} " + " ".join(f"{k:>22s}" for k in subs))
    for y in ["zero_ret", "move_pct", "cs", "ar"]:
        cells = []
        for d in subs.values():
            b, t, _ = fe_reg(d, y)
            cells.append(f"{b:9.4f} ({t:6.2f})")
        out(f"{y:10s} " + " ".join(f"{c:>22s}" for c in cells))

    r = h3(m, "full sample")
    h3(m[m.month < CHANGE], "P_pre")
    h3(m[m.month > CHANGE], "P_post")
    out("\n[H3 verdict inputs] EW Q5-Q1 t = %+.2f, FM(i) t = %+.2f" % (r["EW"][1], r["FM(i)"][1]))

    binned_plot(s, [("cs", "Corwin-Schultz spread (%)"), ("ar", "Abdi-Ranaldo spread (%)")],
                "a_rt_vs_spread.png", "Relative tick vs OHLC spread estimates (20 bins, KOSPI common 2020-01..2026-09)")
    binned_plot(s, [("zero_ret", "zero-return days (%)"), ("move_pct", "|move| on non-zero days (%)")],
                "a_rt_vs_change.png", "Relative tick vs price-change frequency and size (daily)")
    (OUTDIR / "a_cross.txt").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
