"""Tests for hand-entered accounts (quant/manual_account.py)."""

import json
from decimal import Decimal

import pytest

from quant import manual_account


class StubPriceClient:
    def __init__(self, prices):
        self.prices = prices
        self.asked = []

    def price(self, symbol):
        self.asked.append(symbol)
        return {"output": {"stck_prpr": self.prices[symbol]}}


def write(tmp_path, data):
    path = tmp_path / "manual.json"
    path.write_text(json.dumps(data, ensure_ascii=False))
    return path


class TestSnapshot:
    def test_values_positions_at_quotes_plus_cash(self, tmp_path):
        path = write(tmp_path, {"hana": {"cash": "1000", "positions": [
            {"symbol": "A", "name": "에이", "qty": 2},
            {"symbol": "B", "name": "비", "qty": 3}]}})
        snap = manual_account.snapshot("hana", StubPriceClient({"A": "500", "B": "100"}), path)

        assert snap.account == "hana" and snap.currency == "KRW"
        assert snap.cash == Decimal("1000")
        assert snap.total == Decimal("1000") + 2 * 500 + 3 * 100
        assert snap.positions == [{"symbol": "A", "name": "에이", "qty": 2, "price": "500"},
                                  {"symbol": "B", "name": "비", "qty": 3, "price": "100"}]

    def test_zero_quantity_rows_are_dropped_and_not_quoted(self, tmp_path):
        path = write(tmp_path, {"hana": {"cash": "0", "positions": [
            {"symbol": "A", "name": "에이", "qty": 0}]}})
        client = StubPriceClient({})
        snap = manual_account.snapshot("hana", client, path)
        assert snap.positions == [] and snap.total == 0 and client.asked == []

    def test_unknown_account_fails_loudly(self, tmp_path):
        path = write(tmp_path, {"hana": {"cash": "0", "positions": []}})
        with pytest.raises(KeyError):
            manual_account.snapshot("other", StubPriceClient({}), path)
