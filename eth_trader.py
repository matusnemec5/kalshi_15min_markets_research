"""\
ETH 15-minute Kalshi (KXETH15M) execution bot using a 90-day average-movement threshold rule.
Same code and safety rules as the BTC bot; ETH market series, ETH-USD price feed, 6-minute window.

Runs on Kalshi DEMO by default. REAL-MONEY trading requires ALL of:
  1. KALSHI_ENV=production
  2. ENABLE_LIVE_TRADING=true
  3. ENABLE_ORDER_SUBMISSION=true            (otherwise it only logs what it would do)
  4. Production API key + private key        (demo keys do not work in production)
  5. Typing the confirmation phrase at startup, or setting
     LIVE_CONFIRMATION=I-ACCEPT-REAL-MONEY-RISK in .env for unattended runs.

Rule: buy the side ETH is on when |ETH - target| > 90-day avg 1-min move x minutes left,
with less than MAX_TRADE_MINUTES (default 6) left and entry price within MIN/MAX_ENTRY_PRICE.

Risk controls (all configurable in .env):
- Per-trade budget: lower of 2% of equity and MAX_TRADE_USD.
- Aggregate open exposure: lower of MAX_TOTAL_OPEN_EXPOSURE_USD and 4% of equity.
- Daily drawdown stop: 5% of the day's starting equity.
- Lifetime loss stop: stops for good once equity is MAX_TOTAL_LOSS_USD below the
  equity recorded the first time the bot ran in this environment.
- Orders are IMMEDIATE-OR-CANCEL by default: they fill against what is on the book
  now (up to MAX_ENTRY_PRICE) and never rest. In the demo data, resting orders that
  filled later at the 0.95 cap lost money. ORDER_TIME_IN_FORCE=gtc restores the old
  resting behaviour.
- No automatic POST retries.

This is an experimental execution build, not evidence of profitability.

Install:
    pip install requests websocket-client cryptography python-dotenv

Configure a .env file beside this script. Never share your private key.
"""

import sys

# Print immediately even when run from an IDE button or a pipe (otherwise output can be
# held in a buffer for minutes and the bot looks frozen).
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass
print("[STARTING] ETH 15M bot is loading...", flush=True)

import base64
import csv
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests
import websocket
from dotenv import load_dotenv
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, ed25519


# ============================================================
# CONFIG
# ============================================================

# Settings file: ".env" next to the script by default. Pick another with
#   python eth_trader.py --env .env_real
_env_name = ".env"
for _i, _arg in enumerate(sys.argv[1:], start=1):
    if _arg.startswith("--env="):
        _env_name = _arg.split("=", 1)[1]
    elif _arg == "--env" and _i + 1 < len(sys.argv):
        _env_name = sys.argv[_i + 1]
_ENV_PATH = Path(_env_name)
if not _ENV_PATH.is_absolute():
    _ENV_PATH = Path(__file__).resolve().parent / _ENV_PATH
if _ENV_PATH.exists():
    # override=True: values in this file win over anything already set in the shell.
    load_dotenv(_ENV_PATH, override=True)
    print(f"[CONFIG] Loaded settings from {_ENV_PATH}")
elif _env_name != ".env":
    raise SystemExit(f"[CONFIG] Settings file not found: {_ENV_PATH}")
else:
    print(f"[CONFIG] WARNING: no .env file found next to the script ({_ENV_PATH}). "
          "Rename env.example to .env and fill it in, or use --env <file>. Using defaults (DEMO).")

KALSHI_ENV = os.getenv("KALSHI_ENV", "demo").strip().lower()
if KALSHI_ENV not in {"demo", "production"}:
    raise ValueError("KALSHI_ENV must be 'demo' or 'production'")

DEMO_BASE_URL = "https://external-api.demo.kalshi.co/trade-api/v2"
PRODUCTION_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
BASE_URL = PRODUCTION_BASE_URL if KALSHI_ENV == "production" else DEMO_BASE_URL
IS_PRODUCTION = KALSHI_ENV == "production"
LIVE_CONFIRMATION_PHRASE = "I-ACCEPT-REAL-MONEY-RISK"

SERIES_TICKER = "KXETH15M"
SPOT_PRODUCT = "ETH-USD"
COINBASE_WS_URL = "wss://advanced-trade-ws.coinbase.com"
COINBASE_CANDLES_URL = f"https://api.exchange.coinbase.com/products/{SPOT_PRODUCT}/candles"

API_KEY_ID = os.getenv("KALSHI_API_KEY_ID", "").strip()
PRIVATE_KEY_PATH = os.getenv("KALSHI_PRIVATE_KEY_PATH", "kalshi_private_key.pem").strip()
ENABLE_LIVE_TRADING = os.getenv("ENABLE_LIVE_TRADING", "false").strip().lower() == "true"
# ENABLE_ORDER_SUBMISSION is the new name; the old demo-only name is still accepted.
ENABLE_ORDER_SUBMISSION = (
    os.getenv("ENABLE_ORDER_SUBMISSION", os.getenv("ENABLE_DEMO_ORDER_SUBMISSION", "false"))
    .strip().lower() == "true"
)
LIVE_CONFIRMATION = os.getenv("LIVE_CONFIRMATION", "").strip()


def env_float(name, default):
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw)

TRADE_PCT = env_float("TRADE_PCT", 0.02)
MAX_TRADE_USD = env_float("MAX_TRADE_USD", 10.00 if IS_PRODUCTION else 1e9)
MAX_TOTAL_OPEN_EXPOSURE_PCT = env_float("MAX_TOTAL_OPEN_EXPOSURE_PCT", 0.04)
MAX_TOTAL_OPEN_EXPOSURE_USD = env_float("MAX_TOTAL_OPEN_EXPOSURE_USD", 20.00 if IS_PRODUCTION else 40.00)
MAX_DAILY_DRAWDOWN_PCT = env_float("MAX_DAILY_DRAWDOWN_PCT", 0.05)
MAX_TOTAL_LOSS_USD = env_float("MAX_TOTAL_LOSS_USD", 50.00 if IS_PRODUCTION else 1e9)
MOVEMENT_MULTIPLIER = 1
LOOKBACK_DAYS = 90
MIN_TIME_REMAINING_SECONDS = 30
# ETH backtest used a 6-minute window. Change with MAX_TRADE_MINUTES in .env.
MAX_TRADE_TIME_REMAINING_SECONDS = env_float("MAX_TRADE_MINUTES", 6.0) * 60  # strictly less than this
MAX_SPOT_PRICE_AGE_SECONDS = 5
MARKET_REFRESH_SECONDS = 8
ACCOUNT_REFRESH_SECONDS = 30
MIN_MARKET_DURATION_SECONDS = 12 * 60
MAX_MARKET_DURATION_SECONDS = 18 * 60
MAX_MARKET_FUTURE_OPEN_SECONDS = 5
LOOP_SECONDS = 1

# Expire resting GTC orders 2 seconds before the 15-minute market closes.
# Poll every active GTC order once per second for fills/status changes.
GTC_EXPIRY_BUFFER_SECONDS = 2
ORDER_MONITOR_SECONDS = 1

# Avoid paying almost the full $1 payout. Adjust only after reviewing execution data.
MIN_ENTRY_PRICE = env_float("MIN_ENTRY_PRICE", 0.05)
MAX_ENTRY_PRICE = env_float("MAX_ENTRY_PRICE", 0.95)

# "ioc" = immediate-or-cancel (default): take what is on the book now, never rest.
# "gtc" = old behaviour: rest the unfilled remainder until 2s before close.
ORDER_TIME_IN_FORCE = os.getenv("ORDER_TIME_IN_FORCE", "ioc").strip().lower()
if ORDER_TIME_IN_FORCE not in {"ioc", "gtc"}:
    raise ValueError("ORDER_TIME_IN_FORCE must be 'ioc' or 'gtc'")

# Reserve 3 cents per contract for fees when sizing. Actual fees are read from fills.
FEE_RESERVE_PER_CONTRACT = 0.03
CASH_RESERVE_PCT = 0.02

