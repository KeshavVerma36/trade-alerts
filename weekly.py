import logging
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

import model
import swing
from notify import Notifier

BASE = Path(__file__).resolve().parent
PICKS = BASE / "picks.csv"
H, K, FEATURES, CAPITAL = 5, 3, "base", 100000
COLS = ["signal_date", "symbol", "price", "score", "entry_date", "exit_date", "ret", "net_ret", "nifty_ret"]


def train_and_pick(data):
    X = model.feature_sets(data)[FEATURES]
    target = data[f"fwd{H}"]
    tr = target.notna()
    excess = target - target.groupby(level="date").transform("mean")
    m = HistGradientBoostingRegressor(max_iter=300, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=300,
                                      l2_regularization=1.0, random_state=0)
    m.fit(data.loc[tr, X], excess[tr].clip(-0.25, 0.25))
    last = data.index.get_level_values("date").max()
    today = data.xs(last, level="date")
    scores = pd.Series(m.predict(today[X]), index=today.index)
    return last, scores.nlargest(K)


def score(picks, opens, nifty):
    size = CAPITAL / K
    picks = picks.astype({"entry_date": object, "exit_date": object, "ret": float, "net_ret": float, "nifty_ret": float})
    for i, p in picks[picks.ret.isna()].iterrows():
        o = opens[p.symbol].dropna()
        after = o.index[o.index > pd.Timestamp(p.signal_date)]
        if len(after) <= H:
            continue
        entry, exit_ = after[0], after[H]
        ret = o[exit_] / o[entry] - 1
        n = nifty.reindex([entry, exit_]).ffill()
        picks.loc[i, ["entry_date", "exit_date"]] = [entry.date().isoformat(), exit_.date().isoformat()]
        picks.loc[i, "ret"] = ret
        picks.loc[i, "net_ret"] = ret - swing.cost(size, size * (1 + ret), swing.BROKERS["groww"]) / size
        picks.loc[i, "nifty_ret"] = n.iloc[1] / n.iloc[0] - 1
    return picks


def scorecard(picks):
    done = picks.dropna(subset=["ret"])
    if done.empty:
        return "Scorecard: no finished weeks yet, first result next week."
    weeks = done.groupby("signal_date").agg(model=("net_ret", "mean"), nifty=("nifty_ret", "mean"))
    total_m = (1 + weeks.model).prod() - 1
    total_n = (1 + weeks.nifty).prod() - 1
    beat = (weeks.model > weeks.nifty).sum()
    return (f"Scorecard after {len(weeks)} weeks: model {total_m * 100:+.1f}% after fees vs Nifty {total_n * 100:+.1f}%. "
            f"Beat Nifty in {beat} of {len(weeks)} weeks. Last week: model {weeks.model.iloc[-1] * 100:+.1f}%, "
            f"Nifty {weeks.nifty.iloc[-1] * 100:+.1f}%.")


def load_picks():
    if PICKS.exists():
        return pd.read_csv(PICKS, dtype={"entry_date": object, "exit_date": object})
    return pd.DataFrame(columns=COLS)


def main():
    logging.basicConfig(level=logging.INFO)
    data = model.build(horizons=(H,), keep_latest=True, refresh=True)
    raw = swing.load()
    opens = pd.DataFrame({s: raw[f"{s}.NS"]["Open"] for s in data.index.get_level_values("symbol").unique()})
    nifty = raw["NIFTYBEES.NS"]["Open"].dropna()
    closes = pd.DataFrame({s: raw[f"{s}.NS"]["Close"] for s in opens.columns})
    dry = "dry" in sys.argv
    picks = score(load_picks(), opens, nifty)
    last, top = train_and_pick(data)
    day = last.date().isoformat()
    if not (picks.signal_date == day).any():
        new = pd.DataFrame([{"signal_date": day, "symbol": s, "price": round(float(closes.at[last, s]), 2),
                             "score": round(float(v), 5)} for s, v in top.items()], columns=COLS)
        picks = pd.concat([picks, new], ignore_index=True) if len(picks) else new
    if not dry:
        picks.to_csv(PICKS, index=False)
    lines = [f"Weekly picks from {day} close (live trial, not advice):"]
    for s in top.index:
        lines.append(f"- {s} near Rs{closes.at[last, s]:.2f}")
    lines.append(f"Plan: buy at next open, sell at the open {H} trading days later.")
    today = pd.Timestamp.now(tz="Asia/Kolkata").date()
    if (today - last.date()).days > 1 and today.weekday() < 5:
        lines.append(f"Warning: newest Yahoo data is from {day}, not today. Picks may be stale.")
    lines.append(scorecard(picks))
    text = "\n".join(lines)
    print(text)
    if not dry:
        Notifier({**os.environ, "DESKTOP_ALERTS": "0"}).send("[WEEKLY] " + text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
