import sys

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

import swing
from research import UNIVERSE

PUMP = 0.05


def panel(df, keep_latest=False):
    names = [s for s in UNIVERSE if f"{s}.NS" in df.columns.get_level_values(0)]
    get = lambda col: pd.DataFrame({s: df[f"{s}.NS"][col] for s in names})
    o, h, l, c, v = get("Open"), get("High"), get("Low"), get("Close"), get("Volume")
    n = df["^NSEI"]["Close"].reindex(c.index).ffill()
    r = c.pct_change(fill_method=None)
    feats = {}
    for k in (1, 2, 3, 5, 10, 20, 60, 120):
        feats[f"ret{k}"] = c / c.shift(k) - 1
    for k in (5, 20, 60):
        feats[f"vol{k}"] = r.rolling(k).std()
    tr = pd.concat([(h - l), (h - c.shift()).abs(), (l - c.shift()).abs()]).groupby(level=0).max()
    feats["atr14"] = tr.rolling(14).mean() / c
    for k in (1, 5):
        feats[f"volr{k}"] = v.rolling(k).mean() / v.rolling(20).mean().shift(k)
    feats["volr_60"] = v / v.rolling(60).mean().shift(1)
    feats["from_hi52"] = c / h.rolling(252).max() - 1
    feats["from_lo52"] = c / l.rolling(252).min() - 1
    feats["from_hi20"] = c / h.rolling(20).max() - 1
    for k in (10, 20, 50, 200):
        feats[f"sma{k}"] = c / c.rolling(k).mean() - 1
    feats["rsi2"] = c.apply(lambda s: swing.rsi(s, 2))
    feats["rsi14"] = c.apply(lambda s: swing.rsi(s, 14))
    feats["gap"] = o / c.shift() - 1
    feats["intraday"] = c / o - 1
    feats["close_pos"] = (c - l) / (h - l).replace(0, np.nan)
    feats["upper_wick"] = (h - np.maximum(o, c)) / c
    feats["lower_wick"] = (np.minimum(o, c) - l) / c
    feats["range"] = (h - l) / c
    feats["pumps60"] = (r >= PUMP).astype(float).rolling(60).sum()
    feats["dumps60"] = (r <= -PUMP).astype(float).rolling(60).sum()
    feats["up_days5"] = (r > 0).astype(float).rolling(5).sum()
    feats["rank_ret1"] = feats["ret1"].rank(axis=1, pct=True)
    feats["rank_ret5"] = feats["ret5"].rank(axis=1, pct=True)
    feats["rank_volr1"] = feats["volr1"].rank(axis=1, pct=True)
    feats["rank_ret20"] = feats["ret20"].rank(axis=1, pct=True)
    feats["log_price"] = np.log(c)
    feats["log_turnover"] = np.log((c * v.rolling(20).mean()).replace(0, np.nan))
    market = {
        "mkt_ret1": n.pct_change(fill_method=None), "mkt_ret5": n / n.shift(5) - 1, "mkt_ret20": n / n.shift(20) - 1,
        "mkt_vol20": n.pct_change(fill_method=None).rolling(20).std(), "mkt_sma200": n / n.rolling(200).mean() - 1,
        "breadth": (r > 0).mean(axis=1), "dow": pd.Series(c.index.dayofweek, index=c.index).astype(float),
    }
    for k, s in market.items():
        feats[k] = pd.DataFrame({name: s for name in names}, index=c.index)
    nxt = c.shift(-1) / c - 1
    feats["target"] = nxt
    long = pd.concat({k: f.stack(future_stack=True) for k, f in feats.items()}, axis=1)
    long.index.names = ["date", "symbol"]
    long = long.dropna(subset=["ret120", "sma200", "volr_60", "from_hi52"] + ([] if keep_latest else ["target"]))
    return long[long.index.get_level_values("date") >= "2011-01-01"]


