# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A dual momentum trading system built on the Toss Securities and KIS (한국투자증권) Open
APIs. Ranks a universe of nine Korea-listed ETFs by risk-adjusted momentum and
rebalances a live brokerage account monthly, in staggered tranches. Personal research
project, not a library — there is no paper trading environment, so all safety comes from
code structure, not from a sandbox.

Trading is multi-account (`quant/accounts.py`): `kis-isa` (a KIS ISA account) is the
primary strategy account and the default for every script; `toss-bot` (Toss) is a
sandbox account for ad hoc execution-path trials, off the regular tranche schedule;
`kis-main`/`kis-main-overseas` are observed (snapshotted daily) but never traded by
this strategy; `hana` (하나증권, no usable API) is hand-entered in `data/manual_accounts.json` and
priced daily through KIS quotes (`quant/manual_account.py`). See `RUNBOOK.md` for the current live-trading status per account.

## Commands

```bash
source .venv/bin/activate    # Python 3.14, venv already present
pytest                       # run the full suite
pytest test_rebalance.py     # one file
pytest test_rebalance.py::TestOrdering::test_sells_before_buys   # one test
ruff check .                 # lint (F, E9, B, DTZ, I — see pyproject.toml)
ruff check . --fix

python check_setup.py        # read-only API connectivity check
python daily.py               # compute and record today's signal (no orders)
python check_due.py           # is a tranche scheduled today? desktop notification only
python rebalance_run.py       # interactive: place real orders for the tranche due today
python tranche_init.py        # one-time: assign existing holdings to tranches
python show.py                # inspect recorded history
python slippage.py            # analyze execution slippage vs limit price
```

Tests are plain `pytest` classes/functions per module (`TestXxx` grouping cases), no
custom fixtures beyond `test_executor.py`'s `FakeClient`. New arithmetic-heavy logic
(order sizing, weighting, tranche math) should get case-by-case tests the way
`test_rebalance.py` and `test_tranche.py` do — this code moves real money.

## Architecture

**Pure core, imperative shell.** `strategy.py` (`evaluate`) and `rebalance.py` (`plan`) are
pure functions: candles/positions/prices in, a `Signal`/list of `Order` out — no network,
clock, or filesystem. This is deliberate so the same code path drives both live trading and
backtesting. When changing signal or order logic, keep new dependencies (config, other pure
modules) — never `TossClient`, `datetime.now()`, or disk I/O — out of these two files.

**Everything tunable lives in `config.py`**: the universe, dividend yield estimates, spread
estimates, tax treatment, cash proxy symbol, `TOP_N`, lookback/skip months, tranche schedule.
Changing strategy behavior almost always means editing constants here, not logic elsewhere.

