"""
BTC 15-minute Kalshi historical backtester.

Strategy copied from the BTC15M rule:
- 90-day trailing average absolute BTC-USD 1-minute close-to-close move
- Threshold = 90-day trailing average absolute 1-minute BTC move * minutes remaining
  (THRESHOLD_MODE="linear", multiplier 1). Optional, off by default: sqrt scaling,
  an edge-vs-ask filter, slippage, worst-fill and latency (see CLI flags / --sweep).
- If BTC spot > market opening target and distance > threshold: BUY YES
- If BTC spot < market opening target and distance > threshold: BUY NO
- At most one entry per market, using the first qualifying minute
- Only enter with <= 9 minutes remaining and >= 30 seconds remaining

Portfolio assumptions:
- Starting equity: $1,000 (configurable)
- Position cost budget: 2% of current equity (compounds)
- Daily stop: stop opening new positions after 5% daily equity drawdown
- No fixed $20 cap
- Taker fee estimate: 7% * contracts * price * (1-price), rounded up to cents.
  Verify the current fee schedule for this series before relying on net results.

This is a research backtest, not a trading bot. It never places orders.
Historical Kalshi candles are minute snapshots, not historical full order books;
fills are modeled at the recorded ask and do not guarantee executable depth.
"""

from __future__ import annotations

import argparse
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

# ------------------------- CONFIG -------------------------

SERIES = "KXBTC15M"
SPOT_PRODUCT = "BTC-USD"
KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
COINBASE_CANDLES = f"https://api.exchange.coinbase.com/products/{SPOT_PRODUCT}/candles"

LOOKBACK_DAYS = 90
MOVEMENT_MULTIPLIER = 1.0          # your rule: threshold = avg 1-min move x minutes remaining
THRESHOLD_MODE = "linear"          # "linear" = your rule; "sqrt" = optional random-walk scaling
RECENT_VOL_MINUTES = 60            # recent-volatility window (sqrt mode uses max(90d, recent))
SIGMA_PER_MEAN_ABS = math.sqrt(math.pi / 2)  # Gaussian: sigma = mean|x| * sqrt(pi/2)
USE_EDGE_FILTER = False            # optional: require model edge over the ask
MIN_EDGE = 0.03                    # min expected profit per $1 contract after fee/slippage
SLIPPAGE = 0.0                     # optional: assumed worse-than-quoted fill, $ per contract
FILL_MODE = "close"                # "close" = minute-end ask; "worst" = highest ask seen that minute
ENTRY_DELAY_MINUTES = 0            # decide on minute t, fill on minute t+N (order latency)
ENTRY_RULE = "first"               # "first" = original script: first minute past threshold, skip market if
                                   #   its price is outside the band; "any" = wait for a later minute in band
SPOT_LOOKAHEAD_TEST = False        # True = DON'T shift Coinbase candles: each quote sees the price 1 minute
                                   #   in the future. Diagnostic only, to test whether an old backtest leaked.
FIXED_CONTRACTS = 0.0              # >0 = buy this many contracts every trade (like a live bot), no compounding
SPOT_GAP_FILL_MINUTES = 0          # 0 = original script (no forward-fill of missing Coinbase minutes)
SPOT_OFFSET = 0.0                  # USD added to Coinbase spot to approximate the CF index Kalshi settles on
MAX_ENTRY_REMAINING_MINUTES = 9.0
MIN_ENTRY_REMAINING_SECONDS = 30
TRADE_PCT = 0.02
DAILY_DRAWDOWN_STOP_PCT = 0.05
STARTING_EQUITY = 1000.00
MIN_ENTRY_PRICE = 0.05
MAX_ENTRY_PRICE = 0.95
TAKER_FEE_RATE = 0.07 # configurable estimate; see note in summary

DATA_DIR = Path("btc15m_backtest_data")
DATA_DIR.mkdir(exist_ok=True)
SPOT_CACHE = DATA_DIR / "btc_1m_history.csv"
MARKETS_CACHE = DATA_DIR / "btc15m_markets.csv"
CANDLES_CACHE = DATA_DIR / "btc15m_kalshi_candles.csv"
ATTEMPTED_CACHE = DATA_DIR / "btc15m_candles_attempted.txt"

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "BTC15M-Historical-Backtester/1.0", "Accept": "application/json"})


# ------------------------- HELPERS -------------------------

def request_json(url: str, params: dict | None = None, retries: int = 6) -> dict:
    """GET JSON with retry/backoff for rate limits and transient errors."""
    for attempt in range(retries):
        try:
            response = SESSION.get(url, params=params, timeout=30)

            # A 404 is not temporary. Raise immediately so the caller
            # can try the historical endpoint.
            if response.status_code == 404:
                response.raise_for_status()

            if response.status_code == 429:
                wait = min(2 ** attempt, 30)
                print(f"[RATE LIMIT] Waiting {wait}s...")
                time.sleep(wait)
                continue

            if response.status_code in (500, 502, 503, 504):
                time.sleep(min(2 ** attempt, 20))
                continue

            response.raise_for_status()
            return response.json()

        except requests.HTTPError:
            raise

        except requests.RequestException:
            if attempt == retries - 1:
                raise
            time.sleep(min(2 ** attempt, 20))

    raise RuntimeError(f"Could not fetch {url}")


def to_float(value):
    try:
        if value is None or value == "":
            return np.nan
        return float(value)
    except (TypeError, ValueError):
        return np.nan


def normalize_contract_price(value):
    """Convert either dollar quotes (0..1) or legacy cents (0..100) to dollars."""
    value = to_float(value)
    if pd.isna(value):
        return np.nan
    if value > 1.0:
        value /= 100.0
    if value < 0 or value > 1:
        return np.nan
    return value


def parse_time(value):
    if value is None:
        return np.nan
    try:
        return pd.Timestamp(value).timestamp()
    except Exception:
        return np.nan


def fee_for_trade(contracts: float, price: float) -> float:
    """Approximate Kalshi taker fee, rounded up to the nearest cent per order."""
    raw_fee = TAKER_FEE_RATE * contracts * price * (1.0 - price)
    return math.ceil(raw_fee * 100.0 - 1e-10) / 100.0


