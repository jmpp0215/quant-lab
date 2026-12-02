"""Accounts at brokers with no API this machine can use, entered by hand.

The user keeps holdings and cash in data/manual_accounts.json (gitignored,
like the rest of data/) and edits it only when they trade or move money:

    {"hana": {"cash": "208431",
              "positions": [{"symbol": "005930", "name": "삼성전자", "qty": 13}]}}

daily.py prices the positions at each close through KIS quotes, so the
account's value moves with the market like any other. Trades and transfers
are inferred the usual way (quant/transfers.py) from the change in
quantities and cash between snapshots. Domestic KRW listings only.
"""

import json
from decimal import Decimal
from pathlib import Path

from quant import kis_client, storage

PATH = storage.DB_PATH.parent / "manual_accounts.json"


def snapshot(account: str, client, path: Path = PATH) -> storage.AccountSnapshot:
    """The account's file entry, valued at KIS's current prices."""
    entry = json.loads(path.read_text())[account]
    held = [p for p in entry["positions"] if int(p["qty"]) > 0]
    prices = kis_client.batch_price(client, {p["symbol"] for p in held})
    positions = [{"symbol": p["symbol"], "name": p["name"], "qty": int(p["qty"]),
                  "price": str(prices[p["symbol"]])} for p in held]
    cash = Decimal(entry["cash"])
    total = cash + sum((prices[p["symbol"]] * p["qty"] for p in positions), Decimal("0"))
    return storage.AccountSnapshot(account=account, currency="KRW", total=total,
                                   cash=cash, positions=positions)
