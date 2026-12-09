# Testing a 15-minute crypto strategy on Kalshi: backtest, demo, and real money

I designed, backtested and live-traded a rule-based strategy for Kalshi's 15-minute Bitcoin and Ethereum prediction markets, then tested it with real money. **It was not profitable.** This repository documents how I tested it, the mistakes I found in my own tooling along the way, and why the demo account made the strategy look far better than it was.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/margin_vs_breakeven_dark.png">
  <img alt="Win rate minus break-even win rate: backtest 90 days -1.1 points, backtest same week +0.1, demo same week +8.9, real money -3.9" src="charts/margin_vs_breakeven_light.png">
</picture>

**Key results**

- **Backtest (BTC, 90 days, 1,975 trades):** lost money before fees. Win rate 89.6% against 90.7% needed to break even.
- **Demo account (1 week, 115 trades):** +$312, won 95.4% against 86.5% needed. It looked like a strong edge.
- **Real money (1 week, 146 trades):** −$11, won 83.5% against 87.3% needed. That lines up with the backtest, not the demo.
- **ETH backtest:** +$327 over 90 days, but every dollar of it came from September. From October on it lost $32.

Win rates above are weighted by number of contracts, which is what break-even depends on.

---

## The markets

Each Kalshi 15-minute crypto market asks whether BTC (or ETH) will be above its starting price ("target") when the 15 minutes end. A YES contract pays $1 if so, otherwise $0. You can buy YES or NO at any time while the market is open. The price is the market's implied probability.

## The strategy

Near the end of a market, if the price is far from the target relative to normal volatility, bet that it stays on that side:

```
threshold = (90-day average absolute 1-minute price move) x (minutes remaining)

if |spot - target| > threshold, with < 9 minutes left (6 for ETH) and price <= $0.95:
    buy the side the price is currently on (YES if above target, NO if below)
```

Most trades are therefore bought at 85–95¢. You win small amounts often and lose about 90¢ when wrong, so **profit depends on beating the break-even win rate by a percentage point or two.** That makes the strategy very sensitive to fees, fill prices and testing mistakes.

## How I tested it

| Stage | What it measures | Tool |
|---|---|---|
| 1. Backtest | Rule applied to 90 days of Kalshi 1-minute quotes and Coinbase spot data | `backtest/btc_backtest.py`, `eth_backtest.py` |
| 2. Breakdown | Where profit/loss comes from: by week, price, time left, volatility, session | `backtest/backtest_breakdown.py` |
| 3. Demo account | Automated bot trading Kalshi's demo exchange | `bots/btc_trader.py` (demo mode) |
| 4. Production dry run | Same bot reading real prices but sending no orders, compared signal-by-signal with demo | `bots/btc_trader.py` + `analysis/` |
| 5. Real money | Small real positions (~$1.50 per trade) | `bots/btc_trader.py` (production mode) |
| 6. Reconciliation | Turning exchange exports into per-trade tables and comparing stages | `analysis/analyze_kalshi_export.py` |

## Mistakes I found (and fixed) in my own testing

These were the most valuable part of the project. Each one made results look better than reality.

1. **Look-ahead bias (one minute of future data).** Coinbase stamps 1-minute candles with the minute's start time, but the closing price is only known at the end. Without shifting timestamps by 60 seconds, every decision secretly uses the next minute's price. On synthetic data with fairly priced markets, this alone raised the win rate from 92.7% to 98.4% and the edge per contract from +2.5¢ to +16.3¢. An earlier version of my backtest reported ~96% wins, and this kind of leak is the most likely explanation. The backtest now shifts timestamps and has a `--lookahead-test` flag that deliberately re-introduces the bug, to show how much it inflates results.
2. **Understated fees.** The ETH backtest used a 5% fee rate. Kalshi's standard taker formula is `0.07 × contracts × price × (1 − price)`, rounded up per order, and fees on my demo fills matched it to within 2%. When the edge is 1 point, that difference matters.
3. **Resting orders get picked off (adverse selection).** In demo, limit orders that sat on the book and filled later at the 0.95 cap lost money (−$44 on 20 trades), while immediate fills made +$356 on 95 trades. A resting buy at 95¢ mostly fills when the market moves against you. The bot was changed to immediate-or-cancel orders.
4. **How the entry minute is chosen changes the trades.** "Wait for a later minute where the price drops into range" sounds harmless but selects moments when the market sees extra risk. Both rules are in the backtest (`--entry-rule first|any`) so they can be compared.
5. **Data gaps inflating volatility.** A missing Coinbase minute was counted as one oversized 1-minute move, which made the threshold stricter than in the live bot. Moves are now counted only between consecutive minutes, matching the bot.

## Results

### BTC: the market already prices what the rule knows

In the 90-day backtest, the actual win rate in every price range was close to the price paid. That means the market's prices were already about right, and the rule added little information. Before fees the backtest lost $174 on $30,033 of contracts; fees made it −$385.

