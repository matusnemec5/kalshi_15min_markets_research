"""
Measure the offset ("basis") between Coinbase BTC-USD and the reference price Kalshi uses.

Why it matters: the backtest compares Coinbase spot to Kalshi's target. Kalshi settles on
the CF Benchmarks index, not Coinbase. If Coinbase sits a few dollars below the index, then
"spot above target" (YES) signals are safer than "spot below target" (NO) signals, because
the true distance is bigger for YES and smaller for NO. That would produce exactly the
YES-wins / NO-loses split seen in the backtest.

Usage (after btc_backtest.py has downloaded its caches):
    python basis_check.py
    python basis_check.py --data-dir btc15m_backtest_data

Two independent measurements, neither uses trade P&L, so nothing here is fitted to profits:
  A. target - Coinbase close at market open.  Kalshi's target is the index price at open,
     so the median of this is the basis directly.
  B. Settlement-implied basis: the offset that makes "Coinbase + offset vs target at close"
     agree best with how Kalshi actually settled each market.

If the two agree and the median is clearly non-zero, rerun the backtest with:
    python btc_backtest.py --spot-offset <that number>
"""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="btc15m_backtest_data")
    ap.add_argument("--max-offset", type=int, default=60)
    args = ap.parse_args()

    d = Path(args.data_dir)
    markets = pd.read_csv(d / "btc15m_markets.csv")
    spot = pd.read_csv(d / "btc_1m_history.csv")

    # Coinbase timestamps are candle START times; the close of the candle starting at T-60 is the price at T.
    px_at = spot.drop_duplicates("timestamp").set_index("timestamp")["btc_price"]
    markets["spot_at_open"] = (markets["open_ts"].astype("int64") - 60).map(px_at)
    markets["spot_at_close"] = (markets["close_ts"].astype("int64") - 60).map(px_at)
    m = markets.dropna(subset=["spot_at_open", "spot_at_close", "target"]).copy()
    print(f"Markets with matching spot data: {len(m):,} of {len(markets):,}")

    # A. direct measurement at market open
    m["basis_open"] = m["target"] - m["spot_at_open"]
    print("\nA. target minus Coinbase at market open (positive = index above Coinbase)")
    print(m["basis_open"].describe(percentiles=[0.1, 0.25, 0.5, 0.75, 0.9]).round(2).to_string())
    m["month"] = pd.to_datetime(m["open_ts"], unit="s", utc=True).dt.strftime("%Y-%m")
    print("\nMedian by month:")
    print(m.groupby("month")["basis_open"].median().round(2).to_string())

    # B. settlement-implied basis
    yes = (m["result"].str.lower() == "yes").to_numpy()
    rows = []
    for off in range(-args.max_offset, args.max_offset + 1, 2):
        pred_yes = (m["spot_at_close"].to_numpy() + off) > m["target"].to_numpy()
        rows.append((off, float((pred_yes != yes).mean() * 100)))
    curve = pd.DataFrame(rows, columns=["offset_usd", "disagree_%"])
    best = curve.loc[curve["disagree_%"].idxmin()]
    zero = curve.loc[curve["offset_usd"] == 0, "disagree_%"].iloc[0]
    print("\nB. Settlement-implied basis (offset that best reproduces Kalshi's YES/NO results)")
    print(f"   best offset: {best['offset_usd']:+.0f} USD  -> disagreement {best['disagree_%']:.2f}% "
          f"(vs {zero:.2f}% with no offset)")
    near = curve[(curve["offset_usd"] >= best["offset_usd"] - 10) & (curve["offset_usd"] <= best["offset_usd"] + 10)]
    print(near.round(2).to_string(index=False))

    med = m["basis_open"].median()
    print("\n" + "=" * 70)
    print(f"Direct (A) median basis:        {med:+.1f} USD")
    print(f"Settlement-implied (B) basis:   {best['offset_usd']:+.0f} USD")
    print("=" * 70)
    print("If both are near zero, basis is not your problem. If both are clearly the same "
          "non-zero number, test it:\n    python btc_backtest.py --spot-offset "
          f"{med:.0f}\n    python backtest_breakdown.py   (look at the YES vs NO rows)")


if __name__ == "__main__":
    main()
