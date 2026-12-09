"""
Turn a Kalshi "Recent Activity" CSV export into one row per traded market, plus summaries.

Usage:
    python analyze_kalshi_export.py export.csv --series KXBTC15M \
        --from 2026-12-02T20:00Z --max-minutes 9 --max-price 0.95 --out trades.csv

Export format notes (learned the hard way):
  - Trade rows: Amount_In_Dollars is the CONTRACT COUNT, and Price_In_Cents is the YES price.
    A NO fill at 70 cost $0.30 per contract.
  - Ticker times (e.g. KXBTC15M-26DEC021200-00) are US Eastern close times.
  - Settlement rows carry the market result (yes/no).
Deposits, withdrawals and other markets are ignored.
"""

import argparse
import math
import re

import numpy as np
import pandas as pd


def close_time(ticker: str) -> pd.Timestamp:
    m = re.match(r"[A-Z0-9]+-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})-\d{2}", ticker)
    if not m:
        return pd.NaT
    yy, mon, dd, hh, mm = m.groups()
    return pd.Timestamp(f"20{yy}-{mon}-{dd} {hh}:{mm}", tz="America/New_York").tz_convert("UTC")


def per_market(path: str, series: str) -> pd.DataFrame:
    raw = pd.read_csv(path, encoding="utf-8-sig")
    raw["t"] = pd.to_datetime(raw["Original_Date"], utc=True, format="ISO8601")
    is_series = raw["Market_Ticker"].astype(str).str.startswith(series + "-")
    trades = raw[(raw["type"] == "Trade") & is_series].copy()
    results = (raw[(raw["type"] == "Settlement") & is_series]
               .drop_duplicates("Market_Ticker").set_index("Market_Ticker")["Result"].str.upper())

    trades["contracts"] = trades["Amount_In_Dollars"].astype(float)
    yes_px = trades["Price_In_Cents"].astype(float) / 100.0
    trades["px"] = np.where(trades["Direction"] == "No", 1.0 - yes_px, yes_px)
    trades["cost"] = trades["contracts"] * trades["px"]
    trades["fee"] = trades["Fee_In_Dollars"].fillna(0).astype(float)
    trades["close"] = trades["Market_Ticker"].map(close_time)
    trades = trades.sort_values("t")

    rows = []
    for (ticker, side), g in trades.groupby(["Market_Ticker", "Direction"]):
        c = g["contracts"].sum()
        rows.append({
            "ticker": ticker,
            "side": side.upper(),
            "entry_time_utc": g["t"].iloc[0],
            "seconds_left_at_entry": round((g["close"].iloc[0] - g["t"].iloc[0]).total_seconds(), 1),
            "contracts": round(c, 2),
            "avg_price": round(g["cost"].sum() / c, 4),
            "max_price": round(g["px"].max(), 4),
            "cost": round(g["cost"].sum(), 4),
            "fee": round(g["fee"].sum(), 4),
            "maker_share": round(g.loc[g["Order_Type"] == "Maker", "contracts"].sum() / c, 3),
            "fills": len(g),
        })
    m = pd.DataFrame(rows)
    if m.empty:
        return m
    m["result"] = m["ticker"].map(results)
    m = m[m["result"].isin(["YES", "NO"])].copy()  # settled markets only
    m["won"] = m["result"] == m["side"]
    m["payout"] = np.where(m["won"], m["contracts"], 0.0)
    m["net_pnl"] = (m["payout"] - m["cost"] - m["fee"]).round(4)
    return m.sort_values("entry_time_utc").reset_index(drop=True)


def stats(d: pd.DataFrame) -> dict:
    c = d["contracts"].sum()
    breakeven = (d["cost"] + d["fee"]).sum() / c
    actual = d["payout"].sum() / c
    se = math.sqrt(max(actual * (1 - actual), 1e-12) / len(d))
    return {
        "trades": len(d),
        "win_rate_%": round(d["won"].mean() * 100, 1),
        "avg_price": round(d["cost"].sum() / c, 3),
        "breakeven_%": round(breakeven * 100, 1),
        "actual_%": round(actual * 100, 1),
        "margin_pts": round((actual - breakeven) * 100, 2),
        "std_err_pts": round(se * 100, 2),
        "net_pnl": round(d["net_pnl"].sum(), 2),
        "cost": round(d["cost"].sum(), 2),
        "fees": round(d["fee"].sum(), 2),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("export")
    ap.add_argument("--series", default="KXBTC15M")
    ap.add_argument("--from", dest="date_from", default=None, help="UTC time or date, inclusive")
    ap.add_argument("--to", dest="date_to", default=None, help="UTC time or date, exclusive")
    ap.add_argument("--max-minutes", type=float, default=None, help="keep entries with <= N minutes left")
    ap.add_argument("--max-price", type=float, default=None, help="keep markets whose highest fill <= this")
    ap.add_argument("--out", default=None, help="write the per-market table to this CSV")
    args = ap.parse_args()

    m = per_market(args.export, args.series)
    if args.date_from:
        m = m[m["entry_time_utc"] >= pd.Timestamp(args.date_from, tz="UTC")]
    if args.date_to:
        m = m[m["entry_time_utc"] < pd.Timestamp(args.date_to, tz="UTC")]
    if args.max_minutes is not None:
        m = m[m["seconds_left_at_entry"] <= args.max_minutes * 60]
    if args.max_price is not None:
        m = m[m["max_price"] <= args.max_price + 1e-6]
    if m.empty:
        print("No settled trades match.")
        return

    print(f"{args.series}: {m['entry_time_utc'].min():%Y-%m-%d %H:%M} to {m['entry_time_utc'].max():%Y-%m-%d %H:%M} UTC")
    print(pd.DataFrame([stats(m)], index=["ALL"]).to_string())

    m["price_bucket"] = pd.cut(m["avg_price"], [0, 0.80, 0.90, 0.93, 0.9500001, 1.0],
                               labels=["<=80c", "80-90c", "90-93c", "93-95c", ">95c"])
    m["order_type"] = np.where(m["maker_share"] >= 0.5, "maker (rested)", "taker (immediate)")
    for col in ["price_bucket", "order_type"]:
        print(f"\nBy {col}:")
        print(pd.DataFrame({k: stats(g) for k, g in m.groupby(col, observed=True)}).T.to_string())

    if args.out:
        m.drop(columns=["price_bucket", "order_type"]).to_csv(args.out, index=False)
        print(f"\nSaved {len(m)} rows to {args.out}")


if __name__ == "__main__":
    main()