**Module responsibilities:**
| Module | Responsibility |
|---|---|
| `accounts.py` | Account registry (`toss-bot`, `kis-isa`, `kis-main`, `kis-main-overseas`, `hana`) — which client/broker/snapshot backs each, `--account` flag parsing, default account |
| `manual_account.py` | Snapshot of a hand-entered account (holdings/cash from `data/manual_accounts.json`, valued at KIS quotes) |
| `broker.py` | The execution interface every broker module (`toss_client`, `kis_client`) implements — dataclasses only, no logic |
| `toss_client.py` | REST client for Toss — token caching, 429 backoff, error envelope parsing |
| `kis_client.py` | REST client for KIS (한국투자증권) — backs `kis-isa`/`kis-main`; domestic + overseas endpoints, per-account credentials |
| `candles.py` | Daily candle fetching — KIS default, Toss optional via `source="toss"` (KIS rows normalised to Toss field names); per-source disk cache (`data/candles/kis`, `data/candles`), excludes in-progress candle |
| `dividends.py` | Distribution-event fetching from KIS + incremental SQLite cache (`dividend_events`/`dividend_fetch_state`) — kept synced for reporting; no longer feeds the signal |
| `momentum.py` | Date-anchored lookback returns on adjusted-price candles (pure). `trailing_yield()` still here for reporting but not used by the signal |
| `indicators.py` | Technical indicators (e.g. moving-average trend filter) used by strategy variants |
| `allocation.py` | Covariance/risk-parity/inverse-vol weighting math |
| `strategy.py` | Dual momentum signal generation (pure) + recorded-but-unused allocation variants |
| `rebalance.py` | Target weights → orders: share rounding, tick-size snapping, min order size |
| `tranche.py` | Splits capital into staggered sleeves; per-sleeve books, schedule, drift reconciliation |
| `returns.py` | Principal-based and time-weighted account returns from snapshots + cashflows (pure; `show.py returns`) |
| `executor.py` | Places limit orders at the touch, polls fills, retries remainder, enforces deviation/auction guards |
| `market.py` | Session detection (KIS 국내휴장일 `opnd_yn` + the KST clock — no Toss calendar), KRX tick sizes |
| `storage.py` | SQLite persistence (`data/quant.db`) — signals, orders, portfolio snapshots, tranche books, cashflows, all `account`-scoped except the shared signal tables |
| `config.py` | Universe and all strategy parameters |
| `daily.py` | Cron entry point: evaluate + record signal (once, for the strategy account), snapshot every account, never trades |
| `check_due.py` | Cron entry point: notify if a tranche is due for one account (`--account`, default `kis-isa`), place no orders |
| `rebalance_run.py` | Manual, interactive entry point; computes the plan for any account (`--account`) but only sends real orders for `toss-bot` today — see `RUNBOOK.md` |
| `tranche_init.py` | One-time: assign one account's existing holdings to tranches without trading |
| `backtest.py` | Historical simulation, including tranched/staggered-entry backtesting |
| `show.py` | Read-only views over recorded history |

**Tranching.** Capital is split into sleeves (`config.TRANCHES`, currently 3) that rebalance
on different trading days of the month, tracked in `tranche_holdings`. A sleeve missing its
scheduled day catches up at the next opportunity rather than skipping the month
(`tranche.due_today`) — except before `config.TRANCHE_START_MONTH`, when sleeves had no
schedule yet to miss. A rebalancing sleeve sizes to 1/N of the whole account (all sleeves' holdings + the
cash pool, which belongs to no sleeve — `tranche.sleeve_budget`, shared by
`rebalance_run.py` and `backtest.run_tranched`); if holdings + all cash can't reach it,
the run logs the deposit needed and buys what it can. `tranche.reconcile` compares the summed sleeve books against actual
account holdings before every trade; a non-empty drift means something moved outside the
strategy (manual trade, dividend paid in shares, unrecorded fill) and the run must stop
rather than trade through it.

**Design decisions worth knowing before changing related code:**
- `TOSS_DRY_RUN`/`KIS_DRY_RUN` default to `true`. Until explicitly set `false` in `.env`,
  `create_order` logs the request and returns without sending it — this is the primary
  safety mechanism since there is no paper trading environment.
- `rebalance_run.py` used to additionally refuse real orders for any account other than
  `toss-bot`, regardless of `KIS_DRY_RUN` — a second, deliberate gate on `kis-isa` pending a
  live verification of `executor.execute()`'s retry loop against KIS. That verification
  passed and the guard was removed 2026-08-31; both accounts place real orders now. See
  `RUNBOOK.md`'s ISA go-live checklist for the record.
- Momentum lookups resolve to the last trading day at or before a target date, never by
  candle index — symbols don't share one trading calendar, and index-based lookup once
  silently shifted an entire ranking when the cache added one candle.
- `config.CASH_FLOOR` (15% since 2026-11-22) is parked in the cash proxy on every signal: each pick
  gets `(1 - CASH_FLOOR) / TOP_N`. It is the user's risk budget, changed only by the RUNBOOK "Cash floor"
  procedure (range 10-20%, logged in `reviews/cash-floor-log.md`) — never tune it from a backtest. The
  backtest uses it too; research scripts reproducing earlier numbers pin it to 0.
- Absolute momentum compares against a cash-proxy ETF (`config.CASH_SYMBOL`), not against
  zero — a small positive return isn't worth holding if cash yields more. The proxy must be
  in `config.UNIVERSE` (evaluate only scores UNIVERSE; outside it the hurdle silently
  becomes 0%, which happened 2026-08-18 → 09-29). Slots nothing beats cash for are parked
  in the proxy itself (in `signal.weights`), not left as idle account cash; `variants()`
  strips it back out since it isn't a pick.
