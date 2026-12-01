"""SQLite persistence for signal history.

One row per trading date: reruns on the same date overwrite, since the
strategy only acts on completed daily candles and intraday recalculation
is noise for a monthly rebalance.
"""

import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from quant import transfers

DB_PATH = Path(__file__).parent.parent / "data" / "quant.db"

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AccountSnapshot:
    """One broker account's end-of-day state, in the shape save_portfolio wants.
    
    Note: `currency` applies to `total` and `cash`. For overseas accounts, 
    individual items in `positions` may have their `price` in a different 
    currency (e.g. USD) depending on the broker's API behavior.
    """
    account: str
    currency: str
    total: Decimal
    cash: Decimal
    positions: list[dict]   # [{"symbol", "name", "qty", "price"}, ...]
    # Problems found while taking the snapshot that didn't stop it (daily.py
    # reports them with the account's health-check problems). Not stored.
    warnings: tuple[str, ...] = ()

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    trade_date  TEXT PRIMARY KEY,
    updated_at  TEXT NOT NULL,
    session     TEXT,
    ok          INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS scores (
    trade_date  TEXT NOT NULL REFERENCES runs(trade_date) ON DELETE CASCADE,
    symbol      TEXT NOT NULL,
    rank        INTEGER,
    momentum    TEXT,
    selected    INTEGER NOT NULL DEFAULT 0,
    weight      TEXT,
    PRIMARY KEY (trade_date, symbol)
);

CREATE TABLE IF NOT EXISTS indicators (
    trade_date  TEXT NOT NULL REFERENCES runs(trade_date) ON DELETE CASCADE,
    symbol      TEXT NOT NULL,
    name        TEXT NOT NULL,
    value       TEXT,
    PRIMARY KEY (trade_date, symbol, name)
);

CREATE TABLE IF NOT EXISTS portfolio (
    trade_date  TEXT NOT NULL,
    account     TEXT NOT NULL,
    currency    TEXT NOT NULL,
    total       TEXT NOT NULL,
    cash        TEXT NOT NULL,
    positions   TEXT NOT NULL,
    PRIMARY KEY (trade_date, account, currency)
);

CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY,
    trade_date      TEXT NOT NULL,
    placed_at       TEXT NOT NULL,
    account         TEXT NOT NULL,
    tranche         INTEGER,
    symbol          TEXT NOT NULL,
    side            TEXT NOT NULL,
    quantity        INTEGER NOT NULL,
    limit_price     TEXT NOT NULL,
    order_id        TEXT,
    filled          INTEGER NOT NULL DEFAULT 0,
    filled_qty      INTEGER,
    avg_fill_price  TEXT,
    commission      TEXT,
    tax             TEXT,
    executed_date   TEXT
);

CREATE TABLE IF NOT EXISTS variants (
    trade_date  TEXT NOT NULL REFERENCES runs(trade_date) ON DELETE CASCADE,
    variant     TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    weight      TEXT NOT NULL,
    PRIMARY KEY (trade_date, variant, symbol)
);

CREATE TABLE IF NOT EXISTS cashflows (
    id          INTEGER PRIMARY KEY,
    trade_date  TEXT NOT NULL,
    account     TEXT NOT NULL,
    amount      TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'deposit',
    note        TEXT
);
CREATE TABLE IF NOT EXISTS tranche_holdings (
    tranche     INTEGER NOT NULL,
    account     TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    quantity    INTEGER NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (tranche, account, symbol)
);
-- A live tranche run that needed no orders (book already at target).
-- Counts as that month's rebalance alongside orders rows - see
-- tranches_done_this_month.
CREATE TABLE IF NOT EXISTS tranche_noop_runs (
    account       TEXT NOT NULL,
    tranche       INTEGER NOT NULL,
    executed_date TEXT NOT NULL,
    PRIMARY KEY (account, tranche, executed_date)
);

