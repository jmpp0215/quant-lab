"""§82 D: the 2023-01-25 KRX tick change as a natural experiment (difference-in-differences).

Treated bands had their tick cut to 1/5; each is paired with the unchanged band just above it. Stocks are
fixed to the band that held all their closes 2022-12-01..2023-01-20 (ITT). y_it = a_i + l_{pair,t} + b D_i Post_t,
SE clustered by stock. Writes scratch/tick_size/out/d_did.txt and research/tick_size/plots/d_*.png.
Run: .venv/bin/python research/tick_size/d_did.py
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
from ticks import CHANGE_DATE, CONTROL_BANDS, TREATED_BANDS  # noqa: E402

DATA = HERE.parents[1] / "scratch" / "tick_size"
OUTDIR, PLOTS = DATA / "out", HERE / "plots"
ASSIGN = (pd.Timestamp("2022-12-01"), pd.Timestamp("2023-01-20"))
ANNOUNCE = pd.Timestamp("2022-11-01")
N_DAYS, WEEKS = 60, 12
OUTCOMES = {"zero_ret": -1, "flat_day": -1, "move_pct": -1, "cs": -1, "park": 0, "ltv": 0, "absr": 0}
lines: list[str] = []


def out(s: str = "") -> None:
    print(s)
    lines.append(s)


def assign(d: pd.DataFrame) -> pd.DataFrame:
    w = d[(d.date >= ASSIGN[0]) & (d.date <= ASSIGN[1]) & (d.volume > 0)]
    rng = w.groupby("symbol").close.agg(["min", "max"])
    rows = []
    for pair, (t, c) in enumerate(zip(TREATED_BANDS, CONTROL_BANDS, strict=True), 1):
        for band, treated in [(t, 1), (c, 0)]:
            lo, hi = band[0], band[1]
            sy = rng[(rng["min"] >= lo) & (rng["max"] < hi)].index
            rows.append(pd.DataFrame({"symbol": sy, "pair": pair, "treated": treated, "band": f"{lo:,}-{hi:,}"}))
    return pd.concat(rows, ignore_index=True)


def design(df: pd.DataFrame, terms: list[str], stock_fe: bool = True) -> tuple[np.ndarray, list[str]]:
    # Full rank: stock dummies (or a constant) carry the levels, so drop each pair's first date dummy.
    pd_ = pd.get_dummies(df.pair.astype(str) + "_" + df.date.dt.strftime("%Y%m%d")).astype(float)
    first = df.groupby("pair").date.transform("min")
    base = set(df.pair.astype(str)[df.date == first] + "_" + first[df.date == first].dt.strftime("%Y%m%d"))
    pd_ = pd_.drop(columns=sorted(base))
    if stock_fe:
        lv = pd.get_dummies(df.symbol).astype(float)
    else:
        lv = pd.get_dummies(df.pair.astype(str), prefix="pair").astype(float)
    X = pd.concat([df[terms].astype(float), pd_, lv], axis=1)
    return X.values, list(X.columns)


def fit(df: pd.DataFrame, y: str, terms: list[str], stock_fe: bool = True):
    df = df.dropna(subset=[y])
    X, cols = design(df, terms, stock_fe)
    f = sm.OLS(df[y].values, X).fit(cov_type="cluster", cov_kwds={"groups": pd.factorize(df.symbol)[0]})
    return f, cols, df


def main() -> None:
    OUTDIR.mkdir(parents=True, exist_ok=True)
    d = pd.read_pickle(DATA / "daily.pkl")
    d = d[~d.is_pref]
    a = assign(d)
    out("Assigned stocks (all closes 2022-12-01..2023-01-20 inside the band):")
    out(a.groupby(["pair", "band", "treated"]).size().to_string())

    days = np.sort(d.date.unique())
    change = np.datetime64(CHANGE_DATE)
    first_post = np.searchsorted(days, change)
    window = days[first_post - N_DAYS: first_post + N_DAYS]
    out(f"Window: {pd.Timestamp(window[0]).date()}..{pd.Timestamp(window[-1]).date()} "
        f"({N_DAYS} pre / {N_DAYS} post trading days)")
    p = d[d.valid & d.date.isin(window)].merge(a, on="symbol")
    p["post"] = (p.date >= change).astype(float)
    p["DxPost"] = p.treated * p.post
    p["absr"] = p.ret.abs()
    p["k"] = (np.searchsorted(days, p.date.values) - first_post) // 5  # week relative to change, 0 = first post

    out("\n[DiD] b on treated x post (pair x date FE, stock FE, SE clustered by stock). Expected sign: tick cut")
    out(f"{'y':9s} {'exp':>4s} {'pre mean T':>10s} | {'pooled b':>9s} {'t':>6s} | "
        + " | ".join(f"pair{k} b (t)" for k in (1, 2, 3)) + " | pre-trend Wald p")
    res = {}
    for y, sign in OUTCOMES.items():
        f, cols, used = fit(p, y, ["DxPost"])
        b, t = f.params[0], f.tvalues[0]
        per = []
        for k in (1, 2, 3):
            fk, _, _ = fit(p[p.pair == k], y, ["DxPost"])
            per.append((fk.params[0], fk.tvalues[0]))
        # weekly event study for the pre-trend check, base week -1
        ks = [k for k in range(-WEEKS, WEEKS) if k != -1]
        q = used.copy()
        for k in ks:
            q[f"w{k}"] = q.treated * (q.k == k)
        fe_, cols_e, _ = fit(q, y, [f"w{k}" for k in ks])
        pre_idx = [cols_e.index(f"w{k}") for k in ks if k < -1]
        R = np.zeros((len(pre_idx), len(cols_e)))
        R[np.arange(len(pre_idx)), pre_idx] = 1
        wald_p = float(fe_.wald_test(R, scalar=True).pvalue)
        res[y] = {"b": b, "t": t, "per": per, "wald": wald_p,
                  "path": [(k, fe_.params[cols_e.index(f"w{k}")], fe_.bse[cols_e.index(f"w{k}")]) for k in ks]}
        pre_mean = used[(used.treated == 1) & (used.post == 0)][y].mean()
        flag = "  <- parallel trend suspect" if wald_p < 0.05 else ""
        out(f"{y:9s} {'-' if sign < 0 else '2s':>4s} {pre_mean:10.4f} | {b:+9.5f} {t:+6.2f} | "
            + " | ".join(f"{bb:+.5f} ({tt:+.1f})" for bb, tt in per) + f" | {wald_p:.3f}{flag}")

    returns(d, a, days)
    plot_paths(res)
    (OUTDIR / "d_did.txt").write_text("\n".join(lines) + "\n")


def returns(d: pd.DataFrame, a: pd.DataFrame, days: np.ndarray) -> None:
    change = np.datetime64(CHANGE_DATE)
    first_post = np.searchsorted(days, change)
    end = days[first_post + N_DAYS - 1]
    r = d[d.valid & (d.date >= ANNOUNCE) & (d.date <= end)].merge(a, on="symbol")
    r["ann"] = ((r.date < change)).astype(float)
    r["DxAnn"] = r.treated * r.ann
    r["DxPost"] = r.treated * (1 - r.ann)
    f, cols, used = fit(r, "ret", ["DxAnn", "DxPost"], stock_fe=False)
    n_ann = int(((days >= np.datetime64(ANNOUNCE)) & (days < change)).sum())
    out("\n[H3 returns] daily return gap treated - control (pair x date FE, SE clustered by stock)")
    out("  NOTE: bands are assigned on 2022-12-01..2023-01-20 closes, inside the announcement window, so that "
        "window's gap is conditioned on staying in the band.")
    for term, n in [("DxAnn", n_ann), ("DxPost", N_DAYS)]:
        i = cols.index(term)
        out(f"  {term}: {f.params[i] * 100:+.4f}%/day (t {f.tvalues[i]:+.2f}); cumulative over {n} days "
            f"{f.params[i] * n * 100:+.2f}%")


def plot_paths(res: dict) -> None:
    fig, axes = plt.subplots(1, 3, figsize=(13, 3.6))
    for ax, (y, lab) in zip(axes, [("zero_ret", "zero-return days (%p)"), ("cs", "Corwin-Schultz spread (%p)"),
                                   ("move_pct", "|move| on non-zero days (%p)")], strict=True):
        path = res[y]["path"]
        ks = [k for k, _, _ in path] + [-1]
        b = np.array([v for _, v, _ in path] + [0.0]) * 100
        se = np.array([s for _, _, s in path] + [0.0]) * 100
        o = np.argsort(ks)
        ks, b, se = np.array(ks)[o], b[o], se[o]
        ax.errorbar(ks, b, yerr=1.96 * se, fmt="o", ms=3, capsize=2, color="#3b6ea5")
        ax.axvline(-0.5, color="#c0582b", ls="--", lw=1)
        ax.axhline(0, color="grey", lw=0.6)
        ax.set_title(f"{lab}\nDiD b = {res[y]['b'] * 100:+.3f} (t {res[y]['t']:+.1f}), pre-trend p = {res[y]['wald']:.2f}",
                     fontsize=9)
        ax.set_xlabel("weeks relative to 2023-01-25 (base = -1)")
        ax.grid(alpha=0.3)
    fig.suptitle("2023-01-25 tick cut: treated bands (1,000-2,000 / 10,000-20,000 / 100,000-200,000) "
                 "minus the unchanged band above", fontsize=10)
    fig.tight_layout()
    fig.savefig(PLOTS / "d_did_weekly.png", dpi=130)
    plt.close(fig)


if __name__ == "__main__":
    main()
