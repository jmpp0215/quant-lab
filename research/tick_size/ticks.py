"""KRX stock tick-size (호가가격단위) tables and the date each one applied.

Sources:
- 2023-01-25 change (EXTURE 3.0, 유가증권시장·코스닥시장 업무규정 시행세칙 개정, notice 2022-11-01):
  1,000~2,000원 5→1, 10,000~20,000원 50→10, 100,000~200,000원 500→100; all other KOSPI bands unchanged;
  tick tables unified across KOSPI / KOSDAQ / KONEX.
  https://news.mtn.co.kr/news-detail/2022110114103274390
  https://etoday.co.kr/news/view/2214472
  https://v.daum.net/v/qGS7P0BEoG
- The post-2023 table matches quant/market.py KR_TICK_SIZES, which live orders have used since 2026-08.
- The pre-2023 KOSPI table is the post-2023 table with the three bands above reverted; it had been in force since
  2010-10, before this study's sample (2020-01 onward).
- The pre-2023 KOSDAQ table is deliberately left out: the panel is KOSPI-only, and the full table was not
  confirmed from a primary source (press reports only say high-priced KOSDAQ stocks differed).

Each table is (upper bound exclusive, tick); prices at or above the last bound take TOP_TICK.
ETFs/ETNs have their own ticks and are not in the panel.
"""
from datetime import date

import numpy as np

CHANGE_DATE = date(2023, 1, 25)  # first trading day under the unified table

KOSPI_PRE_2023 = [(1_000, 1), (5_000, 5), (10_000, 10), (50_000, 50), (100_000, 100), (500_000, 500)]
UNIFIED_2023 = [(2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50), (200_000, 100), (500_000, 500)]
TOP_TICK = 1_000

# Bands whose tick changed on CHANGE_DATE (KOSPI): (low, high, tick before, tick after)
TREATED_BANDS = [(1_000, 2_000, 5, 1), (10_000, 20_000, 50, 10), (100_000, 200_000, 500, 100)]
# Unchanged neighbouring bands used as DiD controls
CONTROL_BANDS = [(2_000, 5_000, 5, 5), (20_000, 50_000, 50, 50), (200_000, 500_000, 500, 500)]

# Boundaries of the current table the H4 RDD tests (tick steps up at each one)
BOUNDARIES = [2_000, 5_000, 20_000, 50_000, 200_000, 500_000]


def _lookup(prices: np.ndarray, table: list[tuple[int, int]]) -> np.ndarray:
    bounds = np.array([b for b, _ in table], dtype=float)
    ticks = np.array([t for _, t in table] + [TOP_TICK], dtype=float)
    return ticks[np.searchsorted(bounds, prices, side="right")]


def tick_size(prices, dates) -> np.ndarray:
    """Tick for each KOSPI price on its date. `dates` are datetime64-compatible."""
    prices = np.asarray(prices, dtype=float)
    after = np.asarray(dates, dtype="datetime64[D]") >= np.datetime64(CHANGE_DATE)
    return np.where(after, _lookup(prices, UNIFIED_2023), _lookup(prices, KOSPI_PRE_2023))