CREATE TABLE IF NOT EXISTS dividend_events (
    symbol       TEXT NOT NULL,
    record_date  TEXT NOT NULL,
    amount       TEXT NOT NULL,
    fetched_at   TEXT NOT NULL,
    PRIMARY KEY (symbol, record_date)
);
CREATE TABLE IF NOT EXISTS dividend_fetch_state (
    symbol      TEXT PRIMARY KEY,
    fetched_to  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- What the tracker shows as coming up (quant/schedule.py), rewritten
-- whole by every daily.py close run. Display only - nothing trades off it.
CREATE TABLE IF NOT EXISTS upcoming (
    kind        TEXT NOT NULL,      -- tranche / pbr / dividend
    date        TEXT NOT NULL,
    account     TEXT NOT NULL,
    label       TEXT NOT NULL,
    amount      TEXT,               -- dividend: expected KRW before tax
    computed_at TEXT NOT NULL
);

-- The next tranche's estimated orders (daily.tranche_preview), one row per
-- account, replaced every close run. Display only.
CREATE TABLE IF NOT EXISTS rebalance_preview (
    account     TEXT PRIMARY KEY,
    payload     TEXT NOT NULL,      -- JSON, Decimals as strings
    computed_at TEXT NOT NULL
);

-- Announced dividends on held symbols, with pay dates (kis_client.
-- dividend_schedule). Unlike dividend_events (payout history for the
-- signal's old yield term) this keeps unset amounts and pay dates: the
-- tracker lists upcoming ones and quant/transfers.py expects paid ones.
CREATE TABLE IF NOT EXISTS dividend_schedule (
    symbol      TEXT NOT NULL,
    record_date TEXT NOT NULL,
    amount      TEXT NOT NULL,      -- per share, "0" until announced
    pay_date    TEXT,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (symbol, record_date)
);

-- The user's answer to a suspected transfer (quant/transfers.py) that was
-- not a transfer, so the tracker stops asking. Recording one as a deposit
-- needs no row here: the cashflow itself explains the change away.
CREATE TABLE IF NOT EXISTS transfer_reviews (
    account     TEXT NOT NULL,
    date        TEXT NOT NULL,
    amount      TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    PRIMARY KEY (account, date)
);

-- Overseas sells with realized P&L (kis_client.overseas_realized), in
-- USD, replaced per year by daily.py. For the tracker's capital gains
-- tax estimate.
CREATE TABLE IF NOT EXISTS overseas_realized (
    date        TEXT NOT NULL,
    account     TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    name        TEXT,
    qty         INTEGER NOT NULL,
    cost        TEXT NOT NULL,
    proceeds    TEXT NOT NULL,
    fee         TEXT NOT NULL,
    pnl         TEXT NOT NULL,
    rate        TEXT NOT NULL      -- KRW/USD KIS converts both legs at
);

-- Values the user enters in the tracker (ISA details), key -> text.
CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cashflows_date ON cashflows(trade_date);

CREATE INDEX IF NOT EXISTS idx_scores_symbol ON scores(symbol, trade_date);
"""


@contextmanager
def connect(path: Path = DB_PATH):
    """Open a connection with foreign keys on, committing on clean exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init(path: Path = DB_PATH) -> None:
    with connect(path) as conn:
        conn.executescript(SCHEMA)
    log.info("schema ready at %s", path)


def save_run(conn: sqlite3.Connection, trade_date: str, updated_at: str,
             session: str | None, ok: bool = True) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO runs (trade_date, updated_at, session, ok) "
        "VALUES (?, ?, ?, ?)",
        (trade_date, updated_at, session, int(ok)),
    )


def save_scores(conn: sqlite3.Connection, trade_date: str,
                rows: list[dict]) -> None:
    """rows: {symbol, rank, momentum, selected, weight}.

    Decimals are stored as text - SQLite REAL is a float and would
    reintroduce the precision problems Decimal exists to avoid.
    """
    conn.execute("DELETE FROM scores WHERE trade_date = ?", (trade_date,))
    conn.executemany(
        "INSERT INTO scores (trade_date, symbol, rank, momentum, selected, weight) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                trade_date,
                r["symbol"],
                r.get("rank"),
                str(r["momentum"]) if r.get("momentum") is not None else None,
                int(r.get("selected", False)),
                str(r["weight"]) if r.get("weight") is not None else None,
            )
            for r in rows
        ],
    )


