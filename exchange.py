"""
ReplayExchange — thin Exchange subclass that replaces all live data I/O.

Patch surface (methods overridden here):
  _init_ccxt          → return MagicMock so no real exchange connects
  reload_markets      → no-op (called every process() loop)
  validate_config     → no-op (pairs/timeframes validated by data_store)
  exchange_has        → returns True only for capabilities we implement
  refresh_latest_ohlcv→ serve from ReplayDataStore gated by VirtualClock
  fetch_ticker        → synthesise from last known candle close ± spread
  fetch_l2_order_book → synthesise bid/ask used by _dry_is_price_crossed()
  get_funding_fees    → computed from local funding_rate + mark feather files
  set_leverage        → no-op
  set_margin_mode     → no-op
  get_positions       → {} (futures position fetching not needed in dry-run)
  load_leverage_tiers,
  dry_run_liquidation_price → freqtrade's own Binance implementation
  fetch_funding_rates → mark price from the replay data (cross-margin liquidation)

Everything else — dry_run order creation/filling, fee calculation, DCA,
virtual wallet — is inherited unchanged from Exchange.
"""

import logging
import math
from datetime import datetime
from unittest.mock import MagicMock

from freqtrade.exchange import Binance, Exchange

from .clock import VirtualClock
from .data_store import ReplayDataStore

logger = logging.getLogger(__name__)


def _infer_price_tick(store: ReplayDataStore, pair: str) -> float:
    """
    Derive a per-pair price tick size from the pair's actual price scale.

    _make_market() used to hardcode 2 decimal places for every pair. That's
    fine for a $1787 ETH but catastrophic for a $0.08 DOGE or $0.02
    AIGENSYN: rounding to 2 decimals collapses the entire price move (and
    any ATR-based stop distance, which is a few thousandths of a cent for
    these pairs) down to nothing, making the stop price identical to the
    entry price and triggering an instant, ~fee-sized "stop-loss" the
    moment the position opens.

    Using a tick size scaled to ~5 significant digits (TICK_SIZE precision
    mode) keeps resolution proportional to price, the same way real
    exchange tick sizes work, instead of a fixed decimal-place count.
    """
    price = None
    for tf in ("1h", "5m", "1m", "4h", "15m", "30m", "2h"):
        df = store._candles.get(pair, {}).get(tf)
        if df is not None and not df.empty:
            price = float(df["close"].iloc[-1])
            break

    if not price or price <= 0 or math.isnan(price):
        return 0.01  # fallback: old behaviour

    decimals = 5 - math.floor(math.log10(price))
    decimals = int(min(max(decimals, 0), 8))
    return 10 ** (-decimals)

_SUPPORTED_CAPABILITIES = {
    "fetchL2OrderBook",
    "fetchOHLCV",
    "fetchTicker",
    "createOrder",
    "cancelOrder",
    "fetchOrder",
    "fetchOrders",
    "fetchClosedOrders",
    "fetchBalance",
    "setLeverage",
    "setMarginMode",
    "fetchLeverageTiers",  # required by get_maintenance_ratio_and_amt()
}