DATA_DIR = Path("eth15m_live_data")
DATA_DIR.mkdir(exist_ok=True)
HISTORY_FILE = DATA_DIR / "eth_90day_history.csv"
STATE_FILE = DATA_DIR / f"bot_state_{KALSHI_ENV}.json"
TRADES_FILE = DATA_DIR / f"{KALSHI_ENV}_trade_log.csv"
SETTLED_FILE = DATA_DIR / f"{KALSHI_ENV}_settled_trades.csv"

REQUEST_TIMEOUT = 15
COINBASE_REQUEST_DELAY = 0.25
COINBASE_CHUNK_CANDLES = 299


# ============================================================
# GLOBAL STATE
# ============================================================

session = requests.Session()
session.headers.update({"User-Agent": "ETH15M-Strategy-Trader/1.0", "Accept": "application/json"})

lock = threading.Lock()
running = True
spot_price = None
spot_price_ts = None
open_markets = []
last_market_refresh = 0.0
avg_1m_move = None
private_key = None


# ============================================================
# GENERAL HELPERS
# ============================================================

def now_ts():
    return time.time()


def iso_utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def parse_ts(value):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return float(value)
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def as_float(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def fmt_dollars(value):
    return f"{value:.4f}"


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"seen_tickers": [], "daily_date": None, "daily_start_equity": None, "open_bot_orders": []}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def init_trade_log():
    if not TRADES_FILE.exists():
        with TRADES_FILE.open("w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow([
                "timestamp", "environment", "market_ticker", "signal", "spot_price",
                "target_price", "distance", "average_1m_move", "threshold",
                "time_remaining_seconds", "portfolio_value", "trade_budget",
                "entry_price", "contracts_requested", "order_id", "contracts_filled",
                "average_fill_price", "fees_paid", "estimated_total_cost", "status"
            ])