def save_indicators(conn: sqlite3.Connection, trade_date: str,
                    rows: list[tuple[str, str, Decimal | None]]) -> None:
    """rows: (symbol, name, value)."""
    conn.execute("DELETE FROM indicators WHERE trade_date = ?", (trade_date,))
    conn.executemany(
        "INSERT INTO indicators (trade_date, symbol, name, value) "
        "VALUES (?, ?, ?, ?)",
        [(trade_date, sym, name, str(val) if val is not None else None)
         for sym, name, val in rows],
    )

def save_portfolio(conn: sqlite3.Connection, trade_date: str, account: str,
                   currency: str, total: Decimal, cash: Decimal,
                   positions: list[dict]) -> None:
    """Store one account's end-of-day snapshot.

    Values stay in their native currency: converting to KRW here would
    freeze the snapshot at one day's FX rate and make later recalculation
    impossible.
    """
    conn.execute(
        "INSERT OR REPLACE INTO portfolio "
        "(trade_date, account, currency, total, cash, positions) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (trade_date, account, currency, str(total), str(cash),
         json.dumps(positions, ensure_ascii=False)),
    )

def save_order(conn: sqlite3.Connection, trade_date: str, placed_at: str,
               account: str, symbol: str, side: str, quantity: int,
               limit_price: Decimal, order_id: str | None,
               filled: bool, execution: dict | None = None,
               tranche: int | None = None,
               executed_date: str | None = None) -> None:
    """Record one order, including fill details when the broker has them."""
    ex = execution or {}
    conn.execute(
        "INSERT INTO orders (trade_date, placed_at, account, tranche, symbol, "
        "side, quantity, limit_price, order_id, filled, filled_qty, "
        "avg_fill_price, commission, tax, executed_date) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (trade_date, placed_at, account, tranche, symbol, side, quantity,
         str(limit_price), order_id, int(filled),
         int(ex["filledQuantity"]) if ex.get("filledQuantity") else None,
         ex.get("averageFilledPrice"),
         ex.get("commission"),
         ex.get("tax"),
         executed_date),
    )
def tranches_done_this_month(conn: sqlite3.Connection, account: str,
                             today: str) -> set[int]:
    """Tranches that have already rebalanced in the same calendar month.

    Filters on executed_date, not trade_date: the signal date and the
    actual execution date can fall in different months (e.g. an 8/31
    signal executed on 9/1), and it's the execution that counts as the
    month's rebalance. Filtering on trade_date would miss that order when
    checking September, so the tranche would wrongly show as due again.

    Drives the catch-up rule: a tranche that missed its scheduled day
    runs at the next opportunity instead of skipping the month.

    A run that needed no orders (tranche_noop_runs) counts too: otherwise
    a sleeve already at target stays "due" every day and the later sleeves
    never get their turn that month.
    """
    month = f"{today[:7]}%"
    rows = conn.execute(
        "SELECT tranche FROM orders "
        "WHERE account = ? AND executed_date LIKE ? AND tranche IS NOT NULL "
        "UNION "
        "SELECT tranche FROM tranche_noop_runs "
        "WHERE account = ? AND executed_date LIKE ?",
        (account, month, account, month),
    ).fetchall()
    return {r["tranche"] for r in rows}


def save_tranche_noop(conn: sqlite3.Connection, account: str, tranche: int,
                      executed_date: str) -> None:
    """Record a live tranche run that ended with nothing to trade."""
    conn.execute(
        "INSERT OR IGNORE INTO tranche_noop_runs "
        "(account, tranche, executed_date) VALUES (?, ?, ?)",
        (account, tranche, executed_date),
    )

