"""
ETH 15-minute Kalshi historical backtester.

Strategy copied from the BTC15M rule:
- 90-day trailing average absolute ETH-USD 1-minute close-to-close move
- Threshold = average move * MOVEMENT_MULTIPLIER (1) * minutes remaining
- If ETH spot > market opening target and distance > threshold: BUY YES
- If ETH spot < market opening target and distance > threshold: BUY NO
- At most one entry per market, using the first qualifying minute
- Only enter with <= MAX_ENTRY_REMAINING_MINUTES (6) minutes remaining and >= 30 seconds remaining

Portfolio assumptions:
- Starting equity: $1,000 (configurable)
- Position cost budget: 2% of current equity (compounds)
- Daily stop: stop opening new positions after 5% daily equity drawdown
- No fixed $20 cap
- Taker fee: 0.07 * contracts * price * (1-price), rounded up to cents (Kalshi standard rate).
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

SERIES = "KXETH15M"
SPOT_PRODUCT = "ETH-USD"
KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
COINBASE_CANDLES = f"https://api.exchange.coinbase.com/products/{SPOT_PRODUCT}/candles"

LOOKBACK_DAYS = 90
MOVEMENT_MULTIPLIER = 1
MAX_ENTRY_REMAINING_MINUTES = 6.0
MIN_ENTRY_REMAINING_SECONDS = 30
TRADE_PCT = 0.02
DAILY_DRAWDOWN_STOP_PCT = 0.05
STARTING_EQUITY = 1000.00
MIN_ENTRY_PRICE = 0.05
MAX_ENTRY_PRICE = 0.95
TAKER_FEE_RATE = 0.07  # Kalshi standard taker rate; your live BTC fills matched it

DATA_DIR = Path("eth15m_backtest_data")
DATA_DIR.mkdir(exist_ok=True)
SPOT_CACHE = DATA_DIR / "eth_1m_history.csv"
MARKETS_CACHE = DATA_DIR / "eth15m_markets.csv"
CANDLES_CACHE = DATA_DIR / "eth15m_kalshi_candles.csv"

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "ETH15M-Historical-Backtester/1.0", "Accept": "application/json"})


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


def save_csv(df: pd.DataFrame, path: Path):
    df.to_csv(path, index=False)


# ------------------------- ETH SPOT HISTORY -------------------------

def download_coinbase_history(days: int, force: bool = False) -> pd.DataFrame:
    now = int(time.time())
    start = now - days * 86400 - 180
    if SPOT_CACHE.exists() and not force:
        cached = pd.read_csv(SPOT_CACHE)
        if not cached.empty and cached["timestamp"].min() <= start + 3600 and cached["timestamp"].max() >= now - 7200:
            print(f"[CACHE] Loaded {len(cached):,} ETH candles from {SPOT_CACHE}")
            return cached.sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)

    print(f"[ETH] Downloading approximately {days} days of ETH-USD 1-minute candles...")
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
            print(f"[ETH] {len(candles):,} candles downloaded...")
        time.sleep(0.22)

    rows = sorted(candles.items())
    if len(rows) < days * 24 * 60 * 0.75:
        raise RuntimeError(
            f"Only {len(rows):,} ETH candles received; expected substantially more. "
            "Try again later or reduce --days."
        )
    df = pd.DataFrame(rows, columns=["timestamp", "eth_price"])
    save_csv(df, SPOT_CACHE)
    print(f"[ETH] Saved {len(df):,} candles to {SPOT_CACHE}")
    return df


def add_trailing_volatility(spot: pd.DataFrame) -> pd.DataFrame:
    """Create a point-in-time trailing 90-day mean absolute 1-minute move."""
    df = spot.copy()
    # Coinbase candle timestamps represent the START of each minute.
    # Move timestamps forward so the closing price is assigned
    # to the time it actually becomes available.
    df["timestamp"] = df["timestamp"].astype("int64") + 60
    df["dt"] = pd.to_datetime(df["timestamp"], unit="s", utc=True)
    df = df.sort_values("timestamp").drop_duplicates("timestamp").set_index("dt")
    # Count only moves between consecutive minutes, like the live bot does. Without this,
    # a gap in Coinbase data is counted as one oversized 1-minute move.
    consecutive = df["timestamp"].diff() == 60
    df["abs_move"] = df["eth_price"].diff().abs().where(consecutive)

    # Shift one row: the benchmark available at a candle timestamp uses only
    # completed observations strictly before that timestamp.
    df["avg_abs_1m_move"] = (
        df["abs_move"].rolling(f"{LOOKBACK_DAYS}D", min_periods=int(LOOKBACK_DAYS * 24 * 60 * 0.65))
        .mean()
        .shift(1)
    )
    df = df.reset_index()
    return df[["timestamp", "eth_price", "avg_abs_1m_move"]]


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
            "No settled ETH 15-minute markets found. Check the series ticker/API availability "
            "or try a smaller --days window."
        )
    if MARKETS_CACHE.exists():
        old = pd.read_csv(MARKETS_CACHE)
        save_csv(pd.concat([old, df]).drop_duplicates("ticker", keep="last").sort_values("open_ts"), MARKETS_CACHE)
    else:
        save_csv(df, MARKETS_CACHE)
    print(f"[KALSHI] Found {len(df):,} settled ETH markets.")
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


def candle_price(side: dict) -> float:
    """close_dollars is already in dollars; only the legacy cents field needs converting."""
    dollars = to_float(side.get("close_dollars"))
    if np.isfinite(dollars):
        return dollars if 0.0 <= dollars <= 1.0 else np.nan
    return normalize_contract_price(side.get("close"))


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
    """Download candles only for markets not already cached, then merge with the cache.

    The old version re-downloaded EVERY market whenever one was missing, and a new market
    appears every 15 minutes, so in practice every run re-downloaded everything.
    """
    attempted_file = DATA_DIR / "eth15m_candles_attempted.txt"
    cached, attempted = pd.DataFrame(), set()
    if CANDLES_CACHE.exists() and not force:
        cached = pd.read_csv(CANDLES_CACHE)
        if attempted_file.exists():
            attempted = set(attempted_file.read_text().split())
    present = set(cached["ticker"].astype(str)) if not cached.empty else set()
    todo = markets[~markets["ticker"].astype(str).isin(present | attempted)].reset_index(drop=True)
    if todo.empty:
        print(f"[CACHE] Loaded {len(cached):,} Kalshi candles from {CANDLES_CACHE}")
        return cached

    rows = []
    total = len(todo)
    print(f"[KALSHI] Downloading minute candles for {total:,} markets ({len(markets) - total:,} already cached)...")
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
    attempted_file.write_text("\n".join(sorted(attempted | present | set(todo["ticker"].astype(str)))))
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
        f"{len(spot):,} ETH spot candles..."
    )
    aligned_quotes = pd.merge_asof(
        quotes,
        spot,
        on="timestamp",
        direction="backward",
        tolerance=90,
    )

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
                # Spot price and trailing volatility were aligned globally above.
                aligned = market_quotes.dropna(
                    subset=["eth_price", "avg_abs_1m_move"]
                ).copy()

                if aligned.empty:
                    no_signal.append({
                        "ticker": ticker,
                        "reason": "Missing ETH price or 90-day volatility history",
                    })
                else:
                    # Only consider the entry window; use the first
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
                        aligned["distance"] = (
                            aligned["eth_price"] - float(market["target"])
                        ).abs()
                        aligned["threshold"] = (
                            aligned["avg_abs_1m_move"] * MOVEMENT_MULTIPLIER *
                            (aligned["seconds_remaining"] / 60.0)
                        )
                        qualifying = aligned[
                            aligned["distance"] > aligned["threshold"]
                        ]

                        if qualifying.empty:
                            no_signal.append({
                                "ticker": ticker,
                                "reason": "Distance never exceeded volatility threshold",
                            })
                        else:
                            signal = qualifying.iloc[0]
                            direction = (
                                "yes" if signal["eth_price"] > float(market["target"])
                                else "no"
                            )

                            # Kalshi candle fields are YES bid/ask.
                            # NO ask is the complement of YES bid.
                            if direction == "yes":
                                entry = float(signal["yes_ask"])
                            else:
                                entry = (
                                    1.0 - float(signal["yes_bid"])
                                    if np.isfinite(signal["yes_bid"]) else np.nan
                                )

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

                                    # Keep the original fee-aware sizing rule.
                                    while contracts > 0:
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
                                            (payout / (cost + fee))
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
                                            "eth_price": float(signal["eth_price"]),
                                            "target_price": float(market["target"]),
                                            "distance": float(signal["distance"]),
                                            "average_1m_move": float(signal["avg_abs_1m_move"]),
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
    print("ETH 15-MINUTE KALSHI BACKTEST RESULTS")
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
    print(f"Total contract cost:             ${total_cost:,.2f}")
    print(f"Total estimated fees:            ${total_fees:,.2f}")
    print(f"Total payouts:                   ${gross_payout:,.2f}")
    print(f"Maximum portfolio drawdown:      {max_drawdown:.2f}%")
    print(f"YES trades / wins:                {(trades['direction'] == 'YES').sum():,} / {wins[wins['direction'] == 'YES'].shape[0]:,}")
    print(f"NO trades / wins:                 {(trades['direction'] == 'NO').sum():,} / {wins[wins['direction'] == 'NO'].shape[0]:,}")

    daily = trades.copy()
    daily["date"] = pd.to_datetime(daily["entry_time_utc"], utc=True).dt.date.astype(str)
    daily_summary = daily.groupby("date").agg(
        trades=("ticker", "count"),
        wins=("won", "sum"),
        net_pnl=("net_pnl", "sum"),
    ).reset_index()
    daily_summary["win_rate_pct"] = daily_summary["wins"] / daily_summary["trades"] * 100
    save_csv(daily_summary, DATA_DIR / "eth_daily_performance.csv")

    print("\nFiles saved:")
    print(f"  {DATA_DIR / 'eth_all_trades.csv'}")
    print(f"  {DATA_DIR / 'eth_winners.csv'}")
    print(f"  {DATA_DIR / 'eth_losers.csv'}")
    print(f"  {DATA_DIR / 'eth_no_signal.csv'}")
    print(f"  {DATA_DIR / 'eth_daily_performance.csv'}")
    print(f"  {DATA_DIR / 'eth_backtest_summary.txt'}")

    summary = [
        "ETH 15-minute Kalshi backtest",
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
        f"Fee estimate uses rate {TAKER_FEE_RATE:.4f}; verify current KXETH15M fee schedule.",
        "Spot feed is Coinbase ETH-USD, while Kalshi settlement uses CF Benchmarks ETH index.",
    ]
    (DATA_DIR / "eth_backtest_summary.txt").write_text("\n".join(summary), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Backtest the BTC15M-style strategy on Kalshi ETH 15-minute markets.")
    parser.add_argument("--days", type=int, default=90, help="Historical market period to test (default: 90)")
    parser.add_argument("--equity", type=float, default=STARTING_EQUITY, help="Starting portfolio value (default: 1000)")
    parser.add_argument("--force-download", action="store_true", help="Redownload data instead of using CSV caches")
    args = parser.parse_args()

    print("\nETH 15M BACKTEST — NO ORDERS WILL BE PLACED")
    print(f"Market sample: {args.days} days | Volatility lookback: {LOOKBACK_DAYS} days")
    print(f"Entry window: <= {MAX_ENTRY_REMAINING_MINUTES:g} minutes remaining")
    print(f"Position size: {TRADE_PCT:.1%} of equity | Daily stop: {DAILY_DRAWDOWN_STOP_PCT:.1%} | "
          f"Threshold x{MOVEMENT_MULTIPLIER} | Max price {MAX_ENTRY_PRICE:.2f} | Fee rate {TAKER_FEE_RATE}")
    print(f"Starting equity: ${args.equity:,.2f}\n")

    spot_raw = download_coinbase_history(args.days + LOOKBACK_DAYS, force=args.force_download)
    spot = add_trailing_volatility(spot_raw)

    markets = fetch_markets(args.days, force=args.force_download)
    kalshi_candles = fetch_all_kalshi_candles(markets, force=args.force_download)

    trades, no_signal = run_backtest(markets, kalshi_candles, spot, args.equity, args.days)

    DATA_DIR.mkdir(exist_ok=True)
    if trades.empty:
        save_csv(trades, DATA_DIR / "eth_all_trades.csv")
        save_csv(trades, DATA_DIR / "eth_winners.csv")
        save_csv(trades, DATA_DIR / "eth_losers.csv")
    else:
        save_csv(trades, DATA_DIR / "eth_all_trades.csv")
        save_csv(trades[trades["won"]], DATA_DIR / "eth_winners.csv")
        save_csv(trades[~trades["won"]], DATA_DIR / "eth_losers.csv")
    save_csv(no_signal, DATA_DIR / "eth_no_signal.csv")
    print_report(trades, no_signal, args.equity)


if __name__ == "__main__":
    main()
