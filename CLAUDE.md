# Freqtrade Replay — CLAUDE.md

This file is the authoritative guide for working on this codebase. Read it before making any changes.

---

## What this project does

Freqtrade Replay runs the real `FreqtradeBot` against historical OHLCV data at maximum CPU speed by replacing three components at runtime:

- **Exchange** (`ReplayExchange`) — serves local feather files instead of hitting Binance
- **Clock** (`VirtualClock`) — freezes and advances simulated time via freezegun instead of sleeping
- **Worker sleep** — patched to advance virtual time instead of blocking

Everything else — dry-run order creation, fee calculation, DCA, stoploss logic, wallet tracking, pair locks, persistence — is the **real unmodified Freqtrade code**. This is the fundamental design constraint: we never mock what we don't have to.

The output is a standard SQLite database fully compatible with FreqUI and all Freqtrade analysis tools.

---

## Repository layout

```
freqtrade_replay/
├── cli.py           Entry point, argument parsing
├── runner.py        Core orchestration: patches, main loop, summary, in-process FreqUI
├── clock.py         VirtualClock — wraps freezegun
├── exchange.py      ReplayExchange — offline OHLCV/ticker/orderbook
├── data_store.py    ReplayDataStore — loads feather files, serves time-gated slices
├── data_fill.py     Finds gaps in the feather files, downloads and merges only those
├── parallel.py      ParallelAnalyzer — strategy analysis on a fork()ed worker pool
├── compare_replays.py  Diff the trades of two replay DBs (serial vs parallel check)
├── ui_patch.py      Serves a FreqUI copy whose browser-clock spots follow replay time
├── Dockerfile       FROM freqtradeorg/freqtrade:stable + freezegun + plotly + this code
└── README.md        User-facing setup and usage docs
```

The image copies the code to `/opt/freqtrade_replay/freqtrade_replay/` (outside
`user_data`, so the user_data volume mount never hides it), and its `ENTRYPOINT`
is that copy of `cli.py`. Users only mount `user_data`; no clone is needed.

For development, the repo is cloned at `./user_data/freqtrade_replay/` (mounted at
`/freqtrade/user_data/freqtrade_replay/`), and the compose `entrypoint` is
overridden to run that clone's `cli.py`. `cli.py` puts its own parent directory
on `sys.path`, so whichever `cli.py` is run is the code that runs. Don't use
`.resolve()` there, because the package dir may be a symlink.

---

## Docker setup

The `replay` service in `docker-compose.yml` (one level above `user_data/`):

### `replay` service
- Image: `ghcr.io/saamy4r/freqtrade-replay:latest` (built from `Dockerfile`)
- Profile: `replay`
- Entrypoint: the image's own `python /opt/freqtrade_replay/freqtrade_replay/cli.py`
  (dev setups override it with `/freqtrade/user_data/freqtrade_replay/cli.py`)
- Ports: `127.0.0.1:8082:8080` (FreqUI live view)
- Run with: `docker compose --profile replay run --rm --service-ports replay --strategy MyStrategy --timerange 20241101-20241115`

### FreqUI live view

FreqUI runs **inside the replay process** (in-process API server). Because it
shares the replay bot's DataProvider, DB session and frozen clock, charts end at
the current replay candle and open-trade P&L lines stop at replay time — FreqUI
draws an open trade's line up to `data_stop_ts` of `/pair_candles`, which is the
replay's last closed candle.

A *separate* viewer container was removed earlier because it ran at wall-clock
time: it polluted the replay DB with its own trades and its charts/P&L lines ran
to today's date. Do not reintroduce that design.

How the in-process UI works (`runner.py`, `_configure_ui` / `_preimport_api_server`):
- Enabled when `config.json` has `api_server` with username/password; `--no-ui`
  disables it. `listen_ip_address` is forced to `0.0.0.0` (container), host
  mapping `127.0.0.1:8082:8080` lives in docker-compose (`run` needs `--service-ports`).
- `freqtrade.rpc.api_server.*` is imported **before** `clock.start()`: modules
  imported under freezegun bind `FakeDatetime`, and pydantic cannot build
  response schemas for it (API server crashes on startup).
- `clock.start(real_time_modules=("jwt", "freqtrade.rpc.api_server.api_auth"))`
  keeps JWT issuing/validation on wall-clock time — a 15-minute token would
  otherwise expire within a second of replay time.