def rebalanced_this_month(conn: sqlite3.Connection, trade_date: str) -> bool:
    """True if any order was already placed in the same calendar month.

    This is how "first trading day of the month" is decided: rather than
    computing the calendar date, we treat the month's first run as the
    rebalance. A missed day simply shifts the rebalance later instead of
    skipping it.
    """
    month = trade_date[:7]
    row = conn.execute(
        "SELECT 1 FROM orders WHERE trade_date LIKE ? LIMIT 1",
        (f"{month}%",),
    ).fetchone()
    return row is not None


def ordered_today(conn: sqlite3.Connection, trade_date: str) -> bool:
    """Guard against a second rebalance on the same day."""
    row = conn.execute(
        "SELECT 1 FROM orders WHERE trade_date = ? LIMIT 1",
        (trade_date,),
    ).fetchone()
    return row is not None

def save_variants(conn: sqlite3.Connection, trade_date: str,
                  rows: list[tuple[str, str, Decimal]]) -> None:
    """rows: (variant, symbol, weight)."""
    conn.execute("DELETE FROM variants WHERE trade_date = ?", (trade_date,))
    conn.executemany(
        "INSERT INTO variants (trade_date, variant, symbol, weight) "
        "VALUES (?, ?, ?, ?)",
        [(trade_date, v, s, str(w)) for v, s, w in rows],
    )

def save_cashflow(conn: sqlite3.Connection, trade_date: str, account: str,
                  amount: Decimal, note: str | None = None,
                  kind: str = "deposit") -> None:
    """Record an external transfer, or the balance a strategy started from.

    The two are different things: a deposit changes the cash balance on
    that date, while an opening balance is a reference point that no
    transfer accompanied. Netting the latter out of cash reconciliation
    would make every trading day look like money had moved.
    """
    conn.execute(
        "INSERT INTO cashflows (trade_date, account, amount, kind, note) "
        "VALUES (?, ?, ?, ?, ?)",
        (trade_date, account, str(amount), kind, note),
    )


def save_tranche_holdings(conn: sqlite3.Connection, tranche: int,
                          account: str, holdings: dict[str, int],
                          updated_at: str) -> None:
    """Replace one tranche's book. Symbols absent from `holdings` are
    dropped, so a tranche that exits a position leaves no stale row.
    """
    conn.execute(
        "DELETE FROM tranche_holdings WHERE tranche = ? AND account = ?",
        (tranche, account),
    )
    conn.executemany(
        "INSERT INTO tranche_holdings "
        "(tranche, account, symbol, quantity, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [(tranche, account, sym, qty, updated_at)
         for sym, qty in holdings.items() if qty > 0],
    )


def load_tranche_holdings(conn: sqlite3.Connection, tranche: int,
                          account: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT symbol, quantity FROM tranche_holdings "
        "WHERE tranche = ? AND account = ?",
        (tranche, account),
    ).fetchall()
    return {r["symbol"]: r["quantity"] for r in rows}


def load_all_tranche_holdings(conn: sqlite3.Connection,
                              account: str) -> dict[int, dict[str, int]]:
    rows = conn.execute(
        "SELECT tranche, symbol, quantity FROM tranche_holdings "
        "WHERE account = ?", (account,),
    ).fetchall()
    out: dict[int, dict[str, int]] = {}
    for r in rows:
        out.setdefault(r["tranche"], {})[r["symbol"]] = r["quantity"]
    return out

