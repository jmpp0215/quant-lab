"""Run: pytest research/tick_size/test_ticks.py (outside the default testpaths)."""
import sys
from decimal import Decimal
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parents[2]))
from ticks import tick_size  # noqa: E402

from quant.market import kr_tick_size  # noqa: E402

PRE, POST = "2023-01-20", "2023-01-25"


class TestTickSize:
    def test_bounds_are_lower_inclusive(self):
        p = [999, 1_000, 1_999, 2_000, 4_995, 5_000, 19_990, 20_000, 49_950, 50_000,
             199_900, 200_000, 499_500, 500_000]
        post = [1, 1, 1, 5, 5, 10, 10, 50, 50, 100, 100, 500, 500, 1000]
        assert tick_size(p, [POST] * len(p)).tolist() == post

    def test_treated_bands_before_change(self):
        assert tick_size([1_500, 15_000, 150_000], [PRE] * 3).tolist() == [5, 50, 500]
        assert tick_size([1_500, 15_000, 150_000], [POST] * 3).tolist() == [1, 10, 100]

    def test_pre_table_other_steps(self):
        p = [999, 1_000, 9_990, 10_000, 99_900, 100_000, 499_500, 500_000]
        assert tick_size(p, [PRE] * len(p)).tolist() == [1, 5, 10, 50, 100, 500, 500, 1000]

    def test_post_table_matches_live_order_code(self):
        prices = np.arange(100, 900_000, 37)
        ours = tick_size(prices, [POST] * len(prices))
        live = [float(kr_tick_size(Decimal(int(x)))) for x in prices]
        assert ours.tolist() == live
