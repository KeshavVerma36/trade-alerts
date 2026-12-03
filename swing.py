import math
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from research import UNIVERSE

BASE = Path(__file__).resolve().parent
CACHE = BASE / "data"
START = "2010-01-01"
SPLIT = pd.Timestamp("2018-01-01")

BROKERS = {
    "groww": {"brk_pct": 0.1, "brk_min": 5.0, "brk_max": 20.0, "dp": 20.0},
    "zero_brokerage": {"brk_pct": 0.0, "brk_min": 0.0, "brk_max": 0.0, "dp": 13.0},
}


def load(refresh=False):
    CACHE.mkdir(exist_ok=True)
    path = CACHE / "daily.pkl"
    if path.exists() and not refresh:
        return pickle.loads(path.read_bytes())
    import yfinance as yf

    tickers = [f"{s}.NS" for s in UNIVERSE] + ["NIFTYBEES.NS", "^NSEI"]
    df = yf.download(tickers, start="2008-01-01", progress=False, group_by="ticker", auto_adjust=True, threads=True)
    df.index = pd.to_datetime(df.index).tz_localize(None)
    path.write_bytes(pickle.dumps(df))
    return df


def cost(buy, sell, b):
    def brk(v):
        return min(max(v * b["brk_pct"] / 100, b["brk_min"]), b["brk_max"]) if b["brk_max"] else 0.0

    br = brk(buy) + brk(sell)
    exch = (buy + sell) * 0.0000297
    sebi = (buy + sell) * 0.000001
    dp = b["dp"] if sell >= 100 else 0.0
    return br + exch + sebi + (buy + sell) * 0.001 + buy * 0.00015 + dp + 0.18 * (br + exch + sebi + dp)


def rsi(close, n):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def indicators(d):
    c = d["Close"]
    return pd.DataFrame({
        "open": d["Open"], "close": c, "high": d["High"], "low": d["Low"], "vol": d["Volume"],
        "sma5": c.rolling(5).mean(), "sma50": c.rolling(50).mean(), "sma200": c.rolling(200).mean(),
        "rsi2": rsi(c, 2), "hh55": d["High"].rolling(55).max().shift(1), "ll20": d["Low"].rolling(20).min().shift(1),
        "hh252": d["High"].rolling(252).max().shift(1), "vol50": d["Volume"].rolling(50).mean().shift(1),
        "mom126": c / c.shift(126) - 1, "ret3": c / c.shift(3) - 1,
        "down3": (c < c.shift(1)) & (c.shift(1) < c.shift(2)) & (c.shift(2) < c.shift(3)),
    })


def rsi2_entry(x, i):
    return x.close[i] > x.sma200[i] and x.rsi2[i] < 10, -x.rsi2[i]


def rsi2_exit(x, i, k, peak):
    return x.close[i] > x.sma5[i] or i - k >= 10


def donchian_entry(x, i):
    return x.close[i] > x.hh55[i] and x.close[i] > x.sma200[i], x.mom126[i]


def donchian_exit(x, i, k, peak):
    return x.close[i] < x.ll20[i]


def cross_entry(x, i):
    return x.sma50[i] > x.sma200[i] and x.sma50[i - 1] <= x.sma200[i - 1], x.mom126[i]


def cross_exit(x, i, k, peak):
    return x.sma50[i] < x.sma200[i]


def high52_entry(x, i):
    return x.close[i] > x.hh252[i] and x.vol[i] > 1.5 * x.vol50[i], x.vol[i] / x.vol50[i]


def high52_exit(x, i, k, peak):
    return x.close[i] < 0.9 * peak or x.close[i] < x.sma50[i]


def dip_entry(x, i):
    return x.close[i] > x.sma200[i] and bool(x.down3[i]), -x.ret3[i]


def dip_exit(x, i, k, peak):
    return i - k >= 5


def momentum_entry(x, i):
    return bool(x.month_end[i]) and x.rank[i] == 1 and x.close[i] > x.sma200[i], x.mom126[i]


def momentum_exit(x, i, k, peak):
    return bool(x.month_end[i]) and (x.rank[i] > 3 or x.close[i] < x.sma200[i])


STRATEGIES = {
    "rsi2 pullback": (rsi2_entry, rsi2_exit),
    "55-day breakout": (donchian_entry, donchian_exit),
    "50/200 cross": (cross_entry, cross_exit),
    "52-week high": (high52_entry, high52_exit),
    "3-day dip": (dip_entry, dip_exit),
    "monthly momentum": (momentum_entry, momentum_exit),
}


class Arrays:
    def __init__(self, df):
        self.index = df.index
        for col in df.columns:
            setattr(self, col, df[col].to_numpy())


def trades_for(sym, x, entry, exit_):
    out = []
    n = len(x.index)
    start = np.searchsorted(x.index, pd.Timestamp(START))
    i = max(start, 252)
    while i < n - 2:
        ok, score = entry(x, i)
        if not ok or np.isnan(x.open[i + 1]):
            i += 1
            continue
        k = i + 1
        px = x.open[k]
        peak = x.close[k]
        j = k
        while j < n - 1:
            peak = max(peak, x.close[j])
            if exit_(x, j, k, peak):
                break
            j += 1
        out.append({
            "symbol": sym, "entry_date": x.index[k], "entry": px, "exit_date": x.index[min(j + 1, n - 1)],
            "exit": x.open[min(j + 1, n - 1)], "score": score, "days": j + 1 - k,
        })
        i = j + 1
    return out