def unexplained_cash_change(conn: sqlite3.Connection, account: str,
                            trade_date: str) -> Decimal:
    """Cash movement that recorded trading does not account for.

    Cash moves for three reasons: fills, distributions, and external
    transfers. Netting out the fills leaves the other two, and a transfer
    is large enough to tell apart by size. Watching cash rather than total
    value avoids flagging every volatile session as a deposit.
    """
    rows = conn.execute(
        "SELECT trade_date, cash FROM portfolio WHERE account = ? "
        "AND trade_date <= ? ORDER BY trade_date DESC LIMIT 2",
        (account, trade_date),
    ).fetchall()
    if len(rows) < 2:
        return Decimal("0")

    today = Decimal(rows[0]["cash"])
    previous = Decimal(rows[1]["cash"])
    # Everything since the previous snapshot, not just trade_date's: a
    # snapshot can be missing (2026-10-02's daily.py died on a DNS error),
    # and fills/deposits on the missed day still moved the cash being diffed.
    since, until = rows[1]["trade_date"], rows[0]["trade_date"]

    # filled_qty > 0 rather than filled = 1: a partial fill (some quantity
    # got shares before MAX_ATTEMPTS ran out) still moved real cash and
    # must be netted out, even though executor.execute() marks it
    # filled = 0.
    fills = conn.execute(
        "SELECT side, filled_qty, avg_fill_price, commission, tax "
        "FROM orders WHERE account = ? AND executed_date > ? "
        "AND executed_date <= ? AND filled_qty > 0",
        (account, since, until),
    ).fetchall()

    traded = Decimal("0")
    for f in fills:
        if not f["filled_qty"] or not f["avg_fill_price"]:
            continue
        notional = Decimal(str(f["filled_qty"])) * Decimal(f["avg_fill_price"])
        traded += notional if f["side"] == "SELL" else -notional
        traded -= Decimal(f["commission"] or 0)
        traded -= Decimal(f["tax"] or 0)

    # Summed in Python, not SQL SUM(CAST(... AS REAL)): amount is stored as
    # text specifically so Decimal values never round-trip through a float.
    recorded_rows = conn.execute(
        "SELECT amount FROM cashflows WHERE account = ? AND trade_date > ? "
        "AND trade_date <= ? AND kind = 'deposit'",
        (account, since, until),
    ).fetchall()
    recorded = sum((Decimal(r["amount"]) for r in recorded_rows), Decimal("0"))

    return today - previous - traded - recorded


def save_dividend_events(conn: sqlite3.Connection, symbol: str,
                         events: list[dict], fetched_at: str) -> None:
    """events: [{"record_date": "YYYY-MM-DD", "amount": Decimal}, ...].

    INSERT OR REPLACE, not delete-then-insert: unlike scores/indicators/
    variants (one full snapshot per trade_date, wiped and rewritten every
    run), these accumulate across many overlapping fetch windows over time
    and must not be wiped by a later, narrower query.
    """
    conn.executemany(
        "INSERT OR REPLACE INTO dividend_events "
        "(symbol, record_date, amount, fetched_at) VALUES (?, ?, ?, ?)",
        [(symbol, e["record_date"], str(e["amount"]), fetched_at)
         for e in events],
    )


def load_dividend_events(conn: sqlite3.Connection, symbol: str) -> list[dict]:
    rows = conn.execute(
        "SELECT record_date, amount FROM dividend_events "
        "WHERE symbol = ? ORDER BY record_date",
        (symbol,),
    ).fetchall()
    return [{"record_date": r["record_date"], "amount": Decimal(r["amount"])}
            for r in rows]


def load_all_dividend_events(conn: sqlite3.Connection,
                             symbols: list[str]) -> dict[str, list[dict]]:
    return {sym: load_dividend_events(conn, sym) for sym in symbols}


def dividend_fetch_state(conn: sqlite3.Connection, symbol: str) -> str | None:
    row = conn.execute(
        "SELECT fetched_to FROM dividend_fetch_state WHERE symbol = ?",
        (symbol,),
    ).fetchone()
    return row["fetched_to"] if row else None


def save_dividend_fetch_state(conn: sqlite3.Connection, symbol: str,
                              fetched_to: str, updated_at: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO dividend_fetch_state "
        "(symbol, fetched_to, updated_at) VALUES (?, ?, ?)",
        (symbol, fetched_to, updated_at),
    )


def save_upcoming(conn: sqlite3.Connection, rows: list[dict],
                  computed_at: str) -> None:
    """rows: {"kind", "date", "account", "label", "amount" (Decimal or None)}.
    Replaces everything: the schedule is recomputed whole each run."""
    conn.execute("DELETE FROM upcoming")
    conn.executemany(
        "INSERT INTO upcoming (kind, date, account, label, amount, computed_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [(r["kind"], r["date"], r["account"], r["label"],
          None if r.get("amount") is None else str(r["amount"]), computed_at)
         for r in rows],
    )