def log_trade(row):
    init_trade_log()
    with TRADES_FILE.open("a", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerow(row)


def log_settled_trade(row):
    if not SETTLED_FILE.exists():
        with SETTLED_FILE.open("w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow([
                "settled_time", "market_ticker", "order_id", "direction",
                "market_result", "contracts_filled", "contract_cost",
                "fees_paid", "payout", "net_pnl", "outcome"
            ])
    with SETTLED_FILE.open("a", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerow(row)


# ============================================================
# KALSHI AUTHENTICATION (RSA-PSS OR ED25519)
# ============================================================

def load_kalshi_private_key():
    path = Path(PRIVATE_KEY_PATH)
    if not path.exists():
        raise FileNotFoundError(
            f"Private key file not found: {path.resolve()}\n"
            "Set KALSHI_PRIVATE_KEY_PATH in .env. Do not paste the key into chat."
        )
    with path.open("rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


def sign_message(message: str) -> str:
    raw = message.encode("utf-8")
    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        signature = private_key.sign(raw)
    else:
        signature = private_key.sign(
            raw,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
    return base64.b64encode(signature).decode("ascii")


def print_auth_diagnostics(response):
    """Explain a 401 without revealing secrets: which key/file was used, key type, clock offset."""
    from email.utils import parsedate_to_datetime
    print("\n" + "-" * 72)
    print("[AUTH DIAGNOSTICS] Kalshi rejected the request signature.")
    print(f"  Environment / URL : {KALSHI_ENV} | {BASE_URL}")
    masked = (API_KEY_ID[:4] + "..." + API_KEY_ID[-4:]) if len(API_KEY_ID) > 8 else "(too short?)"
    print(f"  API key ID        : {masked} ({len(API_KEY_ID)} characters)")
    key_path = Path(PRIVATE_KEY_PATH).resolve()
    print(f"  Private key file  : {key_path}")
    try:
        mtime = datetime.fromtimestamp(key_path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        print(f"  Key file saved    : {mtime}  (should be when you created the PRODUCTION key)")
    except OSError:
        pass
    print(f"  Key type          : {type(private_key).__name__}")
    try:
        server = parsedate_to_datetime(response.headers.get("Date")).timestamp()
        offset = time.time() - server
        flag = "  <-- your PC clock is off; sync it in Windows Settings > Time" if abs(offset) > 5 else " (ok)"
        print(f"  PC clock vs Kalshi: {offset:+.1f} s{flag}")
    except Exception:
        pass
    print("  Most common cause: the key ID and the .pem file are not the same pair,")
    print("  e.g. a production key ID with the demo .pem (or the reverse).")
    print("-" * 72 + "\n")


def kalshi_request(method, endpoint, params=None, payload=None, authenticated=True):
    url = BASE_URL + endpoint
    headers = {"Content-Type": "application/json"}

    if authenticated:
        if not API_KEY_ID or private_key is None:
            raise RuntimeError("Kalshi API key ID/private key is not configured")
        timestamp_ms = str(int(time.time() * 1000))
        # Sign the path including /trade-api/v2, excluding query parameters.
        path = "/trade-api/v2" + endpoint.split("?", 1)[0]
        signature = sign_message(timestamp_ms + method.upper() + path)
        headers.update({
            "KALSHI-ACCESS-KEY": API_KEY_ID,
            "KALSHI-ACCESS-TIMESTAMP": timestamp_ms,
            "KALSHI-ACCESS-SIGNATURE": signature,
        })

    response = session.request(
        method=method.upper(),
        url=url,
        params=params,
        json=payload,
        headers=headers,
        timeout=REQUEST_TIMEOUT,
    )

    if not response.ok:
        if response.status_code == 401 and authenticated:
            print_auth_diagnostics(response)
        raise RuntimeError(f"Kalshi {method} {endpoint} failed: HTTP {response.status_code} {response.text[:800]}")
    return response.json() if response.text else {}


# ============================================================
# 90-DAY HISTORICAL ETH AVERAGE ABSOLUTE 1-MINUTE MOVE
# ============================================================

def load_history_cache():
    if not HISTORY_FILE.exists():
        return None
    try:
        rows = []
        with HISTORY_FILE.open("r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                rows.append((int(row["timestamp"]), float(row["close_price"])))
        if len(rows) < 1000:
            return None
        now = int(time.time())
        if rows[0][0] > now - LOOKBACK_DAYS * 86400 - 7200:
            return None
        if rows[-1][0] < now - 3 * 3600:
            return None
        return sorted(dict(rows).items())
    except Exception:
        return None


def fetch_coinbase_history():
    end_ts = int(time.time())
    start_ts = end_ts - LOOKBACK_DAYS * 86400 - 120
    chunk_seconds = (COINBASE_CHUNK_CANDLES - 1) * 60
    candles = {}
    cursor = start_ts
    chunk_no = 0

    print(f"[HISTORY] Downloading 90 days of Coinbase {SPOT_PRODUCT} 1-minute candles...")
    while cursor < end_ts:
        chunk_end = min(cursor + chunk_seconds, end_ts)
        params = {
            "granularity": 60,
            "start": iso_utc(cursor),
            "end": iso_utc(chunk_end),
        }
        response = session.get(COINBASE_CANDLES_URL, params=params, timeout=REQUEST_TIMEOUT)
        if response.status_code == 429:
            time.sleep(3)
            continue
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, list):
            raise RuntimeError(f"Unexpected Coinbase candle response: {data}")
        for candle in data:
            if len(candle) >= 5:
                candles[int(candle[0])] = float(candle[4])
        chunk_no += 1
        if chunk_no % 30 == 0:
            print(f"[HISTORY] {chunk_no} chunks | {len(candles):,} candles")
        cursor = chunk_end + 60
        time.sleep(COINBASE_REQUEST_DELAY)

    ordered = sorted(candles.items())
    if len(ordered) < LOOKBACK_DAYS * 24 * 60 * 0.80:
        raise RuntimeError(f"Insufficient Coinbase history: only {len(ordered):,} candles")

    with HISTORY_FILE.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["timestamp", "close_price"])
        writer.writerows(ordered)
    return ordered


def calculate_average_move(candles):
    cutoff = int(time.time()) - LOOKBACK_DAYS * 86400
    # Exclude the currently forming Coinbase candle; only completed
    # one-minute closes are valid observations for this benchmark.
    completed_before = (int(time.time()) // 60) * 60
    relevant = [
        (t, p) for t, p in candles
        if cutoff - 60 <= t < completed_before
    ]
    moves = []
    for i in range(1, len(relevant)):
        t0, p0 = relevant[i - 1]
        t1, p1 = relevant[i]
        if t1 - t0 == 60 and t1 >= cutoff:
            moves.append(abs(p1 - p0))
    if len(moves) < LOOKBACK_DAYS * 24 * 60 * 0.80:
        raise RuntimeError(f"Not enough valid 1-minute changes: {len(moves):,}")
    average = sum(moves) / len(moves)
    print("\n[HISTORY] 90-day movement benchmark ready")
    print(f"[HISTORY] Valid 1-minute changes: {len(moves):,}")
    print(f"[HISTORY] Average absolute 1-minute move: ${average:,.4f}")
    print(f"[HISTORY] Threshold per minute remaining (x{MOVEMENT_MULTIPLIER}): ${average * MOVEMENT_MULTIPLIER:,.4f}\n")
    return average


# ============================================================
# COINBASE REAL-TIME ETH PRICE FEED
# ============================================================

def on_coinbase_open(ws):
    print("[COINBASE] WebSocket connected")
    ws.send(json.dumps({
        "type": "subscribe",
        "product_ids": [SPOT_PRODUCT],
        "channel": "market_trades",
    }))


def on_coinbase_message(ws, message):
    global spot_price, spot_price_ts
    try:
        data = json.loads(message)
        if data.get("channel") != "market_trades":
            return
        for event in data.get("events", []):
            for trade in event.get("trades", []):
                price = float(trade["price"])
                trade_ts = parse_ts(trade.get("time")) or time.time()
                with lock:
                    spot_price = price
                    spot_price_ts = trade_ts
    except Exception as exc:
        print(f"[COINBASE MESSAGE ERROR] {exc}")


def coinbase_feed_loop():
    while running:
        try:
            ws = websocket.WebSocketApp(
                COINBASE_WS_URL,
                on_open=on_coinbase_open,
                on_message=on_coinbase_message,
                on_error=lambda ws, err: print(f"[COINBASE ERROR] {err}"),
                on_close=lambda ws, code, msg: print("[COINBASE] WebSocket closed"),
            )
            ws.run_forever(ping_interval=20, ping_timeout=10)
        except Exception as exc:
            print(f"[COINBASE CONNECTION ERROR] {exc}")
        if running:
            print("[COINBASE] Reconnecting in 5 seconds...")
            time.sleep(5)


# ============================================================
# MARKET DISCOVERY AND FIELD EXTRACTION
# ============================================================

def get_open_markets():
    """Fetch KXETH15M markets, then locally reject stale/invalid windows.

    Kalshi's list endpoint can occasionally return stale records with an
    'open' status in Demo. A market is considered current only when its
    open_time/close_time bracket the current UTC time and its window is
    approximately 15 minutes long.
    """
    markets = []
    cursor = None
    while True:
        params = {"series_ticker": SERIES_TICKER, "status": "open", "limit": 100}
        if cursor:
            params["cursor"] = cursor
        data = kalshi_request("GET", "/markets", params=params, authenticated=False)
        page = data.get("markets", [])
        markets.extend(page)
        cursor = data.get("cursor")
        if not cursor or not page:
            break

    now = time.time()
    valid = []
    rejected = 0
    for market in markets:
        ticker = str(market.get("ticker", ""))
        status = str(market.get("status", "")).lower()
        open_ts = market_open(market)
        close_ts = market_close(market)

        if not ticker.startswith(SERIES_TICKER + "-"):
            rejected += 1
            continue
        if status not in {"open", "active"}:
            rejected += 1
            continue
        if open_ts is None or close_ts is None:
            rejected += 1
            continue
        duration = close_ts - open_ts
        if not (MIN_MARKET_DURATION_SECONDS <= duration <= MAX_MARKET_DURATION_SECONDS):
            rejected += 1
            continue
        if open_ts > now + MAX_MARKET_FUTURE_OPEN_SECONDS:
            rejected += 1
            continue
        if close_ts <= now + MIN_TIME_REMAINING_SECONDS:
            rejected += 1
            continue

        valid.append(market)

    if rejected:
        print(f"[KALSHI] Filtered {rejected} stale, unopened, expired, or malformed market records")
    return valid


def refresh_markets():
    global open_markets, last_market_refresh
    try:
        markets = get_open_markets()
        open_markets = markets
        last_market_refresh = time.time()
        print(f"[KALSHI] {len(markets)} current valid {SERIES_TICKER} markets")
    except Exception as exc:
        print(f"[KALSHI MARKET ERROR] {exc}")


def market_open(market):
    for field in ("open_time", "created_time"):
        value = parse_ts(market.get(field))
        if value is not None:
            return value
    return None


def market_target(market):
    """Return the opening target/strike, without guessing from unrelated text."""
    for field in (
        "floor_strike",
        "floor_strike_dollars",
        "strike_price",
        "custom_strike",
    ):
        raw = market.get(field)
        value = as_float(raw)
        if value is not None:
            return value
        if isinstance(raw, str):
            matches = re.findall(r"(?<!\w)([0-9]{2,}(?:,[0-9]{3})*(?:\.[0-9]+)?)", raw)
            if matches:
                try:
                    return float(matches[-1].replace(",", ""))
                except ValueError:
                    pass

    text_fields = ("yes_sub_title", "subtitle", "title", "no_sub_title")
    texts = [str(market.get(k, "")) for k in text_fields if market.get(k)]
    for text in texts:
        labelled = re.search(
            r"(?:target(?:\s+price)?|strike(?:\s+price)?)\s*:?\s*\$?\s*([0-9,]+(?:\.[0-9]+)?)",
            text,
            flags=re.IGNORECASE,
        )
        if labelled:
            try:
                return float(labelled.group(1).replace(",", ""))
            except ValueError:
                pass

    for text in texts:
        matches = re.findall(r"\$\s*([0-9,]+(?:\.[0-9]+)?)", text)
        if matches:
            try:
                return float(matches[-1].replace(",", ""))
            except ValueError:
                pass
    return None


def market_close(market):
    for field in ("close_time", "expiration_time", "expected_expiration_time", "latest_expiration_time"):
        value = parse_ts(market.get(field))
        if value is not None:
            return value
    return None


def quote_value(market, dollars_field, legacy_field):
    value = as_float(market.get(dollars_field))
    if value is not None:
        return value
    value = as_float(market.get(legacy_field))
    if value is not None:
        return value / 100.0 if value > 1 else value
    return None


def get_market_detail(ticker):
    data = kalshi_request("GET", f"/markets/{ticker}", authenticated=False)
    return data.get("market", data)


# ============================================================
# ACCOUNT, POSITIONS, ORDERS AND RISK CONTROLS
# ============================================================

def get_account_balance():
    data = kalshi_request("GET", "/portfolio/balance")

    print("\n[EXCHANGE INDEX BALANCES]")
    breakdown = data.get("balance_breakdown", [])

    if breakdown:
        for index, item in enumerate(breakdown):
            print(f"Index {index}: {item}")
    else:
        print("No balance breakdown returned by API.")

    cash = as_float(data.get("balance_dollars"))
    if cash is None:
        cash = (as_float(data.get("balance")) or 0.0) / 100.0

    positions_value = (
        as_float(data.get("portfolio_value")) or 0.0
    ) / 100.0

    equity = cash + positions_value

    return {
        "cash": cash,
        "equity": equity,
        "raw": data
    }


def get_all_positions():
    rows = []
    cursor = None
    while True:
        params = {"limit": 1000, "count_filter": "position"}
        if cursor:
            params["cursor"] = cursor
        data = kalshi_request("GET", "/portfolio/positions", params=params)
        rows.extend(data.get("market_positions", []))
        cursor = data.get("cursor")
        if not cursor:
            break
    return rows


def get_resting_orders():
    rows = []
    cursor = None
    while True:
        params = {"status": "resting", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        data = kalshi_request("GET", "/portfolio/orders", params=params)
        rows.extend(data.get("orders", []))
        cursor = data.get("cursor")
        if not cursor:
            break
    return rows


def monitor_active_gtc_orders(state):
    """Poll tracked GTC orders and report partial fills without replacing orders.

    A partially filled GTC order remains active at Kalshi for its unfilled
    quantity. This monitor confirms that status and keeps a durable record.
    It deliberately never submits a replacement order, avoiding duplicate
    exposure if an API response is delayed or ambiguous.
    """
    active = list(state.get("active_gtc_orders", []))
    if not active:
        # Recover pending orders after a restart using saved accepted-order data.
        for saved in state.get("open_bot_orders", []):
            if (
                not saved.get("tracking_closed", False)
                and float(saved.get("remaining_count_reported", 0) or 0) > 0
            ):
                active.append({
                    "ticker": saved.get("ticker"),
                    "order_id": saved.get("order_id"),
                    "direction": saved.get("direction"),
                    "last_fill_count": saved.get("contracts_filled_reported", 0),
                    "last_remaining_count": saved.get("remaining_count_reported", 0),
                    "last_status": "unknown",
                })

    still_active = []
    for record in active:
        order_id = record.get("order_id")
        if not order_id:
            continue
        try:
            response = kalshi_request("GET", f"/portfolio/orders/{order_id}")
            order = response.get("order", response)
            status = str(order.get("status", "unknown")).lower()
            filled = (
                as_float(order.get("fill_count_fp"))
                if order.get("fill_count_fp") is not None
                else as_float(order.get("fill_count"))
            ) or 0.0
            remaining = (
                as_float(order.get("remaining_count_fp"))
                if order.get("remaining_count_fp") is not None
                else as_float(order.get("remaining_count"))
            ) or 0.0

            previous_filled = as_float(record.get("last_fill_count")) or 0.0
            previous_remaining = as_float(record.get("last_remaining_count"))
            previous_status = str(record.get("last_status", "unknown")).lower()

            changed = (
                abs(filled - previous_filled) >= 0.005
                or previous_remaining is None
                or abs(remaining - previous_remaining) >= 0.005
                or status != previous_status
            )
            if changed:
                print(
                    f"[GTC ORDER UPDATE] {record.get('ticker')} | "
                    f"order_id={order_id} | status={status} | "
                    f"filled={filled:.2f} | remaining={remaining:.2f}"
                )

            record["last_fill_count"] = filled
            record["last_remaining_count"] = remaining
            record["last_status"] = status

            # Keep the settlement-reconciliation record in sync with observed fills.
            for saved in state.get("open_bot_orders", []):
                if saved.get("order_id") == order_id:
                    saved["contracts_filled_reported"] = filled
                    saved["remaining_count_reported"] = remaining
                    saved["last_known_status"] = status
                    if status in {"canceled", "executed"} or remaining <= 0:
                        saved["tracking_closed"] = True
                    break

            if status == "resting" and remaining > 0:
                still_active.append(record)
            elif status in {"canceled", "executed"} or remaining <= 0:
                if remaining > 0:
                    print(
                        f"[GTC ORDER CLOSED] {order_id}: {remaining:.2f} contracts "
                        f"were not filled and are no longer resting."
                    )
                elif filled > 0:
                    print(
                        f"[GTC ORDER COMPLETE] {order_id}: all requested contracts "
                        f"have filled ({filled:.2f})."
                    )
            else:
                # Unknown status: retain and retry on the next monitoring cycle.
                still_active.append(record)

        except Exception as exc:
            print(f"[GTC MONITOR WARNING] {order_id}: {exc}")
            still_active.append(record)

    state["active_gtc_orders"] = still_active
    save_state(state)


def current_open_exposure(positions, resting_orders=None):
    """Count both filled positions and unfilled resting-order commitments."""
    # Count only this series, so a BTC bot running in the same account doesn't use up ETH's cap.
    positions = [p for p in positions if str(p.get("ticker", "")).startswith(SERIES_TICKER + "-")]
    resting_orders = [o for o in (resting_orders or []) if str(o.get("ticker", "")).startswith(SERIES_TICKER + "-")]
    total = 0.0
    for position in positions:
        exposure = as_float(position.get("market_exposure_dollars"))
        if exposure is not None:
            total += abs(exposure)

    for order in resting_orders or []:
        remaining = (
            as_float(order.get("remaining_count_fp"))
            or as_float(order.get("remaining_count"))
            or 0.0
        )
        if remaining <= 0:
            continue

        # Prefer outcome-side prices when returned by the API.
        outcome = str(order.get("outcome_side", "")).lower()
        yes_price = as_float(order.get("yes_price_dollars"))
        no_price = as_float(order.get("no_price_dollars"))
        if outcome == "yes" and yes_price is not None:
            unit_price = yes_price
        elif outcome == "no" and no_price is not None:
            unit_price = no_price
        else:
            # V2 book-side price is expressed on the YES book. An ask is
            # economically a NO buy, so its NO cost is 1 - YES-book price.
            raw_price = as_float(order.get("price"))
            if raw_price is None:
                raw_price = yes_price if yes_price is not None else no_price
            book_side = str(order.get("book_side", order.get("side", "bid"))).lower()
            if raw_price is None:
                # If an order's price cannot be parsed, reserve the worst-case
                # $1 per remaining contract rather than undercount exposure.
                unit_price = 1.0
            else:
                unit_price = raw_price if book_side == "bid" else 1.0 - raw_price
        total += remaining * max(0.0, min(1.0, unit_price))
    return total


def lifetime_loss_ok(state, equity):
    """Stop for good once equity falls MAX_TOTAL_LOSS_USD below the first recorded equity.

    Deposits or withdrawals change equity too; reset by deleting
    'lifetime_start_equity' from the state file after moving money.
    """
    if state.get("lifetime_start_equity") is None:
        state["lifetime_start_equity"] = equity
        save_state(state)
    start = float(state["lifetime_start_equity"])
    return equity > start - MAX_TOTAL_LOSS_USD, start


def update_daily_baseline(state, equity):
    today = datetime.now(timezone.utc).date().isoformat()
    if state.get("daily_date") != today or state.get("daily_start_equity") is None:
        state["daily_date"] = today
        state["daily_start_equity"] = equity
        save_state(state)
    start_equity = float(state["daily_start_equity"])
    if start_equity > 0 and equity <= start_equity * (1 - MAX_DAILY_DRAWDOWN_PCT):
        return False, start_equity
    return True, start_equity


# ============================================================
# SIGNAL, SIZING AND ORDER SUBMISSION
# ============================================================


def evaluate_signal(market, current_price, current_price_ts):
    ticker = market.get("ticker", "UNKNOWN")

    if not hasattr(evaluate_signal, "_last_print"):
        evaluate_signal._last_print = {}

    def diagnostic(message):
        # Throttle repeated messages by diagnostic type, not by ticker.
        # Previously one ETH snapshot suppressed every other diagnostic for
        # the same ticker for 8 seconds, hiding the actual rejection reason.
        now = time.time()
        if message.startswith("ETH=$"):
            diagnostic_key = "snapshot"
        else:
            normalized = re.sub(r"\$?[0-9][0-9,]*(?:\.[0-9]+)?", "<number>", message)
            diagnostic_key = normalized[:160]

        last = evaluate_signal._last_print.get((ticker, diagnostic_key), 0)
        if now - last >= 8:
            print(f"[DIAGNOSTIC] {ticker}: {message}")
            evaluate_signal._last_print[(ticker, diagnostic_key)] = now

    if current_price is None or current_price_ts is None:
        diagnostic("Waiting for ETH price")
        return None

    age = time.time() - current_price_ts
    if age > MAX_SPOT_PRICE_AGE_SECONDS or age < -2:
        diagnostic(f"ETH feed stale/invalid: {age:.1f}s old")
        return None

    open_ts = market_open(market)
    close_ts = market_close(market)
    now = time.time()
    if open_ts is None or close_ts is None:
        diagnostic("Missing open_time or close_time")
        return None
    if open_ts > now + MAX_MARKET_FUTURE_OPEN_SECONDS:
        diagnostic("Market has not opened yet")
        return None
    if close_ts <= now + MIN_TIME_REMAINING_SECONDS:
        diagnostic(f"Expired or too close to close: {close_ts - now:.1f}s")
        return None
    if not (MIN_MARKET_DURATION_SECONDS <= close_ts - open_ts <= MAX_MARKET_DURATION_SECONDS):
        diagnostic("Market duration is not a 15-minute window")
        return None

    target = market_target(market)
    detail = None
    if target is None:
        detail = get_market_detail(ticker)
        target = market_target(detail)
        if target is None:
            diagnostic("No structured or labelled target price in market data")
            return None

    remaining = close_ts - now
    if remaining >= MAX_TRADE_TIME_REMAINING_SECONDS:
        diagnostic(
            f"TIME FILTER: {remaining / 60.0:.2f} minutes remain; "
            f"entries require less than {MAX_TRADE_TIME_REMAINING_SECONDS / 60:.0f} minutes"
        )
        return None
    threshold = avg_1m_move * MOVEMENT_MULTIPLIER * (remaining / 60.0)
    distance = abs(current_price - target)

    diagnostic(
        f"ETH=${current_price:,.2f} | Target=${target:,.2f} | "
        f"Distance=${distance:,.2f} | Threshold=${threshold:,.2f} | "
        f"Remaining={remaining:.0f}s"
    )

    if distance <= threshold:
        diagnostic(
            f"NO SIGNAL: distance ${distance:,.2f} "
            f"is below threshold ${threshold:,.2f}"
        )
        return None

    diagnostic(
        f"DISTANCE CONDITION PASSED: ${distance:,.2f} > ${threshold:,.2f}; "
        "checking refreshed market data and executable quotes"
    )

    if detail is None:
        detail = get_market_detail(ticker)

    status = str(detail.get("status", market.get("status", ""))).lower()
    if status not in {"active", "open"}:
        diagnostic(f"Market status is {status or 'missing'}")
        return None

    fresh_open = market_open(detail) or open_ts
    fresh_close = market_close(detail)
    if fresh_close is None:
        diagnostic("Full market response has no close time")
        return None
    if fresh_open > time.time() + MAX_MARKET_FUTURE_OPEN_SECONDS:
        diagnostic("Market is not open yet after refresh")
        return None
    remaining = fresh_close - time.time()
    if remaining <= MIN_TIME_REMAINING_SECONDS:
        diagnostic(f"Market expired during refresh: {remaining:.1f}s")
        return None
    if remaining >= MAX_TRADE_TIME_REMAINING_SECONDS:
        diagnostic(
            f"TIME FILTER AFTER REFRESH: {remaining / 60.0:.2f} minutes remain; "
            f"entries require less than {MAX_TRADE_TIME_REMAINING_SECONDS / 60:.0f} minutes"
        )
        return None
    if not (MIN_MARKET_DURATION_SECONDS <= fresh_close - fresh_open <= MAX_MARKET_DURATION_SECONDS):
        diagnostic("Refreshed market duration is not 15 minutes")
        return None

    fresh_target = market_target(detail)
    if fresh_target is None:
        diagnostic("Full market response has no valid target")
        return None
    target = fresh_target

    threshold = avg_1m_move * MOVEMENT_MULTIPLIER * (remaining / 60.0)
    distance = abs(current_price - target)
    if distance <= threshold:
        diagnostic(
            f"REJECTED AFTER REFRESH: distance ${distance:,.2f} "
            f"<= refreshed threshold ${threshold:,.2f}"
        )
        return None

    diagnostic(
        f"REFRESHED DISTANCE CONDITION PASSED: ${distance:,.2f} > "
        f"${threshold:,.2f}; selecting {('YES' if current_price > target else 'NO')}"
    )

    direction = "YES" if current_price > target else "NO"

    yes_bid = quote_value(detail, "yes_bid_dollars", "yes_bid")
    yes_ask = quote_value(detail, "yes_ask_dollars", "yes_ask")
    no_bid = quote_value(detail, "no_bid_dollars", "no_bid")
    no_ask = quote_value(detail, "no_ask_dollars", "no_ask")

    if direction == "YES":
        entry_price = yes_ask
        if entry_price is None:
            diagnostic("No executable YES ask available")
            return None
        order_side = "yes"
        order_price = entry_price
    else:
        entry_price = no_ask
        if entry_price is None:
            diagnostic("No executable NO ask available")
            return None
        order_side = "no"
        order_price = entry_price

    if not (0.0 < entry_price < 1.0):
        diagnostic(f"Invalid market-snapshot {direction} ask: {entry_price}")
        return None

    # Market-detail quotes can lag the actual book. Treat this as informational;
    # the executable price and the hard price cap are determined from the fresh
    # order book immediately before an order is submitted.
    diagnostic(
        f"MARKET SNAPSHOT QUOTE: {direction} ask ${entry_price:.4f}; "
        f"final price will be determined from the live order book"
    )

    yes_size = as_float(detail.get("yes_ask_size_fp"))
    no_size = as_float(detail.get("no_ask_size_fp"))
    displayed_size = yes_size if direction == "YES" else no_size

    diagnostic(
        f"SIGNAL QUALIFIED: BUY {direction} at ask ${entry_price:.4f} "
        f"(displayed size={displayed_size if displayed_size is not None else 'unknown'})"
    )

    return {
        "ticker": ticker,
        "direction": direction,
        "target": target,
        "spot_price": current_price,
        "distance": distance,
        "remaining": remaining,
        "threshold": threshold,
        "entry_price": entry_price,
        "order_side": order_side,
        "order_price": order_price,
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "no_bid": no_bid,
        "no_ask": no_ask,
        "displayed_ask_size": displayed_size,
        "market_open_time": fresh_open,
        "market_close_time": fresh_close,
    }


def size_order(signal, account, positions, resting_orders=None):
    """Size each demo order at 2% of equity, subject to cash and aggregate exposure limits."""
    equity = account["equity"]
    cash = account["cash"]
    if equity <= 0 or cash <= 0:
        return None

    per_trade_cap = min(equity * TRADE_PCT, MAX_TRADE_USD)
    aggregate_cap = min(MAX_TOTAL_OPEN_EXPOSURE_USD, equity * MAX_TOTAL_OPEN_EXPOSURE_PCT)
    open_exposure = current_open_exposure(positions, resting_orders)
    aggregate_room = max(0.0, aggregate_cap - open_exposure)
    cash_available = max(0.0, cash * (1 - CASH_RESERVE_PCT))
    budget = min(per_trade_cap, aggregate_room, cash_available)

    unit_cost_with_fee_reserve = signal["entry_price"] + FEE_RESERVE_PER_CONTRACT
    if budget < unit_cost_with_fee_reserve:
        return None

    contracts = math.floor((budget / unit_cost_with_fee_reserve) * 100) / 100.0
    if contracts < 0.01:
        return None

    estimated_cost = contracts * signal["entry_price"]
    fee_reserve = contracts * FEE_RESERVE_PER_CONTRACT
    estimated_total_cost = estimated_cost + fee_reserve
    if estimated_total_cost > budget + 1e-8:
        return None

    return {
        "budget": budget,
        "contracts": contracts,
        "estimated_cost": estimated_cost,
        "fee_reserve": fee_reserve,
        "estimated_total_cost": estimated_total_cost,
        "open_exposure": open_exposure,
        "aggregate_cap": aggregate_cap,
    }


def build_gtc_order_plan(signal, sizing):
    """Build a marketable GTC limit order capped at MAX_ENTRY_PRICE.

    The order can immediately match sellers at better prices, and can also
    match if the ask moves up to the cap before the order reaches the exchange.
    It will never execute above MAX_ENTRY_PRICE.
    """
    direction = signal["direction"]
    signal_quote = float(signal["entry_price"])
    budget = float(sizing["budget"])

    if direction not in {"YES", "NO"}:
        raise RuntimeError(f"Unknown signal direction: {direction}")
    if not (MIN_ENTRY_PRICE <= signal_quote <= MAX_ENTRY_PRICE):
        raise RuntimeError(
            f"Refusing GTC order: signal ask ${signal_quote:.4f} is outside "
            f"${MIN_ENTRY_PRICE:.2f}-${MAX_ENTRY_PRICE:.2f}."
        )

    # Use the configured maximum as the limit, not the potentially stale quote.
    # Kalshi matches at the best available price up to this limit; it does not
    # automatically charge the full limit when cheaper liquidity is available.
    entry_price = MAX_ENTRY_PRICE

    # V2 order prices are on the YES book: bid buys YES; ask buys NO.
    book_side = "bid" if direction == "YES" else "ask"
    yes_book_price = entry_price if direction == "YES" else 1.0 - entry_price

    # Resize using the full limit price so even a fill at the cap stays within
    # the per-trade budget, including the conservative fee reserve.
    affordable = math.floor(
        (budget / (entry_price + FEE_RESERVE_PER_CONTRACT)) * 100.0 + 1e-9
    ) / 100.0
    contracts = min(float(sizing["contracts"]), affordable)
    contracts = math.floor(contracts * 100.0 + 1e-9) / 100.0
    if contracts < 0.01:
        raise RuntimeError("GTC order is too small after applying the 2% equity budget and fee reserve.")

    estimated_cost = contracts * entry_price
    fee_reserve = contracts * FEE_RESERVE_PER_CONTRACT
    estimated_total = estimated_cost + fee_reserve
    if estimated_total > budget + 1e-8:
        raise RuntimeError("GTC order sizing exceeds the trade budget.")

    market_close = float(signal["market_close_time"])
    expiration_time = int(market_close - GTC_EXPIRY_BUFFER_SECONDS)
    now = int(time.time())
    if ORDER_TIME_IN_FORCE == "gtc" and expiration_time <= now + 5:
        raise RuntimeError("Too little time remains to place a useful GTC order; skipping this signal.")

    return {
        "ticker": signal["ticker"],
        "direction": direction,
        "book_side": book_side,
        "yes_book_price": yes_book_price,
        "entry_price": entry_price,
        "signal_quote": signal_quote,
        "contracts": contracts,
        "budget": budget,
        "estimated_cost": estimated_cost,
        "fee_reserve": fee_reserve,
        "estimated_total_cost": estimated_total,
        "expiration_time": expiration_time,
    }


def submit_gtc_order(signal, sizing):
    """Submit one capped limit order (IOC by default, or expiring GTC)."""
    if BASE_URL != (PRODUCTION_BASE_URL if IS_PRODUCTION else DEMO_BASE_URL):
        raise RuntimeError("HARD SAFETY STOP: base URL does not match KALSHI_ENV.")
    if IS_PRODUCTION and not ENABLE_LIVE_TRADING:
        raise RuntimeError("HARD SAFETY STOP: production orders require ENABLE_LIVE_TRADING=true.")
    if not IS_PRODUCTION and ENABLE_LIVE_TRADING:
        raise RuntimeError("HARD SAFETY STOP: ENABLE_LIVE_TRADING=true but KALSHI_ENV is demo; fix .env.")
    if not ENABLE_ORDER_SUBMISSION:
        raise RuntimeError("Order submission is disabled. Set ENABLE_ORDER_SUBMISSION=true to opt in.")
    plan = build_gtc_order_plan(signal, sizing)
    client_order_id = str(uuid.uuid4())
    payload = {
        "ticker": plan["ticker"],
        "client_order_id": client_order_id,
        "side": plan["book_side"],
        "count": f"{plan['contracts']:.2f}",
        "price": f"{plan['yes_book_price']:.4f}",
        "self_trade_prevention_type": "taker_at_cross",
        "post_only": False,
        "cancel_order_on_pause": True,
        "reduce_only": False,
    }
    if ORDER_TIME_IN_FORCE == "ioc":
        # Kalshi rejects expiration_time together with immediate_or_cancel.
        payload["time_in_force"] = "immediate_or_cancel"
    else:
        payload["time_in_force"] = "good_till_canceled"
        payload["expiration_time"] = plan["expiration_time"]

    expires_at = datetime.fromtimestamp(plan["expiration_time"], timezone.utc).isoformat()
    print(
        f"[{KALSHI_ENV.upper()} ORDER] Sending {ORDER_TIME_IN_FORCE.upper()} BUY {plan['direction']} | "
        f"{payload['count']} contracts | limit cap=${plan['entry_price']:.4f} "
        f"(signal snapshot=${plan['signal_quote']:.4f}) | "
        f"YES-book side={plan['book_side']} price=${plan['yes_book_price']:.4f} | "
        f"{('expires=' + expires_at + ' | ') if ORDER_TIME_IN_FORCE == 'gtc' else ''}budget cap=${plan['budget']:.2f}"
    )

    # Never automatically retry an order POST: a timeout may happen after acceptance.
    response = kalshi_request(
        "POST", "/portfolio/events/orders", payload=payload, authenticated=True
    )
    order = response.get("order", response)
    order_id = order.get("order_id")
    if not order_id:
        raise RuntimeError(f"Order response did not contain order_id: {response}")

    fill_count = as_float(order.get("fill_count")) or as_float(order.get("fill_count_fp")) or 0.0
    remaining_count = (
        as_float(order.get("remaining_count"))
        or as_float(order.get("remaining_count_fp"))
        or 0.0
    )
    average_fill_price = as_float(order.get("average_fill_price"))
    average_fee_paid = as_float(order.get("average_fee_paid"))
    if fill_count + remaining_count > plan["contracts"] + 0.02:
        raise RuntimeError("Exchange response count exceeded the submitted contract quantity.")

    return {
        "order_id": order_id,
        "client_order_id": client_order_id,
        "fill_count": fill_count,
        "remaining_count": remaining_count,
        "average_fill_price": average_fill_price,
        "average_fee_paid": average_fee_paid,
        "plan": plan,
        "raw": order,
    }


# ============================================================
# SETTLEMENT / REALIZED P&L RECONCILIATION
# ============================================================

def get_fills_for_order(order_id):
    fills = []
    cursor = None
    while True:
        params = {"order_id": order_id, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        data = kalshi_request("GET", "/portfolio/fills", params=params)
        fills.extend(data.get("fills", []))
        cursor = data.get("cursor")
        if not cursor:
            break
    return fills


def reconcile_settled_trades(state):
    """Use actual account fills plus Kalshi's market result to calculate net P&L."""
    pending = list(state.get("open_bot_orders", []))
    remaining = []

    for record in pending:
        try:
            market = get_market_detail(record["ticker"])
            result = str(market.get("result", market.get("market_result", ""))).lower()
            if result not in {"yes", "no"}:
                remaining.append(record)
                continue

            fills = get_fills_for_order(record["order_id"])
            if not fills:
                print(f"[SETTLED NO FILL] {record['ticker']} order {record['order_id']} had no executions.")
                continue

            contracts = 0.0
            contract_cost = 0.0
            fees_paid = 0.0
            for fill in fills:
                count = as_float(fill.get("count_fp")) or as_float(fill.get("count")) or 0.0
                price_field = "yes_price_dollars" if record["direction"] == "YES" else "no_price_dollars"
                price = as_float(fill.get(price_field))
                if price is None:
                    legacy_field = "yes_price" if record["direction"] == "YES" else "no_price"
                    legacy_price = as_float(fill.get(legacy_field))
                    price = legacy_price / 100.0 if legacy_price is not None and legacy_price > 1 else legacy_price
                if price is None:
                    continue
                contracts += count
                contract_cost += count * price
                fees_paid += as_float(fill.get("fee_cost")) or 0.0

            if contracts <= 0:
                print(f"[SETTLED NO FILL] {record['ticker']} order {record['order_id']} had no priced executions.")
                continue

            won = result.upper() == record["direction"]
            payout = contracts if won else 0.0
            net_pnl = payout - contract_cost - fees_paid
            settled_time = market.get("settlement_ts") or market.get("close_time") or datetime.now(timezone.utc).isoformat()

            log_settled_trade([
                settled_time, record["ticker"], record["order_id"],
                record["direction"], result.upper(), round(contracts, 2),
                round(contract_cost, 4), round(fees_paid, 4),
                round(payout, 4), round(net_pnl, 4),
                "WIN" if won else "LOSS"
            ])

            print(
                f"[SETTLED] {record['ticker']} {record['direction']} | "
                f"{('WIN' if won else 'LOSS')} | net P&L ${net_pnl:+.4f} "
                f"(cost ${contract_cost:.4f}, fees ${fees_paid:.4f})"
            )

        except Exception as exc:
            print(f"[SETTLEMENT CHECK ERROR] {record.get('ticker')}: {exc}")
            remaining.append(record)

    state["open_bot_orders"] = remaining
    save_state(state)


# ============================================================
# MAIN SCANNER
# ============================================================

def confirm_real_money():
    """Require an explicit acknowledgement before sending real-money orders."""
    print("=" * 72)
    print("REAL-MONEY MODE: orders will be sent to Kalshi PRODUCTION with your funds.")
    print(f"Per trade: up to ${MAX_TRADE_USD:.2f} (or {TRADE_PCT:.0%} of equity, whichever is lower)")
    print(f"Open exposure cap: ${MAX_TOTAL_OPEN_EXPOSURE_USD:.2f} | Daily stop: {MAX_DAILY_DRAWDOWN_PCT:.0%} | "
          f"Lifetime loss stop: ${MAX_TOTAL_LOSS_USD:.2f}")
    print(f"Entry price band: ${MIN_ENTRY_PRICE:.2f}-${MAX_ENTRY_PRICE:.2f} | Orders: {ORDER_TIME_IN_FORCE.upper()}")
    print("=" * 72)
    if LIVE_CONFIRMATION == LIVE_CONFIRMATION_PHRASE:
        print("[CONFIRMED] LIVE_CONFIRMATION set in .env.")
        return
    if not sys.stdin or not sys.stdin.isatty():
        raise RuntimeError(
            "Real-money mode needs the confirmation phrase, but this window can't accept typing. "
            f"Run it from a terminal, or add LIVE_CONFIRMATION={LIVE_CONFIRMATION_PHRASE} to .env."
        )
    print(">>> WAITING FOR YOU: type the phrase below and press Enter <<<", flush=True)
    typed = input(f"Type {LIVE_CONFIRMATION_PHRASE} to start, anything else to exit: ").strip()
    if typed != LIVE_CONFIRMATION_PHRASE:
        raise RuntimeError("Real-money confirmation not given; exiting without trading.")


def run():
    global private_key, avg_1m_move, running

    if IS_PRODUCTION and not ENABLE_LIVE_TRADING:
        raise RuntimeError("KALSHI_ENV=production requires ENABLE_LIVE_TRADING=true.")
    if not IS_PRODUCTION and ENABLE_LIVE_TRADING:
        raise RuntimeError("ENABLE_LIVE_TRADING=true but KALSHI_ENV is demo; fix .env.")
    if not API_KEY_ID:
        raise RuntimeError(f"Missing KALSHI_API_KEY_ID in .env (use your {KALSHI_ENV.upper()} API key ID).")
    if IS_PRODUCTION and ENABLE_ORDER_SUBMISSION:
        confirm_real_money()

    private_key = load_kalshi_private_key()
    init_trade_log()

    print("=" * 72)
    print("ETH 15-MINUTE KALSHI EXECUTION BOT")
    print(f"Environment: {'PRODUCTION (REAL MONEY)' if IS_PRODUCTION else 'DEMO'} | {BASE_URL}")
    print(f"Order submission: {'ENABLED' if ENABLE_ORDER_SUBMISSION else 'DISABLED (dry run)'}")
    print(f"Per-trade budget: lower of {TRADE_PCT:.1%} of equity and ${MAX_TRADE_USD:,.2f}")
    print(f"Maximum aggregate open exposure: lower of ${MAX_TOTAL_OPEN_EXPOSURE_USD:.2f} or {MAX_TOTAL_OPEN_EXPOSURE_PCT:.1%} of equity")
    print(f"Daily drawdown stop: {MAX_DAILY_DRAWDOWN_PCT:.1%} of starting daily equity")
    print(f"Allowed entry price: ${MIN_ENTRY_PRICE:.2f}-${MAX_ENTRY_PRICE:.3f}")
    print(f"Entry time window: strictly less than {MAX_TRADE_TIME_REMAINING_SECONDS / 60:.0f} minutes remaining")
    if ORDER_TIME_IN_FORCE == "ioc":
        print(f"Order type: immediate-or-cancel limit up to ${MAX_ENTRY_PRICE:.2f}; unfilled part is canceled")
    else:
        print(f"Order type: expiring GTC limit up to ${MAX_ENTRY_PRICE:.2f}; remainder rests until "
              f"{GTC_EXPIRY_BUFFER_SECONDS}s before close")
    print(f"Lifetime loss stop: ${MAX_TOTAL_LOSS_USD:,.2f} below first recorded equity" if MAX_TOTAL_LOSS_USD < 1e8
          else "Lifetime loss stop: off")
    print("=" * 72)

    cached = load_history_cache()
    candles = cached if cached is not None else fetch_coinbase_history()
    avg_1m_move = calculate_average_move(candles)

    state = load_state()
    state.setdefault("open_bot_orders", [])
    state.setdefault("seen_tickers", [])
    last_settlement_check = 0.0
    last_order_monitor = 0.0
    state.setdefault("active_gtc_orders", [])

    feed = threading.Thread(target=coinbase_feed_loop, daemon=True)
    feed.start()

    print("[STARTUP] Waiting for Coinbase ETH trade feed...")
    wait_until = time.time() + 45
    while time.time() < wait_until:
        with lock:
            if spot_price is not None and spot_price_ts is not None and time.time() - spot_price_ts <= MAX_SPOT_PRICE_AGE_SECONDS:
                break
        time.sleep(0.5)

    with lock:
        if spot_price is None or spot_price_ts is None or time.time() - spot_price_ts > MAX_SPOT_PRICE_AGE_SECONDS:
            raise RuntimeError("No fresh Coinbase ETH price received. No orders can be placed.")

    print(f"[STARTUP] Authenticated {KALSHI_ENV.upper()} account check...")
    account = get_account_balance()
    positions = get_all_positions()
    resting_orders = get_resting_orders()
    last_account_refresh = time.time()
    print(f"[{KALSHI_ENV.upper()} ACCOUNT] Cash: ${account['cash']:,.2f} | Portfolio value: ${account['equity']:,.2f}")
    if account["equity"] <= 0:
        raise RuntimeError("Portfolio value is zero; refusing to proceed.")

    while running:
        try:
            if time.time() - last_market_refresh >= MARKET_REFRESH_SECONDS:
                refresh_markets()

            with lock:
                price = spot_price
                price_ts = spot_price_ts

            if price is None or price_ts is None or time.time() - price_ts > MAX_SPOT_PRICE_AGE_SECONDS:
                print("[SAFETY] ETH feed stale; skipping all orders")
                time.sleep(LOOP_SECONDS)
                continue

            if time.time() - last_account_refresh >= ACCOUNT_REFRESH_SECONDS:
                account = get_account_balance()
                positions = get_all_positions()
                resting_orders = get_resting_orders()
                last_account_refresh = time.time()

            position_tickers = {
                p.get("ticker") for p in positions
                if abs(as_float(p.get("position_fp")) or 0.0) > 0
            }
            resting_tickers = {o.get("ticker") for o in resting_orders}

            daily_ok, daily_start = update_daily_baseline(state, account["equity"])
            if not daily_ok:
                print(
                    f"[RISK STOP] Demo equity ${account['equity']:.2f} is down at least "
                    f"{MAX_DAILY_DRAWDOWN_PCT:.1%} from today's start ${daily_start:.2f}. "
                    "Order submission halted."
                )
                break

            lifetime_ok, lifetime_start = lifetime_loss_ok(state, account["equity"])
            if not lifetime_ok:
                print(
                    f"[RISK STOP] Equity ${account['equity']:.2f} is ${MAX_TOTAL_LOSS_USD:.2f} or more below "
                    f"the first recorded equity ${lifetime_start:.2f}. Bot stopped. Review before restarting."
                )
                break

            if time.time() - last_settlement_check >= 15:
                reconcile_settled_trades(state)
                last_settlement_check = time.time()

            if time.time() - last_order_monitor >= ORDER_MONITOR_SECONDS:
                monitor_active_gtc_orders(state)
                last_order_monitor = time.time()

            for market in list(open_markets):
                ticker = market.get("ticker")
                if not ticker or ticker in state.get("seen_tickers", []):
                    continue
                if ticker in position_tickers or ticker in resting_tickers:
                    state.setdefault("seen_tickers", []).append(ticker)
                    save_state(state)
                    continue

                try:
                    signal = evaluate_signal(market, price, price_ts)
                except Exception as exc:
                    print(f"[MARKET CHECK ERROR] {ticker}: {exc}")
                    continue

                if signal is None:
                    continue

                sizing = size_order(signal, account, positions, resting_orders)
                if sizing is None:
                    print(f"[RISK FILTER] {ticker}: 2% equity/cash/exposure/fee-reserve limit blocked order")
                    continue

                print("\n" + "!" * 68)
                print(f"SIGNAL: BUY {signal['direction']} | {ticker}")
                print(f"ETH ${signal['spot_price']:,.2f} | target ${signal['target']:,.2f}")
                print(f"Distance ${signal['distance']:,.2f} | threshold ${signal['threshold']:,.2f}")
                print(f"Time remaining {signal['remaining']:.1f}s | proposed GTC limit ${signal['entry_price']:.4f}")
                print(f"YES bid/ask: {signal['yes_bid']} / {signal['yes_ask']} | NO bid/ask: {signal['no_bid']} / {signal['no_ask']}")
                print(f"Displayed ask size: {signal['displayed_ask_size']}")
                print(f"Demo equity ${account['equity']:,.2f} | trade budget ${sizing['budget']:.2f} ({TRADE_PCT:.1%} of equity)")
                print(f"Estimated size: {sizing['contracts']:.2f} contracts | GTC limit will not exceed ${MAX_ENTRY_PRICE:.2f}")

                order_id = ""
                filled = 0.0
                average_fill = ""
                fees = ""
                estimated_total_cost = sizing["estimated_total_cost"]
                status = "DRY_RUN"

                if ENABLE_ORDER_SUBMISSION:
                    try:
                        result = submit_gtc_order(signal, sizing)
                        order_id = result["order_id"]
                        filled = result["fill_count"]
                        average_fill = result["average_fill_price"] if result["average_fill_price"] is not None else ""
                        fees = result["average_fee_paid"] if result["average_fee_paid"] is not None else ""
                        remaining_count = result["remaining_count"]
                        if remaining_count > 0:
                            status = "PARTIAL_RESTING" if filled > 0 else "RESTING"
                        elif ORDER_TIME_IN_FORCE == "ioc":
                            status = "IOC_FILLED" if filled > 0 else "IOC_NO_FILL"
                        else:
                            status = "GTC_FILLED" if filled > 0 else "GTC_ACCEPTED_ZERO_REMAINING"
                        # Track orders that filled or are resting so fills are reconciled
                        # after settlement. An IOC with no fill has nothing to track.
                        if filled > 0 or remaining_count > 0:
                            state.setdefault("open_bot_orders", []).append({
                                "ticker": ticker,
                                "order_id": order_id,
                                "direction": signal["direction"],
                                "client_order_id": result["client_order_id"],
                                "contracts_filled_reported": filled,
                                "remaining_count_reported": remaining_count,
                                "expiration_time": result["plan"]["expiration_time"],
                            })
                        if remaining_count > 0:
                            state.setdefault("active_gtc_orders", []).append({
                                "ticker": ticker,
                                "order_id": order_id,
                                "direction": signal["direction"],
                                "last_fill_count": filled,
                                "last_remaining_count": remaining_count,
                                "last_status": "resting",
                            })
                        # Keep this loop's risk snapshot current if another valid
                        # market is returned before the next account refresh.
                        if filled > 0:
                            avg_px = as_float(average_fill) or result["plan"]["entry_price"]
                            positions.append({
                                "ticker": ticker,
                                "position_fp": f"{filled:.2f}",
                                "market_exposure_dollars": filled * avg_px,
                            })
                        if remaining_count > 0:
                            resting_orders.append({
                                "ticker": ticker,
                                "remaining_count_fp": f"{remaining_count:.2f}",
                                "book_side": result["plan"]["book_side"],
                                "price": f"{result['plan']['yes_book_price']:.4f}",
                                "outcome_side": signal["direction"].lower(),
                            })
                        save_state(state)
                        print(
                            f"[DEMO ORDER RESULT] status={status} | order_id={order_id} | "
                            f"filled={filled:.2f} | remaining={remaining_count:.2f} | "
                            f"avg fill price={average_fill} | avg fee={fees}"
                        )
                        if remaining_count > 0:
                            print("[GTC NOTICE] Unfilled quantity rests on this order until filled or 2 seconds before close.")
                    except Exception as exc:
                        status = "SUBMISSION_UNCERTAIN_OR_REJECTED"
                        print(f"[ORDER SUBMISSION WARNING] {ticker}: {exc}")
                        print("[SAFETY] This market will not be retried automatically. Check Demo orders first.")
                else:
                    try:
                        plan = build_gtc_order_plan(signal, sizing)
                        status = "DRY_RUN_GTC_PLAN"
                        expiry_text = datetime.fromtimestamp(plan["expiration_time"], timezone.utc).isoformat()
                        print(
                            f"[DRY RUN GTC PLAN] BUY {plan['direction']} "
                            f"{plan['contracts']:.2f} contracts at limit ${plan['entry_price']:.4f}; "
                            f"worst-case cost+fee=${plan['estimated_total_cost']:.2f}; "
                            f"expires={expiry_text}. No order submitted."
                        )
                    except Exception as exc:
                        status = "GTC_PLAN_BLOCKED"
                        print(f"[GTC PLAN BLOCKED] {ticker}: {exc}")
                    print("[DRY RUN] Order submission is disabled; no order was submitted.")

                log_trade([
                    datetime.now(timezone.utc).isoformat(), KALSHI_ENV, ticker,
                    signal["direction"], signal["spot_price"], signal["target"],
                    signal["distance"], avg_1m_move, signal["threshold"],
                    signal["remaining"], account["equity"], sizing["budget"],
                    signal["entry_price"], sizing["contracts"], order_id,
                    filled, average_fill, fees, estimated_total_cost, status,
                ])

                state.setdefault("seen_tickers", []).append(ticker)
                save_state(state)
                print("!" * 68 + "\n")

            time.sleep(LOOP_SECONDS)

        except KeyboardInterrupt:
            print("\n[STOP] Keyboard interrupt received")
            break
        except Exception as exc:
            print(f"[LOOP ERROR] {exc}")
            time.sleep(3)

    running = False
    print(f"[SHUTDOWN] {KALSHI_ENV.upper()} bot stopped. Trade log:", TRADES_FILE.resolve())
    print("[SHUTDOWN] Settled P&L log:", SETTLED_FILE.resolve())


if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        running = False
        print("\n[STOPPED]")
    except Exception as error:
        running = False
        import traceback
        traceback.print_exc()
        print(f"\n[FATAL] {error}")
    finally:
        # A double-clicked console window closes instantly; keep it open so the message can be read.
        if sys.stdin and sys.stdin.isatty():
            try:
                input("\nPress Enter to close this window...")
            except Exception:
                pass