def evaluate(day_scores, label):
    g = day_scores.groupby(level="date")
    top1 = day_scores.loc[g["score"].idxmax()]
    top3 = day_scores[g["score"].rank(ascending=False, method="first") <= 3]
    line = f"{label:30s}"
    for name, t in (("top1", top1), ("top3", top3)):
        line += (f" | {name}: pump {(t.target >= PUMP).mean() * 100:5.2f}%  crash {(t.target <= -PUMP).mean() * 100:5.2f}%"
                 f"  avg {t.target.mean() * 100:+.3f}%")
    print(line)
    return top1


def main(first_test=2019):
    df = swing.load()
    data = panel(df)
    X = [col for col in data.columns if col != "target"]
    years = data.index.get_level_values("date").year
    print(f"{len(data):,} stock-days, {len(X)} signals per stock, pump = next day close +{PUMP * 100:.0f}% or more")
    print(f"base rate: {(data.target >= PUMP).mean() * 100:.2f}% of stock-days pump\n")
    out = []
    for y in range(first_test, years.max() + 1):
        train, test = data[years < y], data[years == y]
        if test.empty:
            continue
        model = HistGradientBoostingClassifier(max_iter=300, learning_rate=0.05, max_leaf_nodes=31,
                                               min_samples_leaf=200, l2_regularization=1.0, random_state=0)
        model.fit(train[X], train.target >= PUMP)
        t = test[["target"]].copy()
        t["score"] = model.predict_proba(test[X])[:, 1]
        t["rule"] = test["ret1"]
        out.append(t)
        print(f"  trained on 2011-{y - 1}, tested on {y}: {len(test):,} stock-days")
    res = pd.concat(out)
    print(f"\nunseen years {first_test}-{years.max()}, one pick per day (top1) or three (top3):")
    evaluate(res.rename(columns={"score": "x", "rule": "score"}), "simple rule: top gainer")
    top1 = evaluate(res, "ML pump finder")
    rand = res.assign(score=np.random.default_rng(0).random(len(res)))
    evaluate(rand, "random pick")
    print("\nML top pick by year (pump rate / avg next day):")
    by = top1.groupby(top1.index.get_level_values("date").year).target
    for y, s in by:
        print(f"  {y}: pump {(s >= PUMP).mean() * 100:5.2f}%  avg {s.mean() * 100:+.3f}%  ({len(s)} days)")
    for cut in (0.10, 0.15, 0.20):
        sure = res[res.score >= cut]
        if len(sure):
            print(f"only when model >= {cut:.0%} sure: {len(sure)} picks, pump {(sure.target >= PUMP).mean() * 100:.1f}%, "
                  f"crash {(sure.target <= -PUMP).mean() * 100:.1f}%, avg {sure.target.mean() * 100:+.2f}%")
    return res


def direction(first_test=2019):
    from sklearn.ensemble import HistGradientBoostingRegressor

    data = panel(swing.load())
    X = [col for col in data.columns if col != "target"]
    years = data.index.get_level_values("date").year
    excess = data.target - data.groupby(level="date").target.transform("mean")
    out = []
    for y in range(first_test, years.max() + 1):
        tr, te = years < y, years == y
        model = HistGradientBoostingRegressor(max_iter=300, learning_rate=0.05, max_leaf_nodes=31,
                                              min_samples_leaf=300, l2_regularization=1.0, random_state=0)
        model.fit(data.loc[tr, X], excess[tr].clip(-0.1, 0.1))
        t = data.loc[te, ["target"]].copy()
        t["score"] = model.predict(data.loc[te, X])
        out.append(t)
    res = pd.concat(out)
    evaluate(res, "ML direction model")
    top1 = res[res.groupby(level="date").score.rank(ascending=False, method="first") <= 1]
    for y, s in top1.groupby(top1.index.get_level_values("date").year).target:
        print(f"  {y}: top pick avg {s.mean() * 100:+.3f}%  win {(s > 0).mean() * 100:.1f}%")
    return res


if __name__ == "__main__":
    if "direction" in sys.argv:
        direction()
    else:
        main(*(int(a) for a in sys.argv[1:2] if a.isdigit()))
