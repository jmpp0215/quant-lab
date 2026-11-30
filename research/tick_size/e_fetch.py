"""§82 E: fetch KIS minute bars (read-only) for the pre-registered intraday sample.

Sample: common stocks whose raw close on 2025-11-28 lies within ±10% of a boundary, up to 15 per side per
boundary (seed 82); 20 evenly spaced trading days 2025-12-01..2026-11-27. Resumable; rows go to
scratch/tick_size/minute/minute.db. Run: .venv/bin/python research/tick_size/e_fetch.py
"""
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
from dotenv import load_dotenv

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
from ticks import BOUNDARIES  # noqa: E402

from quant.kis_client import KisApiError, KisClient  # noqa: E402

OUT = ROOT / "scratch" / "tick_size" / "minute"
SELECT_DATE = pd.Timestamp("2025-11-28")
PER_SIDE, BAND, SEED, N_DAYS = 15, 0.10, 82, 20


def sample() -> tuple[pd.DataFrame, list[str]]:
    p = pd.read_pickle(ROOT / "scratch" / "tick_size" / "panel.pkl")
    p = p[(p.date == SELECT_DATE) & ~p.is_pref]
    rng = np.random.default_rng(SEED)
    picks = []
    for c in BOUNDARIES:
        x = np.log(p.close / c)
        for side, m in [("below", (x < 0) & (x >= np.log(1 - BAND))), ("above", (x >= 0) & (x < np.log(1 + BAND)))]:
            cand = p[m].sort_values("symbol")
            take = cand.iloc[rng.permutation(len(cand))[:PER_SIDE]]
            picks.append(take.assign(boundary=c, side=side)[["symbol", "boundary", "side", "close"]])
    s = pd.concat(picks, ignore_index=True)
    q = sqlite3.connect(f"file:{ROOT / 'data' / 'quant.db'}?mode=ro", uri=True)
    dates = [d for (d,) in q.execute("select distinct date from pead_price_raw where date between '20251201' "
                                     "and '20261127' order by date")]
    days = [dates[i] for i in np.linspace(0, len(dates) - 1, N_DAYS).round().astype(int)]
    return s, days


def fetch_day(c: KisClient, symbol: str, day: str) -> list[dict]:
    rows, hour = {}, "153000"
    while hour >= "090000":
        r = c.get("/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice", tr_id="FHKST03010230",
                  params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol, "FID_INPUT_HOUR_1": hour,
                          "FID_INPUT_DATE_1": day, "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""})
        page = [x for x in r.get("output2") or [] if x.get("stck_bsop_date") == day]
        time.sleep(0.06)
        if not page:
            break
        for x in page:
            rows[x["stck_cntg_hour"]] = x
        earliest = pd.Timestamp(f"{day} {min(x['stck_cntg_hour'] for x in page)}")
        hour = (earliest - pd.Timedelta(minutes=1)).strftime("%H%M%S")
    return list(rows.values())


def main() -> None:
    load_dotenv(ROOT / ".env")
    OUT.mkdir(parents=True, exist_ok=True)
    s, days = sample()
    s.to_csv(OUT / "sample.csv", index=False)
    pd.Series(days, name="date").to_csv(OUT / "days.csv", index=False)
    print(f"sample {len(s)} stocks, days {days[0]}..{days[-1]} ({len(days)})", flush=True)
    db = sqlite3.connect(OUT / "minute.db")
    db.execute("create table if not exists bar (symbol text, date text, hhmmss text, open real, high real, "
               "low real, close real, volume real, primary key (symbol, date, hhmmss))")
    db.execute("create table if not exists done (symbol text, date text, n integer, primary key (symbol, date))")
    done = set(db.execute("select symbol, date from done"))
    c = KisClient("main")
    todo = [(sym, d) for sym in s.symbol.unique() for d in days if (sym, d) not in done]
    for i, (sym, d) in enumerate(todo, 1):
        try:
            rows = fetch_day(c, sym, d)
        except KisApiError as e:
            print("ERROR", sym, d, e, flush=True)
            continue
        db.executemany("insert or replace into bar values (?,?,?,?,?,?,?,?)",
                       [(sym, d, x["stck_cntg_hour"], float(x["stck_oprc"]), float(x["stck_hgpr"]),
                         float(x["stck_lwpr"]), float(x["stck_prpr"]), float(x["cntg_vol"])) for x in rows])
        db.execute("insert or replace into done values (?,?,?)", (sym, d, len(rows)))
        db.commit()
        if i % 200 == 0:
            print(f"{i}/{len(todo)}", flush=True)
    print("finished", flush=True)


if __name__ == "__main__":
    main()