- **Toss/KIS candles are adjusted prices (수정주가); distributions are already in the
  price series, so the momentum signal adds no dividend term.** Verified live 2026-09-10:
  Toss `/api/v1/candles` returns adjusted prices by default (`adjusted=true`), matching KIS
  `inquire-daily-itemchartprice` with `FID_ORG_ADJ_PRC=0` to the won over 300 days; the
  money-market ETF 497880 shows zero ex-dividend drop across 15 distributions.
  `momentum.total_return()` used to add `trailing_yield()` on top of the price return — that
  double-counted the yield (inflated high-yield names like 484790/091170 by 3–5pp and
  flipped the top-3 on some days). Removed: `strategy.evaluate()` now ranks on
  `momentum.price_return()` alone, and `backtest.run_tranched()` no longer adds payout cash
  (`dividend_income()` deleted — the same double-count in the backtest's valuation).
- `dividend_events` (`quant/dividends.py`'s cache, fetched from KIS's 예탁원정보 배당일정
  endpoint) is **not on the signal path** anymore — still synced by `daily.py`, kept for
  reporting / ad hoc analysis (`momentum.trailing_yield()`, `update_dividend_yields.py`).
  `strategy.evaluate()`/`_rank_by()`/`variants()` and `backtest.run_tranched()` still accept
  a `dividend_events_by_symbol` argument but ignore it.
- Orders are limit orders priced a tick or two through the touch, never market orders —
  a market order has no price ceiling and can fill far from the last trade during a thin or
  closing-auction book. `executor.MAX_DEVIATION` (2%) refuses to trade if the touch has
  moved too far from the last price.
- `storage.py` stores all `Decimal` values as text, never SQLite `REAL` — floats would
  reintroduce the precision error `Decimal` exists to avoid.
- The universe (`config.UNIVERSE`) was chosen for low mutual correlation, not backtested
  performance; excluded correlated symbols stay in `config.WATCH_ONLY` so their candles keep
  accumulating for later audit, but they are never traded.
- `strategy.variants()` computes several alternative allocations (different lookbacks,
  blended rank, trend filter, risk-parity/inverse-vol/signal/rank weighting) every run and
  records them via `storage.save_variants`, but only the primary `strategy.evaluate` signal
  is ever traded. Don't wire a variant into execution without an explicit decision to do so.
- **KIS API Quirks:** 
  - Field names (e.g., `tot_evlu_pfls_amt`) can mean entirely different things (Total Evaluation vs Total Profit/Loss) depending on the endpoint. Never trust a field name without mathematically verifying it against raw response data.
  - US Stock Tick Size: Measured as `$0.01` (returned as `e_hogau: 0.0100` via `HHDFS76200200`).
  - US Stock Exchange Codes: KIS API uses `NAS` (e.g., in REST queries) and `NASD` (in other contexts/Toss) differently; be precise with exchange codes.
  - Undocumented Fields: The `ordy` field in price endpoints (e.g., `HHDFS00000300` returning '매도불가') lacks clear enum documentation.
  - Overseas Orderbook: The 10-level overseas orderbook is available via `HHDFS76200100` (`orderbook_overseas` in `kis_client.py`), unlike the details endpoint `HHDFS76200200`.

## Working in this repo

- **Read `HANDOFF.md` first** — current state, open threads and pitfalls, shared between the user
  and Claude. Append a dated entry to its work log at the end of any session that changed code,
  traded, or left something open.
- Live trading has no paper environment — treat any change to `executor.py`, `rebalance.py`,
  `rebalance_run.py`, or `tranche.py` as touching real money. Prefer adding tests over manual
  verification, and don't change order-sizing or price logic without matching test coverage.
- `RUNBOOK.md` documents the actual manual rebalance procedure (timing windows, dry-run
  unlock/lock sequence, reconciliation checklist) — read it before changing anything in that
  workflow's code path.
- The universe changed at the 2026-11 review (371160 out to `WATCH_ONLY`; 132030 gold and 241180 Japan in,
  `research/momentum_etf.md` §73-§74, `reviews/2026-11-review.md`). It changes only at a review, with a pre-registered study
  behind the change; don't suggest adding or removing symbols from `config.UNIVERSE` casually.

## Asset tracker and research side jobs

A personal asset tracker runs beside the trading code. It is read-only toward the brokers and never
places orders.

- `tracker_server.py` + `tracker_web/` (PWA): a stdlib HTTP server bound to localhost
  (launchd `com.jongminpark.quantlab.tracker`, phone access via Tailscale serve) serving
  `/data.json` from a read-only DB connection. It imports no broker client. API work happens in
  `daily.py` after the close. Bump `CACHE` in `tracker_web/sw.js` on every UI change.
- Pure logic lives in `quant/tracker.py` (returns, FX split, exposure, account risk, 4.3-scale
  `risk_grade`), `quant/stress.py` (crisis replay on current holdings, holdings-based return range),
  `quant/sentiment.py` (US fear & greed approximation and our own Korean index), and
  `quant/regime.py` (`research/market_regime.md` §47 narrow-market warning).
- Side jobs `daily.py` runs after the close, each display-only and failure-isolated (a failure is
  reported as a short Korean phone line through `quant/notify.py`, never fails the trading part):
  - `price_history.py`: Yahoo history for current holdings and proxies (`data/price_history/`).
  - `news_risk.py`: riskiest recent news, `claude -p` with Sonnet.
  - `regime_check.py`: KOSPI PBR from KRX, breadth, and a weekly `claude -p` read logged to
    `data/regime/log/` for later scoring.
  - `fear_losers_log.py`: `research/fear_losers.md` §50 forward record of fear-time losers (`quant/fear_losers.py`),
    logged to `data/fear_losers/log/`; `report` hides results until the pre-registered sample is reached.
  - `value_spread_log.py`: `research/value_spread.md` §57-F forward record of the value spread (`quant/value_spread.py`),
    every 10th KOSPI trading day from 2026-11-18, logged to `data/value_spread/`; `report` hides results until
    3 non-overlapping 12-month results exist (about 2029-11), with no early-look option.
  - `pbr_tilt_log.py`: `research/pbr.md` §80 forward record of the §79 T1 tilt (carbon's frozen competition score,
    `quant/pbr_tilt/`) beside each live PBR rebalance from 2026-12-18, logged to `data/pbr_tilt/`; reads `pbr_live.db`
    read-only, never trades. `report` shows stage 1 (6 rebalances) and stage 2 (24) status at any time.
  - `backups.py`: daily database backups.
  - Earnings dates (`daily.upcoming_earnings`): `kis-main-overseas` holdings from Nasdaq's
    earnings-date page, cached in `data/earnings.json` since Nasdaq blanks a date around the
    report day. Index movers (Samsung, NVIDIA) are hand-maintained in
    `tracker_server.EARNINGS_EVENTS`, like `MACRO_EVENTS`.
- CNN's US fear & greed is recorded by hand in `data/fear_greed/cnn.csv` (CNN refuses automated
  requests; don't scrape it). The tracker shows it beside `quant/sentiment.py`'s approximation
  (`sentiment.cnn_compare`); `scratch/fear_greed/compare.py` compares them per day.
- LLM features run through the Claude Code CLI (`claude -p`, the user's subscription). There is no
  Anthropic API key. Follow `news_risk.py`: an empty temp dir, `--json-schema`, and
  `structured_output` in the reply. Send names and shares only, never amounts.
- Research history is `research/`, one file per track, indexed by `research/INDEX.md` (§ numbers are one
  sequence across files; §30–§48 are from 2026-10-23/24). Every test is pre-registered in the log and committed before it runs, and results are appended under the same
  section. Research never changes live trading on its own; the user decides.
- Research scripts live in `scratch/` (gitignored, local only), e.g. `scratch/market_map/`,
  `scratch/fear_reversal/`, `scratch/momproxy/`, `scratch/pbr_oos/`. Cached KRX snapshots sit next
  to them.
- KRX via pykrx needs the login in `.env` and prints the login id: swallow its output (see
  `regime_check.update_fund`) and throttle bulk fetches (3s pauses, resumable).