def norm_cdf(x) -> np.ndarray:
    arr = np.asarray(x, dtype=float)
    return np.array([0.5 * (1.0 + math.erf(v / math.sqrt(2.0))) if np.isfinite(v) else np.nan
                     for v in arr.ravel()]).reshape(arr.shape)


def save_csv(df: pd.DataFrame, path: Path):
    df.to_csv(path, index=False)


# ------------------------- BTC SPOT HISTORY -------------------------

def download_coinbase_history(days: int, force: bool = False) -> pd.DataFrame:
    now = int(time.time())
    start = now - days * 86400 - 180
    if SPOT_CACHE.exists() and not force:
        cached = pd.read_csv(SPOT_CACHE)
        if not cached.empty and cached["timestamp"].min() <= start + 3600 and cached["timestamp"].max() >= now - 7200:
            print(f"[CACHE] Loaded {len(cached):,} BTC candles from {SPOT_CACHE}")
            return cached.sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)

    print(f"[BTC] Downloading approximately {days} days of BTC-USD 1-minute candles...")
    candles = {}
    cursor = start
    chunk_seconds = 299 * 60
    request_count = 0

    while cursor < now:
        chunk_end = min(cursor + chunk_seconds, now)
        params = {
            "granularity": 60,
            "start": datetime.fromtimestamp(cursor, timezone.utc).isoformat(),
            "end": datetime.fromtimestamp(chunk_end, timezone.utc).isoformat(),
        }
        payload = request_json(COINBASE_CANDLES, params=params)
        if not isinstance(payload, list):
            raise RuntimeError(f"Unexpected Coinbase candle response: {payload}")
        for row in payload:
            # Coinbase format: [time, low, high, open, close, volume]
            if len(row) >= 5:
                candles[int(row[0])] = float(row[4])
        cursor = chunk_end + 60
        request_count += 1
        if request_count % 25 == 0:
            print(f"[BTC] {len(candles):,} candles downloaded...")
        time.sleep(0.22)

    rows = sorted(candles.items())
    if len(rows) < days * 24 * 60 * 0.75:
        raise RuntimeError(
            f"Only {len(rows):,} BTC candles received; expected substantially more. "
            "Try again later or reduce --days."
        )
    df = pd.DataFrame(rows, columns=["timestamp", "btc_price"])
    save_csv(df, SPOT_CACHE)
    print(f"[BTC] Saved {len(df):,} candles to {SPOT_CACHE}")
    return df


