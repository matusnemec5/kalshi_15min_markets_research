"""
Rebuild the README charts from the result tables.

    python charts/make_charts.py

Writes light and dark versions of each chart next to this script.
"""

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

HERE = Path(__file__).resolve().parent
RESULTS = HERE.parent / "results"

THEMES = {
    "light": {"text": "#191919", "muted": "#666666", "grid": "#e4e4e4",
              "s1": "#257de0", "s2": "#f47230"},
    "dark":  {"text": "#efefef", "muted": "#9c9c9c", "grid": "#333333",
              "s1": "#338ced", "s2": "#e76624"},
}


def style_axes(ax, t):
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(t["muted"])
    ax.tick_params(colors=t["muted"], labelsize=10, length=0)
    ax.yaxis.grid(True, color=t["grid"], linewidth=0.8)
    ax.set_axisbelow(True)


def margin_chart(theme: str):
    """Win rate minus break-even win rate, for each way of testing the strategy."""
    t = THEMES[theme]
    summary = pd.read_csv(RESULTS / "summary.csv")
    rows = summary[summary["chart_label"].notna()]
    fig, ax = plt.subplots(figsize=(8, 4.2), dpi=160)
    fig.patch.set_alpha(0)
    ax.set_facecolor("none")
    x = range(len(rows))
    bars = ax.bar(x, rows["margin_pts"], width=0.55, color=t["s1"], zorder=2)
    ax.axhline(0, color=t["muted"], linewidth=1, zorder=3)
    for b, v in zip(bars, rows["margin_pts"]):
        y = v + (0.35 if v >= 0 else -0.35)
        ax.text(b.get_x() + b.get_width() / 2, y, f"{v:+.1f}", ha="center",
                va="bottom" if v >= 0 else "top", color=t["text"], fontsize=11, fontweight="bold")
    ax.set_xticks(list(x))
    ax.set_xticklabels(rows["chart_label"].str.replace("\\n", "\n", regex=False), color=t["text"], fontsize=10)
    ax.set_ylabel("Points above break-even", color=t["muted"], fontsize=10)
    ax.set_ylim(min(rows["margin_pts"].min() - 1.5, -5), rows["margin_pts"].max() + 1.8)
    style_axes(ax, t)
    ax.set_title("Only the demo account showed an edge (BTC, 15-minute markets)",
                 color=t["text"], fontsize=12, loc="left", pad=12)
    fig.tight_layout()
    fig.savefig(HERE / f"margin_vs_breakeven_{theme}.png", transparent=True)
    plt.close(fig)


def cumulative_chart(theme: str):
    """Cumulative profit per contract, trade by trade: demo week vs real money."""
    t = THEMES[theme]
    series = [("Demo account", "demo_trades_nov25_dec01.csv", t["s1"]),
              ("Real money", "real_trades_dec02_dec08.csv", t["s2"])]
    fig, ax = plt.subplots(figsize=(8, 4.2), dpi=160)
    fig.patch.set_alpha(0)
    ax.set_facecolor("none")
    for name, file, color in series:
        d = pd.read_csv(RESULTS / file)
        cum = (d["net_pnl"] / d["contracts"]).cumsum()  # $ if buying 1 contract per trade
        n = range(1, len(cum) + 1)
        ax.plot(n, cum, color=color, linewidth=2, label=name, zorder=3)
        ax.text(len(cum) + 2, cum.iloc[-1], f"{name}\n{'+' if cum.iloc[-1] >= 0 else '-'}${abs(cum.iloc[-1]):.2f}", color=t["text"],
                fontsize=10, va="center")
    ax.axhline(0, color=t["muted"], linewidth=1, zorder=2)
    ax.set_xlabel("Trade number", color=t["muted"], fontsize=10)
    ax.set_ylabel("Cumulative profit, 1 contract per trade ($)", color=t["muted"], fontsize=10)
    ax.set_xlim(0, 175)
    style_axes(ax, t)
    ax.set_title("Same bot, same rule: demo fills vs real fills",
                 color=t["text"], fontsize=12, loc="left", pad=12)
    fig.tight_layout()
    fig.savefig(HERE / f"demo_vs_real_{theme}.png", transparent=True)
    plt.close(fig)


if __name__ == "__main__":
    for theme in THEMES:
        margin_chart(theme)
        cumulative_chart(theme)
    print("Charts written to", HERE)
