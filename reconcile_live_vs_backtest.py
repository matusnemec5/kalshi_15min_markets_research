"""
Reconcile live Kalshi fills against btc_backtest.py trades, market by market.

Usage:
    python reconcile_live_vs_backtest.py --activity Kalshi-Recent-Activity-All.csv
    python reconcile_live_vs_backtest.py --activity activity.csv \
        --backtest btc15m_backtest_data/btc_all_trades.csv --max-minutes 9 --max-price 0.95

What it does:
  1. Parses the Kalshi "Recent Activity" export into one row per market
     (entry time, side, average price paid, contracts, fees, result, net P&L).
     Notes on the export format:
       - Price_In_Cents is the YES price, so a NO fill at 70 means the NO side cost $0.30.
       - Amount_In_Dollars on Trade rows is the contract count.
       - Ticker times (e.g. 26DEC011800) are US Eastern close times.
  2. Keeps only live trades meeting your criteria (<= N minutes left, price <= max).
  3. Matches them to backtest trades by ticker and reports where they differ:
     markets only one side traded, entry-time gap, price gap, per-contract return gap.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd

pd.set_option("display.width", 220)
pd.set_option("display.max_columns", 40)


def close_from_ticker(ticker: str) -> pd.Timestamp:
    m = re.match(r"KXBTC15M-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})-\d{2}", ticker)
    if not m:
        return pd.NaT
    yy, mon, dd, hh, mm = m.groups()
    return pd.Timestamp(f"20{yy}-{mon}-{dd} {hh}:{mm}", tz="America/New_York").tz_convert("UTC")


def load_live(path: str) -> pd.DataFrame:
    raw = pd.read_csv(path, encoding="utf-8-sig")
    raw["t"] = pd.to_datetime(raw["Original_Date"], utc=True, format="ISO8601")

    trades = raw[raw["type"] == "Trade"].copy()
    settles = raw[raw["type"] == "Settlement"].drop_duplicates("Market_Ticker").set_index("Market_Ticker")

    trades["contracts"] = trades["Amount_In_Dollars"].astype(float)
    yes_px = trades["Price_In_Cents"].astype(float) / 100.0
    trades["side_px"] = np.where(trades["Direction"] == "No", 1.0 - yes_px, yes_px)
    trades["cost"] = trades["contracts"] * trades["side_px"]
    trades["fee"] = trades["Fee_In_Dollars"].fillna(0).astype(float)
    trades["close"] = trades["Market_Ticker"].map(close_from_ticker)
    trades["secs_left"] = (trades["close"] - trades["t"]).dt.total_seconds()
    trades = trades.sort_values("t")

    rows = []
    for (ticker, side), g in trades.groupby(["Market_Ticker", "Direction"]):
        contracts = g["contracts"].sum()
        rows.append({
            "ticker": ticker,
            "side": side.upper(),
            "live_first_fill_utc": g["t"].iloc[0],
            "live_secs_left": g["secs_left"].iloc[0],
            "live_contracts": contracts,
            "live_avg_px": g["cost"].sum() / contracts,
            "live_max_px": g["side_px"].max(),
            "live_cost": g["cost"].sum(),
            "live_fee": g["fee"].sum(),
            "live_maker_share": g.loc[g["Order_Type"] == "Maker", "contracts"].sum() / contracts,
            "live_fills": len(g),
        })
    live = pd.DataFrame(rows)
    live["result"] = live["ticker"].map(settles["Result"]).str.upper()
    live = live[live["result"].isin(["YES", "NO"])].copy()  # drop still-open markets
    live["live_won"] = live["result"] == live["side"]
    live["live_payout"] = np.where(live["live_won"], live["live_contracts"], 0.0)
    live["live_net"] = live["live_payout"] - live["live_cost"] - live["live_fee"]
    live["live_net_per_contract"] = live["live_net"] / live["live_contracts"]
    return live


def summarize(d: pd.DataFrame, label: str):
    if d.empty:
        print(f"{label}: no trades")
        return
    breakeven = (d["live_cost"] + d["live_fee"]).sum() / d["live_contracts"].sum()
    actual = d["live_payout"].sum() / d["live_contracts"].sum()
    print(
        f"{label}: n={len(d)} | win {d['live_won'].mean() * 100:.1f}% | "
        f"break-even {breakeven * 100:.1f}% vs actual {actual * 100:.1f}% (size-weighted) | "
        f"net ${d['live_net'].sum():,.2f} on ${d['live_cost'].sum():,.0f} cost"
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--activity", required=True, help="Kalshi Recent Activity CSV export")
    ap.add_argument("--backtest", default="btc15m_backtest_data/btc_all_trades.csv")
    ap.add_argument("--max-minutes", type=float, default=9.0)
    ap.add_argument("--max-price", type=float, default=0.95)
    ap.add_argument("--out", default="btc15m_backtest_data/live_vs_backtest.csv")
    args = ap.parse_args()

    live = load_live(args.activity)
    live["fits"] = (live["live_secs_left"] <= args.max_minutes * 60) & (live["live_max_px"] <= args.max_price + 1e-6)

    print("=" * 70)
    print("LIVE RESULTS")
    print("=" * 70)
    summarize(live, "All settled live trades        ")
    summarize(live[~live["fits"]], "Outside your criteria          ")
    fit = live[live["fits"]].copy()
    summarize(fit, "Meeting your criteria          ")

    bt_path = Path(args.backtest)
    if not bt_path.exists():
        print(f"\n[!] Backtest file {bt_path} not found. Run btc_backtest.py first, then re-run this.")
        return

    bt = pd.read_csv(bt_path)
    bt = bt.rename(columns={
        "entry_time_utc": "bt_entry_time_utc", "seconds_remaining": "bt_secs_left",
        "direction": "bt_side", "entry_price": "bt_entry_px", "contracts": "bt_contracts",
        "net_pnl": "bt_net", "won": "bt_won", "ticker": "ticker",
    })
    bt["bt_entry_time_utc"] = pd.to_datetime(bt["bt_entry_time_utc"], utc=True, format="ISO8601")
    bt["bt_net_per_contract"] = bt["bt_net"] / bt["bt_contracts"]
    bt = bt[["ticker", "bt_entry_time_utc", "bt_secs_left", "bt_side", "bt_entry_px",
             "bt_contracts", "bt_net", "bt_net_per_contract", "bt_won"]]

    # Only compare markets inside the date range both datasets cover.
    lo, hi = live["live_first_fill_utc"].min(), live["live_first_fill_utc"].max()
    bt_in_range = bt[(bt["bt_entry_time_utc"] >= lo - pd.Timedelta(minutes=20)) &
                     (bt["bt_entry_time_utc"] <= hi + pd.Timedelta(minutes=20))]
    if bt_in_range.empty:
        print("\n[!] The backtest has no trades in the live date range "
              f"({lo:%Y-%m-%d} to {hi:%Y-%m-%d}). Re-run it with a recent window "
              "(--days 30 is enough; its candle cache covers up to the last run).")
        return

    merged = fit.merge(bt_in_range, on="ticker", how="outer", indicator=True)
    merged["status"] = merged["_merge"].map({"both": "both", "left_only": "live_only", "right_only": "backtest_only"})

    print("\n" + "=" * 70)
    print("LIVE (meeting criteria) vs BACKTEST, same date range")
    print("=" * 70)
    print(merged["status"].value_counts().to_string())

    both = merged[merged["status"] == "both"].copy()
    if not both.empty:
        both["entry_time_gap_s"] = (both["live_first_fill_utc"] - both["bt_entry_time_utc"]).dt.total_seconds()
        both["price_gap"] = both["live_avg_px"] - both["bt_entry_px"]
        both["same_side"] = both["side"] == both["bt_side"]
        both["per_contract_gap"] = both["live_net_per_contract"] - both["bt_net_per_contract"]
        print(f"\nMarkets traded by both: {len(both)}")
        print(f"  same side:                    {both['same_side'].mean() * 100:.1f}%")
        print(f"  live paid vs backtest assumed: avg {both['price_gap'].mean():+.3f} "
              f"(median {both['price_gap'].median():+.3f})  [positive = live paid MORE]")
        print(f"  live entered vs backtest:      avg {both['entry_time_gap_s'].mean():+.0f}s "
              f"(positive = live entered LATER than the backtest)")
        print(f"  net per contract: live {both['live_net_per_contract'].mean():+.4f} "
              f"vs backtest {both['bt_net_per_contract'].mean():+.4f}")
        print(f"  live win rate {both['live_won'].mean() * 100:.1f}% vs backtest {both['bt_won'].mean() * 100:.1f}%")

    lo_only = merged[merged["status"] == "live_only"]
    bo_only = merged[merged["status"] == "backtest_only"]
    if not lo_only.empty:
        print(f"\nLive traded, backtest did NOT ({len(lo_only)}): the live bot sees entries the backtest misses "
              "(continuous checking, different spot feed, or missing/stale Kalshi candles).")
        summarize(lo_only, "  their live results            ")
    if not bo_only.empty:
        print(f"\nBacktest traded, live did NOT ({len(bo_only)}): signals the live bot never filled "
              "(price moved first, resting order never hit, or bot logic differs).")
        print(f"  backtest net on those: ${bo_only['bt_net'].sum():,.2f} (these are profits live never saw)"
              if bo_only["bt_net"].sum() > 0 else
              f"  backtest net on those: ${bo_only['bt_net'].sum():,.2f}")

    maker = fit[fit["live_maker_share"] >= 0.5]
    taker = fit[fit["live_maker_share"] < 0.5]
    print("\nBy order type (live, meeting criteria):")
    summarize(taker, "  taker-mostly                  ")
    summarize(maker, "  maker-mostly (resting orders) ")

    Path(args.out).parent.mkdir(exist_ok=True)
    merged.drop(columns=["_merge"]).to_csv(args.out, index=False)
    print(f"\nSaved market-by-market comparison to {args.out}")


if __name__ == "__main__":
    main()