- `real_asyncio=True` is passed to freezegun when the UI is on: uvicorn runs on
  the stdlib asyncio loop here, and with a frozen loop clock every
  `asyncio.sleep()` hangs (shutdown never completes).
- After the replay finishes, FreqUI keeps serving until Ctrl+C
  (`--exit-when-done` skips this). `bot.rpc.cleanup()` in `finally` stops the
  non-daemon uvicorn thread — without it the process never exits.
- FreqUI actions (force-exit etc.) act on the replay bot and change results.
- Websocket: orjson only serializes exact `datetime`, not freezegun's
  `FakeDatetime` subclass, so every pushed trade event failed and dropped the
  connection (no live updates). `ui_patch._patch_ws_serializer` wraps
  `ws.serializer._json_default` to emit `isoformat()`, which is the same string
  orjson writes for a real datetime.
- `ParallelAnalyzer` forks its pool after the API server thread has started.
  Forked workers only copy the forking thread, so they never serve HTTP; they
  just inherit the (unused) listening socket. The pool is closed before the
  post-replay keep-alive wait.
- Browser-clock spots: a few FreqUI charts use the browser's `Date.now()`, which
  no server data can fix. Cumulative Profit appends its open-trade point at
  `Date.now() + 1 day`, so the line ran to today. `ui_patch.py` serves a patched
  copy of the installed FreqUI (temp dir): `Date.now()+864e5` becomes
  `(globalThis.__replayNow?.()??Date.now())+864e5`, and `index.html` loads
  `/replay_clock.js`, which polls `/replay_now` (virtual time, unauthenticated).
  Its catch-all route is inserted just before freqtrade's UI router. FastAPI
  0.14x keeps included routers as one `_IncludedRouter` entry (`original_router`),
  so don't rely on flattened routes. If a FreqUI upgrade changes the minified
  pattern, a warning is logged and that chart falls back to wall-clock time.

To browse an old replay DB without re-running, point a normal dry-run at it:

```
freqtrade trade --config user_data/config.json \
  --db-url sqlite:////freqtrade/user_data/tradesv3_replay.sqlite --dry-run
```

### `freqtrade` service (existing live bot, unrelated)
- Port: `127.0.0.1:8081:8080`
- Uses `tradesv3.sqlite` (completely separate from the replay)

### Database isolation
- **Replay** writes to `tradesv3_replay.sqlite`
- **Live bot** writes to `tradesv3.sqlite`
- These never share a database. This was a deliberate fix — sharing caused pair locks from the live strategy to bleed into the replay.

---

## Key files explained

### `clock.py` — VirtualClock

Wraps `freeze_time` from freezegun. `start(dt)` freezes all `datetime.now()`, `time.time()`, `time.sleep()` globally — including in third-party modules that do `from datetime import datetime`. `advance_to(dt)` moves the frozen time forward. `stop()` restores real time.

**Critical**: Save `time.monotonic` as `_wall_clock = time.monotonic` **before** calling `clock.start()`. After freezegun activates, `time.monotonic` returns simulated time, breaking all elapsed-time measurements. See `runner.py:338`.

### `data_store.py` — ReplayDataStore

Loads all timeframes (`1m`, `5m`, `15m`, `30m`, `1h`, `2h`, `4h`, `1d`) from feather files at startup. Serves time-gated slices via binary search (`searchsorted`), always excluding candles that have not yet **closed** (`open_time + tf_duration <= up_to`), which mirrors live bot behaviour (`drop_incomplete=True`) at every 1m sub-step. Gating on open time alone was a look-ahead bug: at any sub-step between candle boundaries it served the currently-forming candle with its final OHLC, letting the strategy see up to a full candle into the future (this single bug produced absurdly profitable replays).

- `get_candles()` — capped at 500 rows (matches live freqtrade download limit, avoids recomputing indicators over 14k+ rows)
- `get_funding_candles()` — funding-rate events published at or before `up_to`, in freqtrade's `funding_rate` candle layout (rate in `open`), so strategies can read funding via `dp.get_pair_dataframe(pair, tf, candle_type='funding_rate')`
- `get_last_price()` — finest resolution first (1m → 4h)
- `get_candle_ohlc()` — used by the exchange for intra-candle stop/limit fill detection
- `validate()` — checks warmup candles and replay range coverage before starting

### `exchange.py` — ReplayExchange

Subclasses `freqtrade.exchange.Exchange`. Overrides:

| Method | What it does |
|---|---|
| `_init_ccxt` | Returns `MagicMock` — no network connection ever attempted |
| `reload_markets` | No-op — called every `process()` loop |
| `refresh_latest_ohlcv` | Serves from `ReplayDataStore` gated by `VirtualClock`, window-sized like the live klines cache (499-row initial Binance fetch growing by 1/candle to 499 + `startup_candle_count`) — window length changes path-dependent indicator state (BOS/CHoCH), so it must match live |
| `klines` | Cache lookup with fallback to store (handles undeclared informative TFs); `funding_rate` candle type is served from the funding data, not OHLCV |
| `fetch_ticker` | Synthesises bid/ask from last close ± `slippage_pct / 2`, tick-aligned (bid down, ask up) |
| `fetch_l2_order_book` | Synthetic order book for `_dry_is_price_crossed()`, tick-aligned |
| `check_dry_limit_order_filled` | Uses candle high/low for deferred orders (stop accuracy), exact-touch tick-aligned semantics |
| `get_fee` | Maker 0.02% / taker 0.05% (Binance USDT-M futures); freqtrade dry-run passes taker for market + immediately-crossed limit orders |
| `get_funding_fees` | Computed from local `funding_rate` + `mark` feather files |
| `load_leverage_tiers`, `dry_run_liquidation_price` | Delegate to freqtrade's `Binance` class (we subclass the generic `Exchange`, which has neither the bundled tier file nor Binance's formula) |
| `fetch_funding_rates` | Last replay price as `markPrice`; cross-margin liquidation reads it for the other open positions |
| `get_max_leverage` | The pair's real maximum from the tiers; 125 when the pair has no tiers |
| `set_leverage`, `set_margin_mode` | No-ops |

**Intra-candle fill logic**: For deferred orders (existing open orders being re-checked), the exchange uses the last completed candle's `high`/`low` to determine if a stoploss or limit order crossed, not the synthetic close±spread book. This matches live bot accuracy and is why `--sub-step 1m` gives the most accurate results.

**Liquidation**: `trade.liquidation_price` is set by freqtrade on every fill, and
`ft_stoploss_reached()` exits with `exit_reason` `liquidation`, as in a real dry-run
(including the default 5% `liquidation_buffer`). `fetchLeverageTiers` must stay in
`_SUPPORTED_CAPABILITIES`: without it `get_maintenance_ratio_and_amt()` raises, freqtrade
only logs "Unable to calculate liquidation price", and positions can lose more than their margin.

### `runner.py` — Core orchestration

`run_replay()` does, in order:

1. **`_drop_db()`** — deletes `tradesv3_replay.sqlite` (+ WAL files) when `fresh=True`
2. **Gap filling** (`data_fill.fill_gaps`) — downloads only the missing candles and merges them into the existing files
   - covers all standard timeframes, not just the strategy's (strategies may call `dp.get_pair_dataframe()` for any TF without declaring it in `informative_pairs()`)
3. **Data validation** — loads the files and checks warmup and range coverage of the strategy timeframe
4. **`VirtualClock.start()`** — freeze time at `data_start` (= `start_dt - startup_candle_count × tf_secs`)
5. **`ReplayExchange` construction**
6. **Patch `ExchangeResolver.load_exchange`** → returns our exchange
7. **Patch `Worker._sleep`** → advances virtual clock instead of blocking
8. **Patch `Wallets.record_wallet_state`** → upsert semantics (avoids UNIQUE constraint collision when multiple records share the same day-floor timestamp)
9. **`FreqtradeBot(config)`** initialisation (also starts the in-process FreqUI API server when enabled)
10. **`_load_informative_pairs()`** — detects and loads informative pairs declared by the strategy, via `gather_informative_pairs()` so both `informative_pairs()` and `@informative`-decorated pairs are registered as markets
11. **`ParallelAnalyzer`** (when `--workers > 1`) — forks the worker pool and replaces `strategy.analyze_pair` (see below)
12. **Main loop** — steps at `sub_step` seconds (default 60s = 1m), calls `bot.process()` at each step; idle stretches are skipped (see below)
13. **`_close_open_trades()`** — unless `--keep-open`: moves the clock to `end_dt` and force-exits all open trades through freqtrade's RPC force-exit with market orders (`exit_reason` `force_exit`, like backtesting's end-of-data close). `confirm_trade_exit` is bypassed for these exits, since freqtrade asks it even on force exits and a strategy could refuse
14. **Summary + HTML report** (optional)
15. **Restore all patches** (and shut down the pool) in `finally` block