def add_trailing_volatility(spot: pd.DataFrame) -> pd.DataFrame:
    """Point-in-time trailing volatility estimates (no look-ahead)."""
    df = spot.copy()
    # Coinbase candle timestamps are the START of each minute; shift by 60s so the
    # close is stamped with the time it actually became known.
    df["timestamp"] = df["timestamp"].astype("int64") + (0 if SPOT_LOOKAHEAD_TEST else 60)
    df = df.sort_values("timestamp").drop_duplicates("timestamp").set_index("timestamp")

    # Coinbase omits minutes with no trades. Put the data on a regular 1-minute grid
    # (forward-filling short gaps) so a gap doesn't get counted as one huge move and
    # quotes inside a gap still find a spot price.
    grid = pd.RangeIndex(int(df.index.min()), int(df.index.max()) + 1, 60, name="timestamp")
    df = df.reindex(grid)
    if SPOT_GAP_FILL_MINUTES > 0:
        df["btc_price"] = df["btc_price"].ffill(limit=SPOT_GAP_FILL_MINUTES)
    df = df.dropna(subset=["btc_price"]) if SPOT_GAP_FILL_MINUTES == 0 else df
    df = df.reset_index()
    df["dt"] = pd.to_datetime(df["timestamp"], unit="s", utc=True)
    df = df.set_index("dt")
    df["abs_move"] = df["btc_price"].diff().abs()

    # shift(1): only completed observations strictly before the timestamp.
    df["avg_abs_1m_move"] = (
        df["abs_move"].rolling(f"{LOOKBACK_DAYS}D", min_periods=int(LOOKBACK_DAYS * 24 * 60 * 0.70))
        .mean().shift(1)
    )
    # Short-horizon volatility: volatility clusters, a 90-day average badly
    # understates risk during a spike.
    df["recent_abs_1m_move"] = (
        df["abs_move"].rolling(RECENT_VOL_MINUTES, min_periods=RECENT_VOL_MINUTES // 2)
        .mean().shift(1)
    )
    df = df.reset_index()
    return df[["timestamp", "btc_price", "avg_abs_1m_move", "recent_abs_1m_move"]]


# ------------------------- KALSHI MARKETS -------------------------

def fetch_market_pages(path: str, params: dict, max_pages: int = 100) -> list[dict]:
    rows = []
    cursor = None
    for page_no in range(max_pages):
        page_params = dict(params)
        page_params["limit"] = 1000
        if cursor:
            page_params["cursor"] = cursor
        data = request_json(KALSHI_BASE + path, page_params)
        page = data.get("markets", [])
        rows.extend(page)
        cursor = data.get("cursor")
        if not cursor or not page:
            break
        if (page_no + 1) % 10 == 0:
            print(f"[KALSHI] {len(rows):,} market records scanned...")
    return rows


def fetch_markets(days: int, force: bool = False) -> pd.DataFrame:
    cutoff = int(time.time()) - days * 86400
    now = int(time.time())

    if MARKETS_CACHE.exists() and not force:
        cached = pd.read_csv(MARKETS_CACHE)
        if not cached.empty and cached["close_ts"].min() <= cutoff + 3600 and cached["close_ts"].max() >= now - 3600:
            print(f"[CACHE] Loaded {len(cached):,} markets from {MARKETS_CACHE}")
            return cached

    print(f"[KALSHI] Finding settled {SERIES} markets...")
    all_rows = []

    # Recent settled markets still in the live dataset.
    try:
        all_rows.extend(fetch_market_pages(
            "/markets",
            {"series_ticker": SERIES, "status": "settled", "min_close_ts": cutoff, "max_close_ts": now},
        ))
    except requests.HTTPError as exc:
        print(f"[WARN] Live settled-market query failed: {exc}")

    # Older markets may have moved to the historical archive.
    try:
        all_rows.extend(fetch_market_pages(
            "/historical/markets",
            {"series_ticker": SERIES},
        ))
    except requests.HTTPError as exc:
        print(f"[WARN] Historical market query failed: {exc}")

    by_ticker = {}
    for market in all_rows:
        ticker = str(market.get("ticker", ""))
        if not ticker.startswith(SERIES + "-"):
            continue
        close_ts = parse_time(market.get("close_time") or market.get("expected_expiration_time"))
        open_ts = parse_time(market.get("open_time"))
        target = to_float(market.get("floor_strike"))
        result = str(market.get("result", "")).lower()
        if not np.isfinite(close_ts) or not np.isfinite(open_ts):
            continue
        if close_ts < cutoff or close_ts > now or not (result in ("yes", "no")):
            continue
        if not np.isfinite(target):
            continue
        by_ticker[ticker] = {
            "ticker": ticker,
            "event_ticker": market.get("event_ticker", ""),
            "open_ts": open_ts,
            "close_ts": close_ts,
            "target": target,
            "result": result,
            "status": market.get("status", ""),
        }

    df = pd.DataFrame(by_ticker.values()).sort_values("open_ts").reset_index(drop=True)
    if df.empty:
        raise RuntimeError(
            "No settled BTC 15-minute markets found. Check the series ticker/API availability "
            "or try a smaller --days window."
        )
    if MARKETS_CACHE.exists():
        old = pd.read_csv(MARKETS_CACHE)
        merged = pd.concat([old, df]).drop_duplicates("ticker", keep="last").sort_values("open_ts")
        save_csv(merged, MARKETS_CACHE)
    else:
        save_csv(df, MARKETS_CACHE)
    print(f"[KALSHI] Found {len(df):,} settled BTC markets.")
    return df


# ------------------------- KALSHI MINUTE CANDLES -------------------------

def extract_candles_for_ticker(payload: dict, ticker: str) -> list[dict]:
    """Normalize common Kalshi batch/single candle response shapes."""
    # Batch response: {markets: [{ticker, candlesticks: [...]}, ...]}
    for item in payload.get("markets", []) if isinstance(payload, dict) else []:
        if item.get("ticker") == ticker:
            return item.get("candlesticks", [])

    # Batch response: {market_tickers: [...], market_candlesticks: [[...], ...]}
    tickers = payload.get("market_tickers", []) if isinstance(payload, dict) else []
    arrays = payload.get("market_candlesticks", []) if isinstance(payload, dict) else []
    if ticker in tickers and len(tickers) == len(arrays):
        return arrays[tickers.index(ticker)]

    # Some endpoints return a map keyed by ticker.
    keyed = payload.get("candlesticks_by_market", {}) if isinstance(payload, dict) else {}
    if ticker in keyed:
        return keyed[ticker]

    # Single-market response.
    if isinstance(payload, dict) and "candlesticks" in payload:
        return payload["candlesticks"]
    return []


def candle_price(side: dict, field: str = "close") -> float:
    """<field>_dollars is already dollars; only the legacy cents field needs the heuristic."""
    dollars = to_float(side.get(f"{field}_dollars"))
    if np.isfinite(dollars):
        return dollars if 0.0 <= dollars <= 1.0 else np.nan
    return normalize_contract_price(side.get(field))


def normalize_candle_rows(ticker: str, candles: list[dict]) -> list[dict]:
    output = []
    for c in candles:
        ts = c.get("end_period_ts") or c.get("end_ts") or c.get("timestamp")
        if ts is None:
            continue
        yes_bid = c.get("yes_bid", {}) or {}
        yes_ask = c.get("yes_ask", {}) or {}
        # Current schema uses close_dollars; archived schema may use close.
        output.append({
            "ticker": ticker,
            "timestamp": int(ts),
            "yes_bid": candle_price(yes_bid),
            "yes_ask": candle_price(yes_ask),
            "yes_ask_high": candle_price(yes_ask, "high"),   # worst price a buyer of YES saw
            "yes_bid_low": candle_price(yes_bid, "low"),     # worst price a buyer of NO saw
            "volume": to_float(c.get("volume_fp", c.get("volume"))),
        })
    return output


def fetch_one_market_candles(ticker: str, open_ts: int, close_ts: int) -> list[dict]:
    params = {
        "start_ts": max(0, int(open_ts) - 60),
        "end_ts": int(close_ts),
        "period_interval": 1,
    }
    # Try the current live-series candle endpoint first.
    live_url = f"{KALSHI_BASE}/series/{SERIES}/markets/{ticker}/candlesticks"
    try:
        payload = request_json(live_url, params)
        candles = extract_candles_for_ticker(payload, ticker)
        if candles:
            return normalize_candle_rows(ticker, candles)
    except requests.HTTPError:
        pass

    # Archived markets use this endpoint.
    historical_url = f"{KALSHI_BASE}/historical/markets/{ticker}/candlesticks"
    payload = request_json(historical_url, params)
    candles = extract_candles_for_ticker(payload, ticker)
    return normalize_candle_rows(ticker, candles)


def fetch_all_kalshi_candles(markets: pd.DataFrame, force: bool = False) -> pd.DataFrame:
    """Download minute candles for markets not already cached; merge with the cache."""
    cached = pd.DataFrame()
    attempted = set()
    if CANDLES_CACHE.exists() and not force:
        cached = pd.read_csv(CANDLES_CACHE)
        if "yes_ask_high" not in cached.columns:
            print("[CACHE] Candle cache predates worst-fill columns; re-downloading once.")
            cached = pd.DataFrame()
        elif ATTEMPTED_CACHE.exists():
            attempted = set(ATTEMPTED_CACHE.read_text().split())
    present = set(cached["ticker"].astype(str)) if not cached.empty else set()
    todo = markets[~markets["ticker"].astype(str).isin(present | attempted)].reset_index(drop=True)

    if todo.empty:
        print(f"[CACHE] Loaded {len(cached):,} Kalshi candles from {CANDLES_CACHE}")
        return cached

    rows = []
    total = len(todo)
    print(f"[KALSHI] Downloading minute candles for {total:,} markets "
          f"({len(markets) - total:,} already cached)...")
    for index, market in todo.iterrows():
        ticker = str(market["ticker"])
        try:
            rows.extend(fetch_one_market_candles(ticker, int(market["open_ts"]), int(market["close_ts"])))
        except Exception as exc:
            print(f"[WARN] {ticker}: candle download failed: {exc}")
        if (index + 1) % 100 == 0 or index + 1 == total:
            print(f"[KALSHI] Candle progress: {index + 1:,}/{total:,} markets | {len(rows):,} candles")
        time.sleep(0.08)  # gentle pacing; retry logic handles 429s

    df = pd.concat([cached, pd.DataFrame(rows)], ignore_index=True)
    if df.empty:
        raise RuntimeError("No Kalshi candles downloaded. Check API availability and series ticker.")
    df = df.drop_duplicates(["ticker", "timestamp"]).sort_values(["ticker", "timestamp"])
    save_csv(df, CANDLES_CACHE)
    ATTEMPTED_CACHE.write_text("\n".join(sorted(attempted | present | set(todo["ticker"].astype(str)))))
    print(f"[KALSHI] Saved {len(df):,} minute quotes to {CANDLES_CACHE}")
    return df


# ------------------------- BACKTEST ENGINE -------------------------

def run_backtest(
    markets: pd.DataFrame,
    kalshi_candles: pd.DataFrame,
    spot: pd.DataFrame,
    starting_equity: float,
    force_days: int,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Run the strategy without repeatedly scanning the entire Kalshi quote table.

    The previous implementation filtered all 128k+ quotes once per market
    (8,536 markets), creating billions of unnecessary comparisons. We now
    align spot data to all quotes once, group quotes by ticker once, and then
    process each market's small group.
    """
    started = time.perf_counter()

    spot = spot.copy().sort_values("timestamp")
    spot["timestamp"] = spot["timestamp"].astype("int64")

    quotes = kalshi_candles.copy()
    quotes["timestamp"] = quotes["timestamp"].astype("int64")
    quotes["ticker"] = quotes["ticker"].astype(str)
    quotes = quotes.sort_values("timestamp")

    print(
        f"[BACKTEST] Aligning {len(quotes):,} Kalshi quotes with "
        f"{len(spot):,} BTC spot candles..."
    )
    aligned_quotes = pd.merge_asof(
        quotes,
        spot,
        on="timestamp",
        direction="backward",
        tolerance=90,
    )

    if SPOT_OFFSET:
        aligned_quotes["btc_price"] = aligned_quotes["btc_price"] + SPOT_OFFSET

    # Build a direct ticker -> quote-group lookup. This avoids scanning the
    # complete quote DataFrame for every market.
    quote_groups = {
        str(ticker): group.sort_values("timestamp")
        for ticker, group in aligned_quotes.groupby("ticker", sort=False)
    }
    del aligned_quotes
    print(
        f"[BACKTEST] Prepared {len(quote_groups):,} market quote groups. "
        f"Starting market evaluation..."
    )

    trades = []
    no_signal = []
    equity = float(starting_equity)
    daily_start = {}
    stopped_days = set()

    markets = markets.sort_values("open_ts").reset_index(drop=True)
    total_markets = len(markets)

    for market_number, (_, market) in enumerate(markets.iterrows(), start=1):
        ticker = str(market["ticker"])
        market_quotes = quote_groups.get(ticker)

        if market_quotes is None or market_quotes.empty:
            no_signal.append({"ticker": ticker, "reason": "No Kalshi minute candles"})
        else:
            # Only quote observations inside the market window.
            market_quotes = market_quotes[
                (market_quotes["timestamp"] >= int(market["open_ts"])) &
                (market_quotes["timestamp"] <= int(market["close_ts"]))
            ]

            if market_quotes.empty:
                no_signal.append({"ticker": ticker, "reason": "No quotes inside market window"})
            else:
                # Execution prices: optionally the worst price inside the minute, and
                # optionally N minutes after the decision (latency). Computed on the full
                # market window BEFORE any row filtering so shifts line up with real minutes.
                market_quotes = market_quotes.copy()
                for col in ("yes_ask_high", "yes_bid_low"):
                    if col not in market_quotes:
                        market_quotes[col] = np.nan
                if FILL_MODE == "worst":
                    ask_src = np.fmax(market_quotes["yes_ask_high"], market_quotes["yes_ask"])
                    bid_src = np.fmin(market_quotes["yes_bid_low"], market_quotes["yes_bid"])
                else:
                    ask_src = market_quotes["yes_ask"]
                    bid_src = market_quotes["yes_bid"]
                d = ENTRY_DELAY_MINUTES
                gap_ok = (market_quotes["timestamp"].shift(-d) - market_quotes["timestamp"]) == 60 * d
                market_quotes["fill_ask"] = ask_src.shift(-d).where(gap_ok)
                market_quotes["fill_bid"] = bid_src.shift(-d).where(gap_ok)
                market_quotes["fill_ts"] = market_quotes["timestamp"].shift(-d).where(gap_ok)
                # Spot price and trailing volatility were aligned globally above.
                aligned = market_quotes.dropna(
                    subset=["btc_price", "avg_abs_1m_move"]
                ).copy()

                if aligned.empty:
                    no_signal.append({
                        "ticker": ticker,
                        "reason": "Missing BTC price or 90-day volatility history",
                    })
                else:
                    # Only consider the final nine minutes; use the first
                    # qualifying observation so each market gets at most one entry.
                    aligned["seconds_remaining"] = (
                        float(market["close_ts"]) - aligned["timestamp"]
                    )
                    aligned = aligned[
                        (aligned["seconds_remaining"] <= MAX_ENTRY_REMAINING_MINUTES * 60) &
                        (aligned["seconds_remaining"] >= MIN_ENTRY_REMAINING_SECONDS)
                    ].copy()

                    if aligned.empty:
                        no_signal.append({
                            "ticker": ticker,
                            "reason": "No quote in the allowed entry window",
                        })
                    else:
                        target = float(market["target"])
                        aligned["distance"] = (aligned["btc_price"] - target).abs()
                        minutes_left = aligned["seconds_remaining"] / 60.0

                        if THRESHOLD_MODE == "linear":
                            # Original rule (90-day average only, linear in time).
                            mean_abs = aligned["avg_abs_1m_move"].to_numpy(float)
                            aligned["threshold"] = mean_abs * MOVEMENT_MULTIPLIER * minutes_left
                        else:
                            # Random-walk scaling: sigma over N minutes = sigma_1m * sqrt(N).
                            mean_abs = np.fmax(
                                aligned["avg_abs_1m_move"].to_numpy(float),
                                aligned["recent_abs_1m_move"].to_numpy(float),
                            )
                            aligned["threshold"] = (
                                MOVEMENT_MULTIPLIER * mean_abs * SIGMA_PER_MEAN_ABS
                                * np.sqrt(minutes_left)
                            )

                        sigma_n = mean_abs * SIGMA_PER_MEAN_ABS * np.sqrt(minutes_left)
                        aligned["p_model"] = norm_cdf(aligned["distance"].to_numpy(float) / sigma_n)

                        aligned["is_yes"] = aligned["btc_price"] > target
                        # Decision uses only what is visible at signal time (minute-end quote)...
                        seen = np.where(
                            aligned["is_yes"], aligned["yes_ask"], 1.0 - aligned["yes_bid"]
                        )
                        decision_price = seen + SLIPPAGE
                        fee_per_contract = TAKER_FEE_RATE * decision_price * (1.0 - decision_price)
                        aligned["edge"] = aligned["p_model"] - decision_price - fee_per_contract
                        # ...execution uses the (possibly later / worse) fill price.
                        quoted = np.where(
                            aligned["is_yes"], aligned["fill_ask"], 1.0 - aligned["fill_bid"]
                        )
                        aligned["quoted_price"] = quoted
                        aligned["entry"] = quoted + SLIPPAGE
                        fill_remaining = float(market["close_ts"]) - aligned["fill_ts"]

                        signal_ok = aligned["distance"] > aligned["threshold"]
                        if USE_EDGE_FILTER:
                            signal_ok &= aligned["edge"] >= MIN_EDGE
                        price_ok = (
                            pd.Series(decision_price, index=aligned.index).between(MIN_ENTRY_PRICE, MAX_ENTRY_PRICE)
                            & aligned["entry"].between(MIN_ENTRY_PRICE, MAX_ENTRY_PRICE)
                            & (fill_remaining >= MIN_ENTRY_REMAINING_SECONDS)
                        )
                        if ENTRY_RULE == "first":
                            # Original behaviour: only the FIRST minute past the threshold counts.
                            # If its price is outside the band, the market is skipped.
                            qualifying = aligned[signal_ok].head(1)
                            qualifying = qualifying[price_ok.loc[qualifying.index]]
                        else:
                            qualifying = aligned[signal_ok & price_ok]

                        if qualifying.empty:
                            no_signal.append({
                                "ticker": ticker,
                                "reason": "No minute passed distance/price/edge filters",
                            })
                        else:
                            signal = qualifying.iloc[0]
                            direction = "yes" if bool(signal["is_yes"]) else "no"
                            entry = float(signal["entry"])

                            if not np.isfinite(entry) or not (
                                MIN_ENTRY_PRICE <= entry <= MAX_ENTRY_PRICE
                            ):
                                no_signal.append({
                                    "ticker": ticker,
                                    "reason": f"Entry price outside filter: {entry}",
                                })
                            else:
                                day = datetime.fromtimestamp(
                                    float(signal["timestamp"]), timezone.utc
                                ).date().isoformat()
                                if day not in daily_start:
                                    daily_start[day] = equity

                                if (
                                    day in stopped_days or
                                    equity <= daily_start[day] * (1.0 - DAILY_DRAWDOWN_STOP_PCT)
                                ):
                                    stopped_days.add(day)
                                    no_signal.append({
                                        "ticker": ticker,
                                        "reason": "Daily drawdown stop already reached",
                                    })
                                else:
                                    # Position cost is capped at 2% of current
                                    # equity. No fixed dollar cap.
                                    budget = equity * TRADE_PCT
                                    contracts = math.floor((budget / entry) * 100) / 100.0
                                    if FIXED_CONTRACTS > 0:
                                        contracts = FIXED_CONTRACTS
                                        cost = contracts * entry
                                        fee = fee_for_trade(contracts, entry)
                                        budget = cost + fee

                                    # Keep the original fee-aware sizing rule.
                                    while contracts > 0 and FIXED_CONTRACTS <= 0:
                                        cost = contracts * entry
                                        fee = fee_for_trade(contracts, entry)
                                        if cost + fee <= budget + 1e-9:
                                            break
                                        contracts = (
                                            math.floor((contracts - 0.01) * 100 + 1e-8) / 100.0
                                        )

                                    if contracts <= 0:
                                        no_signal.append({
                                            "ticker": ticker,
                                            "reason": "Budget too small for one contract",
                                        })
                                    else:
                                        result = str(market["result"]).lower()
                                        won = result == direction
                                        payout = contracts if won else 0.0
                                        net_pnl = payout - cost - fee
                                        equity_before = equity
                                        equity += net_pnl

                                        gross_win_multiplier = (
                                            (1.0 / entry) if won else np.nan
                                        )
                                        net_win_multiplier = (
                                            ((payout - fee) / (cost + fee))
                                            if won and (cost + fee) > 0 else np.nan
                                        )

                                        trades.append({
                                            "ticker": ticker,
                                            "event_ticker": market.get("event_ticker", ""),
                                            "entry_time_utc": datetime.fromtimestamp(
                                                float(signal["timestamp"]), timezone.utc
                                            ).isoformat(),
                                            "seconds_remaining": round(
                                                float(signal["seconds_remaining"]), 2
                                            ),
                                            "direction": direction.upper(),
                                            "btc_price": float(signal["btc_price"]),
                                            "target_price": float(market["target"]),
                                            "distance": float(signal["distance"]),
                                            "average_1m_move": float(signal["avg_abs_1m_move"]),
                                            "recent_1m_move": float(signal["recent_abs_1m_move"]),
                                            "model_prob": float(signal["p_model"]),
                                            "model_edge": float(signal["edge"]),
                                            "quoted_price": float(signal["quoted_price"]),
                                            "threshold": float(signal["threshold"]),
                                            "entry_price": entry,
                                            "contracts": contracts,
                                            "trade_budget": budget,
                                            "contract_cost": cost,
                                            "estimated_fee": fee,
                                            "result": result.upper(),
                                            "won": won,
                                            "payout": payout,
                                            "net_pnl": net_pnl,
                                            "gross_win_multiplier": gross_win_multiplier,
                                            "net_win_multiplier": net_win_multiplier,
                                            "equity_before": equity_before,
                                            "equity_after": equity,
                                            "market_open_utc": datetime.fromtimestamp(
                                                float(market["open_ts"]), timezone.utc
                                            ).isoformat(),
                                            "market_close_utc": datetime.fromtimestamp(
                                                float(market["close_ts"]), timezone.utc
                                            ).isoformat(),
                                        })

        if market_number % 100 == 0 or market_number == total_markets:
            elapsed = time.perf_counter() - started
            rate = market_number / elapsed if elapsed > 0 else 0.0
            remaining = (
                (total_markets - market_number) / rate if rate > 0 else 0.0
            )
            print(
                f"[BACKTEST] {market_number:,}/{total_markets:,} markets | "
                f"{len(trades):,} trades | {elapsed:.1f}s elapsed | "
                f"{remaining:.1f}s remaining"
            )

    elapsed = time.perf_counter() - started
    print(
        f"[BACKTEST] Finished {total_markets:,} markets in {elapsed:.1f}s. "
        f"Trades: {len(trades):,}; no-signal markets: {len(no_signal):,}."
    )
    return pd.DataFrame(trades), pd.DataFrame(no_signal)


# ------------------------- REPORTING -------------------------

def print_report(trades: pd.DataFrame, no_signal: pd.DataFrame, starting_equity: float):
    print("\n" + "=" * 68)
    print("BTC 15-MINUTE KALSHI BACKTEST RESULTS")
    print("=" * 68)
    print(f"Series:                         {SERIES}")
    print(f"Markets with trades:             {len(trades):,}")
    print(f"Markets without trades:          {len(no_signal):,}")

    if trades.empty:
        print("\nNo trades were generated. Review the data-download warnings and caches.")
        return

    wins = trades[trades["won"]]
    losses = trades[~trades["won"]]
    win_rate = len(wins) / len(trades) * 100
    final_equity = float(trades.iloc[-1]["equity_after"])
    net_profit = final_equity - starting_equity
    total_cost = float(trades["contract_cost"].sum())
    total_fees = float(trades["estimated_fee"].sum())
    gross_payout = float(trades["payout"].sum())

    # Drawdown from the running equity peak.
    equity_curve = pd.Series([starting_equity] + trades["equity_after"].astype(float).tolist())
    running_peak = equity_curve.cummax()
    drawdowns = (equity_curve / running_peak) - 1.0
    max_drawdown = abs(float(drawdowns.min())) * 100

    avg_win_mult = float(wins["gross_win_multiplier"].mean()) if not wins.empty else np.nan
    avg_net_win_mult = float(wins["net_win_multiplier"].mean()) if not wins.empty else np.nan
    avg_loss_pct = float((losses["net_pnl"] / losses["contract_cost"]).mean() * 100) if not losses.empty else np.nan

    print(f"Starting portfolio:              ${starting_equity:,.2f}")
    print(f"Final portfolio:                 ${final_equity:,.2f}")
    print(f"Net profit:                      ${net_profit:,.2f}")
    print(f"ROI:                             {net_profit / starting_equity * 100:.2f}%")
    print(f"Win rate:                        {win_rate:.2f}%")
    print(f"Average winning multiplier:      {avg_win_mult:.4f}x (before fees)")
    print(f"Average net winning multiplier:  {avg_net_win_mult:.4f}x (after fee estimate)")
    print(f"Average losing trade:            {avg_loss_pct:.2f}% of contract cost")
    be = float((trades["contract_cost"] + trades["estimated_fee"]).sum() / trades["contracts"].sum())
    actual = float(trades["payout"].sum() / trades["contracts"].sum())
    print(f"Break-even win rate (size-wtd):  {be * 100:.2f}%   actual: {actual * 100:.2f}%   margin: {(actual - be) * 100:+.2f} pts")
    print(f"Total contract cost:             ${total_cost:,.2f}")
    print(f"Total estimated fees:            ${total_fees:,.2f}")
    print(f"Total payouts:                   ${gross_payout:,.2f}")
    print(f"Maximum portfolio drawdown:      {max_drawdown:.2f}%")
    print(f"YES trades / wins:                {(trades['direction'] == 'YES').sum():,} / {wins[wins['direction'] == 'YES'].shape[0]:,}")
    print(f"NO trades / wins:                 {(trades['direction'] == 'NO').sum():,} / {wins[wins['direction'] == 'NO'].shape[0]:,}")

    cal = trades.copy()
    cal["bucket"] = pd.cut(cal["model_prob"], [0, 0.7, 0.8, 0.9, 0.95, 0.99, 1.0])
    cal_tbl = cal.groupby("bucket", observed=True).agg(
        trades=("won", "size"), predicted=("model_prob", "mean"), actual=("won", "mean"),
        avg_entry=("entry_price", "mean"),
    )
    print("\nModel calibration (predicted win prob vs actual; actual << predicted = overconfident):")
    print(cal_tbl.round(3).to_string())

    daily = trades.copy()
    daily["date"] = pd.to_datetime(daily["entry_time_utc"], utc=True).dt.date.astype(str)
    daily_summary = daily.groupby("date").agg(
        trades=("ticker", "count"),
        wins=("won", "sum"),
        net_pnl=("net_pnl", "sum"),
    ).reset_index()
    daily_summary["win_rate_pct"] = daily_summary["wins"] / daily_summary["trades"] * 100
    save_csv(daily_summary, DATA_DIR / "btc_daily_performance.csv")

    print("\nFiles saved:")
    print(f"  {DATA_DIR / 'btc_all_trades.csv'}")
    print(f"  {DATA_DIR / 'btc_winners.csv'}")
    print(f"  {DATA_DIR / 'btc_losers.csv'}")
    print(f"  {DATA_DIR / 'btc_no_signal.csv'}")
    print(f"  {DATA_DIR / 'btc_daily_performance.csv'}")
    print(f"  {DATA_DIR / 'btc_backtest_summary.txt'}")

    summary = [
        "BTC 15-minute Kalshi backtest",
        f"Series: {SERIES}",
        f"Trades: {len(trades)}",
        f"Win rate: {win_rate:.2f}%",
        f"Average winning multiplier (pre-fee): {avg_win_mult:.4f}x",
        f"Average net winning multiplier: {avg_net_win_mult:.4f}x",
        f"Starting equity: ${starting_equity:.2f}",
        f"Final equity: ${final_equity:.2f}",
        f"Net profit: ${net_profit:.2f}",
        f"ROI: {net_profit / starting_equity * 100:.2f}%",
        f"Estimated fees: ${total_fees:.2f}",
        f"Maximum drawdown: {max_drawdown:.2f}%",
        "",
        "Caution: Kalshi minute candles do not contain historical order-book depth.",
        "Entries are modeled at recorded ask quotes; actual fills may be worse or unavailable.",
        f"Fee estimate uses rate {TAKER_FEE_RATE:.4f}; verify current KXBTC15M fee schedule.",
        "Spot feed is Coinbase BTC-USD, while Kalshi settlement uses CF Benchmarks BTC index.",
    ]
    (DATA_DIR / "btc_backtest_summary.txt").write_text("\n".join(summary), encoding="utf-8")


def summarize(trades: pd.DataFrame, starting_equity: float) -> dict:
    if trades.empty:
        return {"trades": 0}
    eq = pd.Series([starting_equity] + trades["equity_after"].tolist())
    return {
        "trades": len(trades),
        "win%": round(trades["won"].mean() * 100, 2),
        "breakeven%": round(float((trades["contract_cost"] + trades["estimated_fee"]).sum() / trades["contracts"].sum()) * 100, 2),
        "ROI%": round((eq.iloc[-1] / starting_equity - 1) * 100, 1),
        "maxDD%": round(abs(float((eq / eq.cummax() - 1).min())) * 100, 1),
    }


def run_sweep(markets, kalshi_candles, spot, equity):
    """Re-run under progressively harsher execution assumptions to see which one
    closes the gap to your live/demo results."""
    import contextlib, io
    global SLIPPAGE, FILL_MODE, ENTRY_DELAY_MINUTES
    ladder = [
        ("1 optimistic: close ask, 0c slip, no delay", 0.00, "close", 0),
        ("2 + 1c slippage",                           0.01, "close", 0),
        ("3 + 3c slippage",                           0.03, "close", 0),
        ("4 worst ask in minute, 1c slip",            0.01, "worst", 0),
        ("5 close ask, 1c slip, 1-min latency",       0.01, "close", 1),
        ("6 worst ask, 1c slip, 1-min latency",       0.01, "worst", 1),
    ]
    saved = (SLIPPAGE, FILL_MODE, ENTRY_DELAY_MINUTES)
    rows = []
    for label, slip, fill, delay in ladder:
        SLIPPAGE, FILL_MODE, ENTRY_DELAY_MINUTES = slip, fill, delay
        with contextlib.redirect_stdout(io.StringIO()):
            tr, _ = run_backtest(markets, kalshi_candles, spot, equity, 0)
        rows.append({"scenario": label, **summarize(tr, equity)})
    SLIPPAGE, FILL_MODE, ENTRY_DELAY_MINUTES = saved
    out = pd.DataFrame(rows)
    print("\nEXECUTION-REALISM SWEEP (same signals, harsher fills)")
    print(out.to_string(index=False))
    save_csv(out, DATA_DIR / "btc_execution_sweep.csv")


def main():
    global THRESHOLD_MODE, MOVEMENT_MULTIPLIER, MIN_EDGE, USE_EDGE_FILTER, SLIPPAGE
    global FILL_MODE, ENTRY_DELAY_MINUTES, MAX_ENTRY_PRICE, MIN_ENTRY_PRICE, SPOT_OFFSET
    global ENTRY_RULE, SPOT_GAP_FILL_MINUTES, SPOT_LOOKAHEAD_TEST, FIXED_CONTRACTS
    parser = argparse.ArgumentParser(description="Backtest the BTC15M-style strategy on Kalshi BTC 15-minute markets.")
    parser.add_argument("--days", type=int, default=90, help="Historical market period to test (default: 90)")
    parser.add_argument("--equity", type=float, default=STARTING_EQUITY, help="Starting portfolio value (default: 1000)")
    parser.add_argument("--force-download", action="store_true", help="Redownload data instead of using CSV caches")
    parser.add_argument("--threshold-mode", choices=["sqrt", "linear"], default=THRESHOLD_MODE,
                        help="linear = your rule (default); sqrt = random-walk scaling")
    parser.add_argument("--multiplier", type=float, default=MOVEMENT_MULTIPLIER)
    parser.add_argument("--min-edge", type=float, default=MIN_EDGE)
    parser.add_argument("--edge-filter", action="store_true", help="Optional: require model edge over the ask")
    parser.add_argument("--slippage", type=float, default=SLIPPAGE, help="Dollars per contract")
    parser.add_argument("--fill-mode", choices=["close", "worst"], default=FILL_MODE,
                        help="worst = highest ask seen during the minute (pessimistic)")
    parser.add_argument("--delay-minutes", type=int, default=ENTRY_DELAY_MINUTES,
                        help="Fill N minutes after the signal minute (latency)")
    parser.add_argument("--max-price", type=float, default=MAX_ENTRY_PRICE,
                        help="Highest price you will pay per contract (default 0.95)")
    parser.add_argument("--min-price", type=float, default=MIN_ENTRY_PRICE,
                        help="Lowest price you will pay per contract (default 0.05)")
    parser.add_argument("--spot-offset", type=float, default=SPOT_OFFSET,
                        help="USD added to Coinbase spot (index basis); measure it with basis_check.py")
    parser.add_argument("--entry-rule", choices=["first", "any"], default=ENTRY_RULE,
                        help="first = original script (default); any = wait for a later in-band minute")
    parser.add_argument("--spot-gap-fill", type=int, default=SPOT_GAP_FILL_MINUTES,
                        help="Forward-fill up to N missing Coinbase minutes (0 = original)")
    parser.add_argument("--start", default=None,
                        help="First day to test, YYYY-MM-DD (Chicago time). Overrides --days.")
    parser.add_argument("--end", default=None,
                        help="Last day to test, YYYY-MM-DD (Chicago time, inclusive). Default: today.")
    parser.add_argument("--fixed-contracts", type=float, default=FIXED_CONTRACTS,
                        help="Buy this many contracts per trade instead of 2%% of equity (e.g. 40.81 like live)")
    parser.add_argument("--lookahead-test", action="store_true",
                        help="DIAGNOSTIC: leak 1 minute of future BTC price, to see if an old backtest did")
    parser.add_argument("--sweep", action="store_true",
                        help="Also run the execution-realism sweep")
    args = parser.parse_args()
    FILL_MODE = args.fill_mode
    MAX_ENTRY_PRICE = args.max_price
    MIN_ENTRY_PRICE = args.min_price
    SPOT_OFFSET = args.spot_offset
    ENTRY_RULE = args.entry_rule
    SPOT_GAP_FILL_MINUTES = args.spot_gap_fill
    SPOT_LOOKAHEAD_TEST = args.lookahead_test
    FIXED_CONTRACTS = args.fixed_contracts

    window_start = window_end = None
    if args.start:
        tz = "America/Chicago"
        window_start = int(pd.Timestamp(args.start, tz=tz).timestamp())
        window_end = int((pd.Timestamp(args.end, tz=tz) + pd.Timedelta(days=1)).timestamp()) if args.end \
            else int(time.time())
        args.days = max(1, math.ceil((time.time() - window_start) / 86400) + 1)
    if SPOT_LOOKAHEAD_TEST:
        print("[DIAGNOSTIC] --lookahead-test ON: results use 1 minute of FUTURE BTC price and are NOT real.")
    ENTRY_DELAY_MINUTES = args.delay_minutes

    THRESHOLD_MODE = args.threshold_mode
    MOVEMENT_MULTIPLIER = args.multiplier
    MIN_EDGE = args.min_edge
    SLIPPAGE = args.slippage
    USE_EDGE_FILTER = args.edge_filter

    print("\nBTC 15M BACKTEST — NO ORDERS WILL BE PLACED")
    print(f"Market sample: {args.start + ' to ' + (args.end or 'now') if args.start else str(args.days) + ' days'} | Volatility lookback: {LOOKBACK_DAYS} days")
    print(f"Entry window: <= {MAX_ENTRY_REMAINING_MINUTES:g} minutes remaining | price band: {MIN_ENTRY_PRICE:.2f}-{MAX_ENTRY_PRICE:.2f} | spot offset: ${SPOT_OFFSET:+.1f} | entry rule: {ENTRY_RULE}")
    print(f"Threshold: {THRESHOLD_MODE} x{MOVEMENT_MULTIPLIER:g} | edge filter: "
          f"{'on (min ' + format(MIN_EDGE, '.3f') + ')' if USE_EDGE_FILTER else 'off'} | slippage: ${SLIPPAGE:.3f}")
    print(f"Position size: {(str(FIXED_CONTRACTS) + ' contracts fixed') if FIXED_CONTRACTS > 0 else format(TRADE_PCT, '.1%') + ' of equity'} | Daily stop: {DAILY_DRAWDOWN_STOP_PCT:.1%}")
    print(f"Starting equity: ${args.equity:,.2f}\n")

    spot_raw = download_coinbase_history(args.days + LOOKBACK_DAYS, force=args.force_download)
    spot = add_trailing_volatility(spot_raw)

    markets = fetch_markets(args.days, force=args.force_download)
    if window_start is not None:
        markets = markets[(markets["close_ts"] > window_start) & (markets["close_ts"] <= window_end)]
        markets = markets.reset_index(drop=True)
        print(f"[WINDOW] Testing {len(markets):,} markets closing "
              f"{pd.Timestamp(window_start, unit='s', tz='UTC').tz_convert('America/Chicago'):%Y-%m-%d %H:%M} to "
              f"{pd.Timestamp(window_end, unit='s', tz='UTC').tz_convert('America/Chicago'):%Y-%m-%d %H:%M} (Chicago)")
        if markets.empty:
            raise RuntimeError("No settled markets in that date window.")
    kalshi_candles = fetch_all_kalshi_candles(markets, force=args.force_download)

    trades, no_signal = run_backtest(markets, kalshi_candles, spot, args.equity, args.days)

    if args.sweep:
        run_sweep(markets, kalshi_candles, spot, args.equity)

    DATA_DIR.mkdir(exist_ok=True)
    if trades.empty:
        save_csv(trades, DATA_DIR / "btc_all_trades.csv")
        save_csv(trades, DATA_DIR / "btc_winners.csv")
        save_csv(trades, DATA_DIR / "btc_losers.csv")
    else:
        save_csv(trades, DATA_DIR / "btc_all_trades.csv")
        save_csv(trades[trades["won"]], DATA_DIR / "btc_winners.csv")
        save_csv(trades[~trades["won"]], DATA_DIR / "btc_losers.csv")
    save_csv(no_signal, DATA_DIR / "btc_no_signal.csv")
    print_report(trades, no_signal, args.equity)


if __name__ == "__main__":
    main()