def build(df):
    data = {}
    for s in UNIVERSE:
        t = f"{s}.NS"
        if t not in df.columns.get_level_values(0):
            continue
        d = df[t].dropna(subset=["Close", "Open"])
        if len(d) > 400:
            data[s] = indicators(d)
    mom = pd.DataFrame({s: x["mom126"] for s, x in data.items()})
    rank = mom.rank(axis=1, ascending=False)
    month_end = pd.Series(mom.index, index=mom.index).dt.month != pd.Series(mom.index, index=mom.index).shift(-1).dt.month
    for s, x in data.items():
        x["rank"] = rank[s].reindex(x.index)
        x["month_end"] = month_end.reindex(x.index).fillna(False)
    return {s: Arrays(x) for s, x in data.items()}


def net_pct(t, size, broker):
    qty = max(1, math.floor(size / t["entry"]))
    buy, sell = qty * t["entry"], qty * t["exit"]
    return ((sell - buy) - cost(buy, sell, broker)) / buy * 100


def portfolio(trades, capital, broker):
    cash = capital
    free = pd.Timestamp.min
    curve = []
    taken = 0
    for t in trades.sort_values(["entry_date", "score"], ascending=[True, False]).itertuples():
        if t.entry_date < free or t.entry > cash:
            continue
        qty = math.floor(cash / t.entry)
        buy, sell = qty * t.entry, qty * t.exit
        cash += sell - buy - cost(buy, sell, broker)
        free = t.exit_date
        curve.append(cash)
        taken += 1
        if cash <= 0:
            break
    peak, dd = capital, 0.0
    for v in curve:
        peak = max(peak, v)
        dd = max(dd, 1 - v / peak)
    return cash, dd, taken


def cagr(start_value, end_value, years):
    return ((end_value / start_value) ** (1 / years) - 1) * 100 if end_value > 0 else -100.0


def main(refresh=False):
    df = load(refresh)
    arrays = build(df)
    bees = df["NIFTYBEES.NS"].dropna(subset=["Close"])
    bees = bees[bees.index >= START]
    years = (bees.index[-1] - bees.index[0]).days / 365.25
    bench = cagr(bees["Open"].iloc[0], bees["Close"].iloc[-1], years)
    print(f"{len(arrays)} stocks, {bees.index[0].date()} to {bees.index[-1].date()} ({years:.1f} years)")
    print(f"benchmark: Nifty ETF buy-and-hold CAGR {bench:.1f}%/year\n")
    print(f"{'strategy':18s} {'trades':>6s} {'win%':>5s} {'avg gross':>9s} {'days':>5s} | "
          f"{'net/trade at Rs1k groww':>23s} {'Rs1k zero-brk':>13s} {'Rs10k groww':>11s} {'Rs1L groww':>10s} | "
          f"{'gross 2010-17':>13s} {'gross 2018+':>11s}")
    results = {}
    for name, (entry, exit_) in STRATEGIES.items():
        rows = []
        for s, x in arrays.items():
            rows += trades_for(s, x, entry, exit_)
        t = pd.DataFrame(rows)
        t["gross"] = (t.exit / t.entry - 1) * 100
        nets = {
            "1k_groww": t.apply(net_pct, axis=1, args=(1000, BROKERS["groww"])).mean(),
            "1k_zero": t.apply(net_pct, axis=1, args=(1000, BROKERS["zero_brokerage"])).mean(),
            "10k_groww": t.apply(net_pct, axis=1, args=(10000, BROKERS["groww"])).mean(),
            "1L_groww": t.apply(net_pct, axis=1, args=(100000, BROKERS["groww"])).mean(),
        }
        early = t[t.entry_date < SPLIT].gross.mean()
        late = t[t.entry_date >= SPLIT].gross.mean()
        print(f"{name:18s} {len(t):6d} {(t.gross > 0).mean() * 100:5.1f} {t.gross.mean():+8.2f}% {t.days.mean():5.1f} | "
              f"{nets['1k_groww']:+22.2f}% {nets['1k_zero']:+12.2f}% {nets['10k_groww']:+10.2f}% {nets['1L_groww']:+9.2f}% | "
              f"{early:+12.2f}% {late:+10.2f}%")
        results[name] = t
    print("\none stock at a time, compounding, Groww costs, CAGR / worst drawdown / trades taken:")
    for name, t in results.items():
        line = f"  {name:18s}"
        for cap in (1000, 10000, 100000):
            end, dd, n = portfolio(t, cap, BROKERS["groww"])
            line += f"   Rs{cap:>6d}: {cagr(cap, end, years):+6.1f}% dd {dd * 100:4.0f}% n={n:4d}"
        print(line)
    print(f"\n  benchmark Nifty ETF: {bench:+.1f}%/year")
    return results


if __name__ == "__main__":
    main(refresh="refresh" in sys.argv)