def save_preview(conn: sqlite3.Connection, account: str, payload: dict | None,
                 computed_at: str) -> None:
    """Replace the account's tranche preview; None clears it (no tranche
    scheduled in the calendar window, or no signal this run)."""
    conn.execute("DELETE FROM rebalance_preview WHERE account = ?", (account,))
    if payload is not None:
        conn.execute(
            "INSERT INTO rebalance_preview (account, payload, computed_at) "
            "VALUES (?, ?, ?)",
            (account, json.dumps(payload, ensure_ascii=False), computed_at))


def transfer_suspects(conn: sqlite3.Connection, account: str) -> list[dict]:
    """quant/transfers.py's labels for one account's whole snapshot history,
    minus the ones the user already said weren't transfers.

    A foreign-cash account (positions priced in another currency, as
    kis-main-overseas is) is compared in that currency, so a rate move
    alone is not flagged.
    """
    snaps = [{"date": r["trade_date"], "cash": Decimal(r["cash"]),
              "total": Decimal(r["total"]), "positions": json.loads(r["positions"])}
             for r in conn.execute(
                 "SELECT trade_date, cash, total, positions FROM portfolio "
                 "WHERE account = ? ORDER BY trade_date", (account,))]
    if len(snaps) < 2:
        return []
    deposits = [(r["trade_date"], Decimal(r["amount"])) for r in conn.execute(
        "SELECT trade_date, amount FROM cashflows WHERE account = ? "
        "AND kind = 'deposit'", (account,))]
    foreign = any(p.get("currency", "KRW") != "KRW" for p in snaps[-1]["positions"])
    paid = transfers.expected_dividends(snaps, load_dividend_schedule(conn))
    reviewed = {r["date"] for r in conn.execute(
        "SELECT date FROM transfer_reviews WHERE account = ?", (account,))}
    return [dict(c, account=account)
            for c in transfers.classify(transfers.steps(snaps, deposits, paid, foreign))
            if c["date"] not in reviewed]


def save_transfer_review(conn: sqlite3.Connection, account: str, date: str,
                         amount: Decimal, reviewed_at: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO transfer_reviews (account, date, amount, reviewed_at) "
        "VALUES (?, ?, ?, ?)", (account, date, str(amount), reviewed_at))


def save_overseas_realized(conn: sqlite3.Connection, account: str, year: int,
                           rows: list[dict]) -> None:
    """Replace one account's realized sells for a calendar year."""
    conn.execute("DELETE FROM overseas_realized WHERE account = ? AND date LIKE ?",
                 (account, f"{year}-%"))
    conn.executemany(
        "INSERT INTO overseas_realized (date, account, symbol, name, qty, cost, "
        "proceeds, fee, pnl, rate) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(r["date"], account, r["symbol"], r.get("name"), r["qty"], str(r["cost"]),
          str(r["proceeds"]), str(r["fee"]), str(r["pnl"]), str(r["rate"]))
         for r in rows])


def load_settings(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}


def save_settings(conn: sqlite3.Connection, values: dict[str, str | None],
                  updated_at: str) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
        [(k, v, updated_at) for k, v in values.items()])


def save_dividend_schedule(conn: sqlite3.Connection, symbol: str,
                           events: list[dict], fetched_at: str) -> None:
    """events: [{"record_date", "amount" (Decimal), "pay_date"}]. Upserts:
    an amount or pay date announced later replaces the earlier row."""
    conn.executemany(
        "INSERT OR REPLACE INTO dividend_schedule "
        "(symbol, record_date, amount, pay_date, fetched_at) VALUES (?, ?, ?, ?, ?)",
        [(symbol, e["record_date"], str(e["amount"]), e.get("pay_date"), fetched_at)
         for e in events],
    )


def load_dividend_schedule(conn: sqlite3.Connection) -> list[dict]:
    return [{"symbol": r["symbol"], "record_date": r["record_date"],
             "amount": Decimal(r["amount"]), "pay_date": r["pay_date"]}
            for r in conn.execute("SELECT * FROM dividend_schedule")]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    init()