class ReplayExchange(Exchange):

    def __init__(
        self,
        config: dict,
        store: ReplayDataStore,
        clock: VirtualClock,
        slippage_pct: float = 0.0005,
    ) -> None:
        # Store before super().__init__ because _init_ccxt is called from there
        self._replay_store = store
        self._replay_clock = clock
        self._slippage_pct = slippage_pct
        # Set on the first refresh_latest_ohlcv call — anchors live-cache
        # window-growth emulation (see _live_window_rows).
        self._replay_first_refresh = None
        super().__init__(config, validate=False)
        # Pre-populate markets so get_markets() / verify_whitelist() works
        self._markets = {pair: self._make_market(pair, store) for pair in store._pairs}
        if not self._is_spot():
            self.fill_leverage_tiers()
            missing = [pair for pair in store._pairs if pair not in self._leverage_tiers]
            if missing:
                logger.warning(
                    "No Binance leverage tiers for %s: these pairs will never be liquidated",
                    ", ".join(missing),
                )

    def _make_market(self, pair: str, store: ReplayDataStore) -> dict:
        """Minimal market dict satisfying Freqtrade's market structure.

        Price precision is expressed as a per-pair TICK_SIZE (see
        _infer_price_tick) rather than a fixed decimal-place count, so
        low-priced pairs (DOGE, AIGENSYN, ...) don't have their price
        resolution — and any ATR-based stop distance — rounded away.
        """
        base, quote = pair.split("/")[0], pair.split("/")[1].split(":")[0]
        spot = self._is_spot()
        return {
            "id": pair.replace("/", "").replace(":", ""),
            "symbol": pair,
            "base": base,
            "quote": quote,
            "active": True,
            "spot": spot,
            "swap": not spot,
            "future": not spot,
            "linear": None if spot else True,
            "type": "spot" if spot else "swap",
            "contract": not spot,
            "contractSize": None if spot else 1.0,
            "taker": 0.001 if spot else 0.0005,
            "maker": 0.001 if spot else 0.0002,
            "precision": {"amount": 1e-8, "price": _infer_price_tick(store, pair)},
            "limits": {
                "amount": {"min": 0.00001, "max": None},
                "cost": {"min": 1.0, "max": None},
                "price": {"min": None, "max": None},
                "market": {"min": 0, "max": None},
                "leverage": {"min": 1, "max": None},
            },
            "info": {},
        }

    # ------------------------------------------------------------------
    # Mock ccxt so no network connection is attempted
    # ------------------------------------------------------------------

    def _init_ccxt(self, exchange_conf, is_sync=True, ccxt_config=None):
        mock = MagicMock()
        mock.options = {}
        mock.markets = {}
        mock.name = exchange_conf.get("name", "binance")
        mock.id = exchange_conf.get("name", "binance").lower()
        mock.timeframes = {tf: tf for tf in ["1m", "5m", "15m", "1h", "4h"]}
        mock.precisionMode = 4  # TICK_SIZE — read directly by Exchange.__init__
        mock.describe.return_value = {
            "has": {cap: True for cap in _SUPPORTED_CAPABILITIES},
            "timeframes": mock.timeframes,
            "precisionMode": 4,
        }
        return mock

    # ------------------------------------------------------------------
    # No-ops that would otherwise hit the live exchange
    # ------------------------------------------------------------------

    def reload_markets(self, force: bool = False, **kwargs) -> None:
        pass

    def validate_config(self, config: dict) -> None:
        pass

    def exchange_has(self, endpoint: str) -> bool:
        return endpoint in _SUPPORTED_CAPABILITIES

    def get_markets(self, base_currencies=None, quote_currencies=None, tradable_only=True,
                    active_only=True, spot_only=False, margin_only=False, futures_only=False):
        return self._markets

    def get_positions(self, *args, **kwargs):
        return {}

    # ------------------------------------------------------------------
    # OHLCV data feed — replaces live ccxt fetch
    # ------------------------------------------------------------------

    def klines(self, pair_interval, copy: bool = True):
        """
        Returns klines from cache; falls back to the store on cache miss.

        The fallback handles strategies that call dp.get_pair_dataframe() for a
        timeframe they never declared in informative_pairs() — the manual-merge
        pattern used by e.g. ECRV2.  Without it, those calls return an empty
        DataFrame because the DataProvider never requested that TF via
        refresh_latest_ohlcv, so _klines never got populated for it.

        IMPORTANT: the fallback does NOT write to _klines.  Only
        refresh_latest_ohlcv() owns the cache.  Writing here would let ad-hoc
        DP lookups from leverage()/confirm_trade_entry() freeze a stale slice
        into the cache; the next 4-h candle boundary would then serve
        _compute_levels() with an entry from 4+ hours in the past, producing a
        ghost stoploss order at a price far from the actual compression zone.
        """
        if pair_interval in self._klines:
            df = self._klines[pair_interval]
            return df.copy() if copy else df
        pair, tf, c_type = pair_interval
        # Fresh fetch — not cached, so the main cache stays clean.
        if str(c_type) == "funding_rate":
            df = self._replay_store.get_funding_candles(pair, up_to=self._replay_clock.now())
            return df.copy() if copy else df
        df = self._replay_store.get_candles(
            pair, tf, up_to=self._replay_clock.now(), max_rows=self._live_window_rows(tf)
        )
        return df.copy() if copy else df

    def _live_window_rows(self, tf: str) -> int:
        """
        Row count a live bot's klines cache would hold right now.

        Live behaviour (Exchange._process_ohlcv_df): the first fetch returns
        ohlcv_candle_limit rows (499 on Binance), then the cache grows by one
        row per newly closed candle and is aged out at
        ohlcv_candle_limit + startup_candle_count.

        Serving a different window length than live is not cosmetic: swing/BOS
        state machines recompute from the first served row, so the window length
        changes indicator state at the latest candle and can flip marginal
        entry signals.
        """
        from freqtrade.exchange import timeframe_to_seconds

        limit = 499  # Binance ohlcv_candle_limit
        startup = int(self._config.get("startup_candle_count", 0) or 0)
        if self._replay_first_refresh is None:
            return limit
        elapsed = (self._replay_clock.now() - self._replay_first_refresh).total_seconds()
        grown = int(elapsed // timeframe_to_seconds(tf))
        return min(limit + grown, limit + startup)

    def refresh_latest_ohlcv(
        self,
        pair_list: list,
        *,
        since_ms: int | None = None,
        cache: bool = True,
        drop_incomplete: bool | None = None,
    ) -> dict:
        from freqtrade.enums import CandleType
        now = self._replay_clock.now()
        if self._replay_first_refresh is None:
            self._replay_first_refresh = now
        results: dict = {}
        for item in pair_list:
            pair, tf, c_type = item
            if str(c_type) == "funding_rate":
                # funding events (not OHLCV): served from the store's funding data
                df = self._replay_store.get_funding_candles(pair, up_to=now)
                if cache and not df.empty:
                    self._klines[(pair, tf, c_type)] = df
                results[(pair, tf, c_type)] = df
                continue
            df = self._replay_store.get_candles(
                pair, tf, up_to=now, max_rows=self._live_window_rows(tf)
            )
            if cache and not df.empty:
                self._klines[(pair, tf, c_type)] = df
                # Strategies calling get_pair_dataframe() without candle_type resolve
                # to CandleType.SPOT (empty string). Mirror data there so informative
                # pairs (e.g. BTC/USDT:USDT 15m) are found regardless of how the
                # strategy requests them.
                if c_type != CandleType.SPOT:
                    self._klines[(pair, tf, CandleType.SPOT)] = df
            results[(pair, tf, c_type)] = df
        return results

    # ------------------------------------------------------------------
    # Price feeds — drive entry/exit pricing and dry-run order fills
    # ------------------------------------------------------------------

    def _pair_tick(self, pair: str) -> float:
        market = self._markets.get(pair) or {}
        return market.get("precision", {}).get("price") or 0.01

    def _synthetic_bid_ask(self, pair: str, price: float) -> tuple[float, float]:
        """
        bid/ask = price ∓ half-spread, aligned to the pair's tick size
        (bid rounded down, ask rounded up — the way a real book quotes).

        Alignment matters for dry-run limit fills: freqtrade prices orders off
        this book and then rounds the order price to the tick.  With a raw
        (unaligned) ask, a buy limit placed "at the ask" rounds to a price a
        fraction of a tick below it and never crosses the very book it was
        quoted from — entries then hang unfilled until the price dips, which
        systematically misses or delays fills in fast markets (real dry-runs
        fill these within seconds).
        """
        half_spread = price * self._slippage_pct / 2
        tick = self._pair_tick(pair)
        decimals = max(0, int(round(-math.log10(tick))) + 1)
        ask = round(math.ceil((price + half_spread) / tick - 1e-9) * tick, decimals)
        bid = round(math.floor((price - half_spread) / tick + 1e-9) * tick, decimals)
        return bid, ask

    def fetch_ticker(self, pair: str) -> dict:
        price = self._replay_store.get_last_price(pair, self._replay_clock.now())
        bid, ask = self._synthetic_bid_ask(pair, price)
        ts = int(self._replay_clock.now().timestamp() * 1000)
        return {
            "symbol": pair,
            "last": price,
            "bid": bid,
            "ask": ask,
            "high": price,
            "low": price,
            "open": price,
            "close": price,
            "baseVolume": 0.0,
            "quoteVolume": 0.0,
            "timestamp": ts,
            "datetime": self._replay_clock.now().isoformat(),
            "info": {},
        }

    def fetch_l2_order_book(self, pair: str, limit: int = 1) -> dict:
        """
        Synthetic order book consumed by _dry_is_price_crossed() for limit-order fills.
        ask = last_close + spread/2  →  buy limit fills when limit_price >= ask
        bid = last_close - spread/2  →  sell limit fills when limit_price <= bid
        """
        price = self._replay_store.get_last_price(pair, self._replay_clock.now())
        bid, ask = self._synthetic_bid_ask(pair, price)
        ts = int(self._replay_clock.now().timestamp() * 1000)
        return {
            "asks": [[ask, 999_999.0]],
            "bids": [[bid, 999_999.0]],
            "timestamp": ts,
            "datetime": self._replay_clock.now().isoformat(),
            "nonce": ts,
        }

    # ------------------------------------------------------------------
    # Intra-candle order fill (stop-loss / take-profit accuracy)
    # ------------------------------------------------------------------

    def check_dry_limit_order_filled(
        self,
        order: dict,
        immediate: bool = False,
        orderbook: dict | None = None,
    ) -> dict:
        """
        For deferred checks (existing open orders), replace the close±spread
        synthetic order book with the last completed candle's high/low so that
        stop-losses and limit exits trigger whenever the candle's range touched
        the order price — matching backtesting behaviour.

        For immediate checks (new orders just placed), delegate to the parent
        so that market orders fill at the current close price as expected.
        """
        if immediate or order.get("status") == "closed":
            return super().check_dry_limit_order_filled(
                order, immediate=immediate, orderbook=orderbook
            )

        pair = order["symbol"]
        # Try finest resolution first so stops fire at real 1m prices when
        # the loop is running at 1-minute sub-steps.
        candle = None
        for _tf in ("1m", "5m", "15m", self._config.get("timeframe", "1h")):
            candle = self._replay_store.get_candle_ohlc(pair, _tf, self._replay_clock.now())
            if candle is not None:
                break
        if candle is None:
            return super().check_dry_limit_order_filled(
                order, immediate=False, orderbook=orderbook
            )

        low, high = candle["low"], candle["high"]
        tick = self._pair_tick(pair)
        decimals = max(0, int(round(-math.log10(tick))) + 1)
        # Intra-candle book:
        #   ask = candle low  — market fell this low  → fills buy limits & sell stops
        #   bid = candle high — market rose this high → fills sell limits & buy stops
        # Tick-aligned exact-touch semantics (like freqtrade backtesting): a limit
        # order fills iff the candle range touched its (tick-aligned) price.  The
        # ask rounds up / bid rounds down so "touched exactly" still crosses.
        candle_book: dict = {
            "asks": [[round(math.ceil(low / tick - 1e-9) * tick, decimals), 999_999.0]],
            "bids": [[round(math.floor(high / tick + 1e-9) * tick, decimals), 999_999.0]],
            "timestamp": int(self._replay_clock.now().timestamp() * 1000),
            "datetime": self._replay_clock.now().isoformat(),
            "nonce": 0,
        }

        # Stoploss orders need special fill-price handling: the parent would use
        # get_dry_market_fill_price(bids=[high]) which fills at candle-high — wrong.
        # Fill at order["price"] instead (the stop price with slippage already applied).
        if order.get("ft_order_type") == "stoploss" and order.get("status") != "closed":
            from freqtrade.misc import safe_value_fallback
            stop_trigger = safe_value_fallback(
                order, self._ft_has["stop_price_prop"], "price"
            )
            crossed = self._dry_is_price_crossed(
                pair, order["side"], stop_trigger, candle_book, is_stop=True
            )
            if crossed:
                fill_price = order["price"]
                order.update({
                    "status": "closed",
                    "filled": order["amount"],
                    "remaining": 0,
                    "average": fill_price,
                    "cost": order["amount"] * fill_price,
                })
                self.add_dry_order_fee(pair, order, "maker")
            return order

        # Regular limit orders: use candle book for crossing; fill price stays at order["price"]
        return super().check_dry_limit_order_filled(
            order, immediate=False, orderbook=candle_book
        )

    # ------------------------------------------------------------------
    # Futures no-ops
    # ------------------------------------------------------------------

    def get_fee(
        self,
        symbol: str,
        order_type: str = "",
        side: str = "",
        amount: float = 1,
        price: float = 1,
        taker_or_maker: str = "maker",
    ) -> float:
        # Binance USDT-M futures: taker 0.05%, maker 0.02%.  Freqtrade's dry-run
        # passes "taker" for market orders and immediately-crossed limit orders,
        # "maker" for limit orders that fill on a later check — matching the fee
        # split observed in real dry-run databases.
        # Binance spot: 0.1% maker and taker (no BNB discount).
        if self._is_spot():
            return 0.001
        if order_type == "market" or taker_or_maker == "taker":
            return 0.0005
        return 0.0002

    def _is_spot(self) -> bool:
        return str(self._config.get("trading_mode", "futures")) == "spot"

    def get_funding_fees(
        self, pair: str, amount: float, is_short: bool, open_date: datetime
    ) -> float:
        return self._replay_store.calculate_funding_fees(
            pair, amount, is_short, open_date, self._replay_clock.now()
        )

    def get_max_leverage(self, pair: str, stake_amount: float | None) -> float:
        # Cap leverage like Binance does: above a pair's real maximum, the
        # maintenance margin exceeds the position's margin and it would be
        # liquidated right after opening.
        if pair in self._leverage_tiers:
            return super().get_max_leverage(pair, stake_amount)
        return 125.0  # no tier data: let strategy.leverage() pass through unchanged

    # ------------------------------------------------------------------
    # Liquidation — freqtrade's Binance code, which this class doesn't inherit
    # ------------------------------------------------------------------

    def load_leverage_tiers(self) -> dict[str, list[dict]]:
        # In dry-run this reads the tier file bundled with freqtrade (no network).
        return Binance.load_leverage_tiers(self)

    def dry_run_liquidation_price(self, *args, **kwargs) -> float | None:
        return Binance.dry_run_liquidation_price(self, *args, **kwargs)

    def fetch_funding_rates(self, symbols: list[str] | None = None) -> dict[str, dict[str, float]]:
        """Mark prices of the other open positions, for cross-margin liquidation.
        Uses the last price: local mark candles are 1h, too coarse for this."""
        now = self._replay_clock.now()
        return {
            pair: {"markPrice": self._replay_store.get_last_price(pair, now)}
            for pair in symbols or []
        }

    def set_leverage(
        self, leverage: float, pair: str | None = None, accept_fail: bool = False
    ) -> None:
        pass

    def set_margin_mode(
        self,
        pair: str,
        marginMode,
        accept_fail: bool = False,
        params: dict | None = None,
    ) -> None:
        pass