### `parallel.py` — ParallelAnalyzer (multi-core)

Profiling showed ~95% of replay time is spent in the strategy's `populate_*`
methods. That work is a pure function of (pair, candle data, virtual time,
live-window size) and never depends on portfolio state, so it is the part that
runs in parallel. Everything that depends on shared state (capital,
`max_open_trades`, locks, orders, fills) stays in the single main-process
`FreqtradeBot`. **Never move trading logic into the workers.** Splitting by pair or
timerange would break exactly that shared state.

- The pool is created with the **fork** start method *after* the main bot,
  informative pairs and `_replay_first_refresh` are set up, and *before* the
  progress thread starts. Each worker inherits a full copy of the bot and the clock
  and works on its own copy. `_init_worker` discards the inherited SQLite
  connections (`dispose(close=False)`) and binds an in-memory DB.
- Tasks are `(pair, step_time)` for every step at which a new strategy candle
  first becomes visible (`analysis_step_times`), submitted in replay order with
  a bounded lookahead. A worker advances its clock to `step_time`, refreshes candles
  like the main loop, runs the original `analyze_pair` and returns the **full**
  analysed dataframe.
- In the main process `strategy.analyze_pair` is replaced. On a new candle it
  installs the worker's dataframe via `dp._set_cached_df`. If there is no result or the
  latest candle doesn't match, it falls back to the original `analyze_pair`.
- `exchange._replay_first_refresh` is pinned to `start_dt` before the fork so
  workers emulate the same live klines window as the main bot.
- Assumption: `populate_*` doesn't depend on open trades, wallets or mutable
  strategy instance state. Strategies that do need `--workers 1`.

### Idle skipping (`runner._is_idle` / `_next_wakeup`)

With no open trades and no entry signal on any pair's latest candle, nothing
can trade until the next strategy candle closes. The loop then jumps to the first
sub-step at or after that close, or to the scheduler's next job (the 00:07
wallet snapshot) if that is earlier. While trades are open or a signal is pending,
every sub-step still runs. `--no-skip-idle` disables this; it only changes how
often `bot_loop_start` is called.

Verify serial/parallel equivalence with `compare_replays.py` (run one replay
with `--workers 1 --no-skip-idle`, one with defaults).

---

## Patches and their rationale

| Patch | Location | Why |
|---|---|---|
| `ExchangeResolver.load_exchange` | `runner.py` | Force `FreqtradeBot` to use `ReplayExchange` instead of connecting to Binance |
| `Worker._sleep` | `runner.py` | Advance virtual clock instead of sleeping; without this the loop runs at real-time speed |
| `Wallets.record_wallet_state` | `runner.py` | Avoid SQLite UNIQUE constraint on `(timestamp, currency)` when the day-floor timestamp repeats across candles |
| `VirtualClock` (freezegun) | `clock.py` | Freeze all time sources globally so `datetime.now()`, `time.time()`, etc. return simulation time |

All patches are restored in a `try/finally` block in `run_replay()`.

---

## Known divergences from live trading

1. **Slippage model** — simplified half-spread applied uniformly. Real slippage is order-size dependent and varies by liquidity.
2. **Order book depth** — synthetic; always has infinite liquidity at bid/ask. Market impact is not modelled.
3. **Intra-candle price path** — only high/low bounds are known; the actual price path within a candle is not simulated (a wick could touch the stoploss and recover, and the exact fill timing within the candle is unknown).
4. **Decision granularity** — the live bot re-evaluates stops/exits every `process_throttle_secs` (~5–10 s) at real-time prices; the replay decides once per sub-step (60 s at `--sub-step 1m`) at 1m-candle prices, so stop/target exits can fire up to a minute later than live.
5. **Entry limit fills** — the replay fills a limit placed at the synthetic ask immediately (taker fee); a real dry-run usually rests a few seconds and fills as maker (0.02% vs 0.05% — replay is slightly pessimistic on entry fees).
6. **Amount precision** — real Binance amount steps (e.g. whole contracts for BEAT, 0.01 for BNB) are not modelled; the replay uses 1e-8, so position amounts/stakes can differ from live by up to one amount-step (<1%).
7. **Liquidation** — checked once per sub-step against the last 1m close, like stops: a wick that recovers within the minute doesn't liquidate, and the exit fills at that close, not at the liquidation price. Binance uses the mark price. The tiers are the current ones bundled with freqtrade, not those of the replayed date. Pairs without tiers (warned at startup) are never liquidated.