For the week the demo bot traded (Nov 25 – Dec 1), the backtest on real Kalshi quotes broke even (+$2, 86 trades), while the demo account made +$312 (115 trades). The demo bot paid 85.9¢ on average versus 91.3¢ in the backtest, and its cheapest entries won 16 out of 16.

### Demo vs real money

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="charts/demo_vs_real_dark.png">
  <img alt="Cumulative profit buying one contract per trade: demo rises to +$10.98 over 115 trades, real money falls to -$5.60 over 146 trades" src="charts/demo_vs_real_light.png">
</picture>

| By entry price | Demo (Nov 25 – Dec 1) | Real money (Dec 2 – 8) |
|---|---|---|
| Up to 80¢ | 16 trades, **100%** won, +$211 | 31 trades, **67.7%** won, −$6.09 |
| 80–90¢ | 37 trades, 94.6% won, +$70 | 56 trades, 85.7% won, −$1.56 |
| 90–93¢ | 26 trades, 100% won, +$59 | 35 trades, 88.6% won, −$2.37 |
| 93–95¢ | 36 trades, 94.4% won, −$29 | 24 trades, 91.7% won, −$1.01 |

The cheap entries that made most of the demo profit won 67.7% with real money, close to the ~65% the backtest showed for that price range. My interpretation: the demo exchange's thin order book offered prices the real market doesn't, or offers only when they're priced correctly. A production dry run on Dec 2 matched demo signal-for-signal (same market and side in 26 of 26 cases, median 0.2 seconds apart, similar prices), so the bot itself behaved the same. What changed was what the fills were worth.

The demo and real-money weeks are different weeks, so some of the gap is ordinary variance. The real-money result alone (146 trades, −3.9 points, standard error 3.1 points) isn't conclusive. But the backtest, the price breakdown and the real fills all point the same way.

### ETH: a promising total that faded

| ETH backtest | Trades | Net |
|---|---|---|
| Full 90 days | 1,239 | +$327 |
| Sep 4 – Oct 4 | 598 | +$359 (5 of 5 weeks positive) |
| Oct 5 – Dec 3 | 641 | −$32 (3 of 9 weeks positive) |

ETH trades priced 93–95¢ stayed profitable after October (+$132, 227 trades). That is consistent with the favorite–longshot bias, where markets slightly underprice heavy favorites. But the same price range on BTC was roughly break-even over the same period (+$15, 410 trades), and the range was chosen after seeing the data, so I treat it as an unconfirmed hypothesis.

All headline numbers are in [`results/summary.csv`](results/summary.csv), and the per-trade demo and real-money tables are in `results/`.

## What I took away

- A backtest is only as honest as its timestamps. A one-minute leak can turn a losing strategy into a 96% winner.
- Demo exchanges are useful for testing code, not for estimating profit.
- In a liquid, bot-heavy market, publicly available signals (distance, time, volatility) are already in the price. A real edge would more likely come from execution speed or settlement mechanics than from tuning a threshold.
- Set the stopping rule before risking money, and test with a size small enough that being wrong is cheap. This one cost about $11.

## Repository layout

```
backtest/
  btc_backtest.py          BTC backtest (date windows, fixed sizing, execution sweep, look-ahead test)
  eth_backtest.py          ETH backtest
  backtest_breakdown.py    profit/loss by week, price, time left, volatility regime, session, side
  basis_check.py           Coinbase vs Kalshi reference-price offset
analysis/
  analyze_kalshi_export.py Kalshi activity export -> per-market table + summaries
  reconcile_live_vs_backtest.py   matches live trades to backtest trades by market
bots/
  btc_trader.py            live bot (demo by default; real money behind several explicit switches)
  eth_trader.py            ETH version
  env.*.example            settings templates (no secrets)
results/                   summary and per-trade result tables
charts/                    README charts and the script that builds them
```

## Running it

```bash
pip install -r requirements.txt

# backtests (download Kalshi + Coinbase history on the first run, then use local caches)
python backtest/btc_backtest.py --days 90
python backtest/btc_backtest.py --start 2026-11-25 --end 2026-12-01 --fixed-contracts 40.81
python backtest/btc_backtest.py --days 90 --lookahead-test     # deliberately leaky, for comparison
python backtest/backtest_breakdown.py --from 2026-10-05

# analyse a Kalshi activity export
python analysis/analyze_kalshi_export.py Kalshi-Recent-Activity.csv --from 2026-12-02 --out trades.csv

# rebuild charts
python charts/make_charts.py
```

The bots need a Kalshi API key and run on the **demo** exchange unless every real-money switch is set, including typing a confirmation phrase at startup. See the docstring at the top of `bots/btc_trader.py`.

## Limitations

- Kalshi's historical data is 1-minute candles, not full order books, so backtest fills are approximations.
- Spot prices come from Coinbase, while Kalshi settles on the CF Benchmarks index.
- The live tests are one week each, with small position sizes.

## Disclaimer

This is a personal research project, not investment advice. The strategy lost money with real funds.
