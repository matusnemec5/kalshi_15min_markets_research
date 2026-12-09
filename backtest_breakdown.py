"""
Break the backtest's trades down to see WHERE it makes or loses money.

Usage:
    python backtest_breakdown.py
    python backtest_breakdown.py --trades btc15m_backtest_data/btc_all_trades.csv
    python backtest_breakdown.py --from 2026-11-25 --to 2026-12-02     # match your live window

Key columns reported for every slice:
    win%      share of trades that won
    avg_px    average price paid per contract
    BE%       win rate needed to break even after fees (size-weighted)
    gross$    payouts - cost  (BEFORE fees: this is the edge in your signal)
    net$      gross - fees
If win% is about equal to avg_px in a slice, the market price already priced that
slice correctly and your signal adds nothing there.
"""

import argparse

import numpy as np
import pandas as pd

pd.set_option("display.width", 220)
pd.set_option("display.max_columns", 30)


def stats(d: pd.DataFrame) -> pd.Series:
    contracts = d["contracts"].sum()
    cost = d["contract_cost"].sum()
    fees = d["estimated_fee"].sum()
    payout = d["payout"].sum()
    return pd.Series({
        "n": len(d),
        "win%": round(d["won"].mean() * 100, 1),
        "avg_px": round(cost / contracts, 3),
        "BE%": round((cost + fees) / contracts * 100, 1),
        "actual%": round(payout / contracts * 100, 1),
        "gross$": round(payout - cost, 2),
        "net$": round(payout - cost - fees, 2),
    })


def table(df: pd.DataFrame, by, title: str):
    print(f"\n--- {title} ---")
    out = df.groupby(by, observed=True).apply(stats, include_groups=False)
    print(out.to_string())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trades", default="btc15m_backtest_data/btc_all_trades.csv")
    ap.add_argument("--from", dest="date_from", default=None, help="YYYY-MM-DD (UTC)")
    ap.add_argument("--to", dest="date_to", default=None, help="YYYY-MM-DD (UTC)")
    args = ap.parse_args()

    df = pd.read_csv(args.trades)
    df["entry_time_utc"] = pd.to_datetime(df["entry_time_utc"], utc=True, format="ISO8601")
    if args.date_from:
        df = df[df["entry_time_utc"] >= pd.Timestamp(args.date_from, tz="UTC")]
    if args.date_to:
        df = df[df["entry_time_utc"] < pd.Timestamp(args.date_to, tz="UTC") + pd.Timedelta(days=1)]
    if df.empty:
        print("No trades in that range.")
        return

    print("=" * 78)
    print(f"BACKTEST BREAKDOWN  ({df['entry_time_utc'].min():%Y-%m-%d} to {df['entry_time_utc'].max():%Y-%m-%d})")
    print("=" * 78)
    print(stats(df).to_frame("ALL").T.to_string())

    df["week"] = df["entry_time_utc"].dt.strftime("%Y-%m-%d").pipe(
        lambda s: pd.to_datetime(s).dt.to_period("W").astype(str))
    table(df, "week", "By week (is it one bad stretch or consistently flat?)")

    df["price_bucket"] = pd.cut(df["entry_price"], [0, 0.80, 0.85, 0.90, 0.93, 0.95],
                                labels=["<=80c", "80-85c", "85-90c", "90-93c", "93-95c"])
    table(df, "price_bucket", "By entry price")

    df["time_bucket"] = pd.cut(df["seconds_remaining"], [0, 60, 120, 180, 300, 540],
                               labels=["<1m", "1-2m", "2-3m", "3-5m", "5-9m"])
    table(df, "time_bucket", "By time remaining at entry")

    # Volatility regime: current 1-hour volatility relative to the 90-day average the rule uses.
    if {"recent_1m_move", "average_1m_move"}.issubset(df.columns):
        df["vol_ratio"] = df["recent_1m_move"] / df["average_1m_move"]
        d = df.dropna(subset=["vol_ratio"]).copy()
        d["vol_regime"] = pd.cut(d["vol_ratio"], [0, 0.7, 1.0, 1.5, 2.5, 100],
                                 labels=["calm <0.7x", "0.7-1x", "1-1.5x", "1.5-2.5x", "spike >2.5x"])
        table(d, "vol_regime", "By volatility regime (recent 1h vol / 90-day avg). "
                               "If losses pile up in high-vol rows, the 90-day average understates risk")

    df["session"] = pd.cut(df["entry_time_utc"].dt.hour, [-1, 6, 12, 14, 20, 23],
                           labels=["00-06 UTC (Asia)", "07-12 UTC (Europe)", "13-14 UTC (US open)",
                                   "15-20 UTC (US day)", "21-23 UTC"])
    table(df, "session", "By session (UTC)")
    table(df, "direction", "By side")

    print("\nHow to read this: a slice is only worth trading if gross$ is clearly positive and "
          "win% is clearly above avg_px (+ the fee), with enough trades (n) to trust it.")


if __name__ == "__main__":
    main()