Funding fees were previously a known divergence but are now fully implemented using the local `funding_rate` and `mark` feather files downloaded alongside OHLCV data.

---

## Data requirements

- Feather files at `user_data/data/binance/futures/` named `{PAIR}-{TF}-futures.feather`
- All timeframes in `data_store.TIMEFRAMES` are required (`1m` … `4h` and `1d`); missing files are auto-downloaded
- Data must cover `startup_candle_count` candles before `start_dt` (default 50 × tf_secs worth of warmup)
- Existing candles are never deleted. `data_fill.py` looks for missing stretches before, after and inside each file, downloads them into a temp dir, merges, and replaces the file atomically. A failed download leaves the file as it was
- Edge gaps always reach up to the existing data, even when the replay range is far away from it, so a download never creates a hole inside a file
- When earlier candles are missing, 90 days before `start_dt` are fetched for warmup coverage
- An unreadable file is renamed to `*.feather.unreadable` once its replacement has been downloaded
- Gaps that cannot be filled (pair not listed yet, delisted) are logged as warnings and tried again on the next run

---

## CLI flags

| Flag | Default | Description |
|---|---|---|
| `--timerange` | required | `YYYYMMDD-YYYYMMDD` or `YYYYMMDDHHMM-YYYYMMDDHHMM` |
| `--strategy` | `MyStrategy` | Strategy class name |
| `--pairs` | config whitelist | Override trading pairs (replaces `exchange.pair_whitelist`, so the pairlist trades exactly these) |
| `--config` | `user_data/config.json` | Path to freqtrade config |
| `--sub-step` | `1m` | Intra-candle resolution: `1m`, `5m`, `15m` |
| `--slippage` | `0.0005` | Half-spread fraction for bid/ask and order fills |
| `--db` | `tradesv3_replay.sqlite` | Output SQLite DB (do not point at the live bot's DB) |
| `--datadir` | `user_data/data/binance/futures` | Feather file directory |
| `--no-fresh` | off | Keep existing DB instead of wiping |
| `--report` | off | Write standalone HTML report (plotly equity curve + per-pair P&L) |
| `--workers` | `os.cpu_count()` | Analysis processes; `1` = fully serial (no pool) |
| `--no-skip-idle` | off | Run every sub-step even when idle |
| `--no-ui` | off | Don't start the in-process FreqUI |
| `--ui-port` | `api_server.listen_port` | Container port for FreqUI |
| `--exit-when-done` | off | Exit after the replay instead of keeping FreqUI up |
| `--keep-open` | off | Don't force-exit trades still open at the end |

---

## Viewing results in FreqUI

See "FreqUI live view" above: open http://127.0.0.1:8082 during or after a
replay (login from `api_server` in `config.json`).

---

## Common failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `Pair X unavailable after download` | Pair delisted or renamed | Remove from config whitelist |
| `need N warmup candles before ...` | The exchange has no earlier data (pair listed too recently) or the download failed | Check the download log above it; use a later start date |
| `database is locked` | Two processes writing same SQLite | Check db_url — replay and viewer/live bot must use different files |
| `funding fees will be 0.0 for this pair` warning | No `funding_rate`/`mark` feather data for the pair | Re-run `download-data --trading-mode futures` to fetch funding + mark candles |

---

## Development notes

- The replay image (`:latest` and `:<sha>`) is published to `ghcr.io/saamy4r/freqtrade-replay` via GitHub Actions on push to `main`, plus a weekly scheduled rebuild (and manual `workflow_dispatch`). Builds use `pull: true` + `no-cache: true`, so each image sits on the newest `freqtradeorg/freqtrade:stable`. Because the image contains the code, **every code change needs that rebuild to reach users**
- The Dockerfile copies `*.py` only. A new non-Python file the code needs must be added to the `COPY`
- `freezegun` and `plotly` are the only extra dependencies beyond the base freqtrade image
- `debug_validate.py` contains a `ReplayDebugStrategy` for validating harness behaviour
- `api_server` is kept in the config passed to `FreqtradeBot` only when the UI is enabled (see "FreqUI live view"); with `--no-ui` it is popped
- Do not add `telegram` to that config — it is popped so a replay never sends notifications
- The `Wallets.record_wallet_state` patch uses SQLite `INSERT OR REPLACE` (upsert) semantics because freqtrade floors wallet timestamps to the day, causing UNIQUE collisions when the replay processes multiple candles in the same calendar day
