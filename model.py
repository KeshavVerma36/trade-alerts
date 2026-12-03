import pickle
import sys

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

import pump
import swing

CACHE = swing.CACHE
TUNE = range(2019, 2025)
FINAL = range(2025, 2027)
GLOBAL = {
    "spx": "^GSPC", "nasdaq": "^IXIC", "nikkei": "^N225", "hangseng": "^HSI", "crude": "CL=F",
    "gold": "GC=F", "usdinr": "USDINR=X", "us10y": "^TNX", "indiavix": "^INDIAVIX",
}
SECTORS = {
    "bank": "HDFCBANK ICICIBANK SBIN KOTAKBANK AXISBANK BANKBARODA PNB CANBK UNIONBANK IDFCFIRSTB YESBANK INDUSINDBK FEDERALBNK BANKINDIA",
    "finance": "BAJFINANCE BAJAJFINSV HDFCLIFE SBILIFE LICI JIOFIN RECLTD PFC IRFC CHOLAFIN SHRIRAMFIN",
    "it": "INFY TCS HCLTECH WIPRO TECHM",
    "energy": "RELIANCE ONGC BPCL IOC GAIL HINDPETRO PETRONET COALINDIA ADANIENT",
    "power": "NTPC POWERGRID TATAPOWER NHPC ADANIPOWER SUZLON",
    "metal": "TATASTEEL JSWSTEEL HINDALCO VEDL SAIL NMDC",
    "auto": "MARUTI M&M BAJAJ-AUTO EICHERMOT HEROMOTOCO TVSMOTOR ASHOKLEY MOTHERSON",
    "pharma": "SUNPHARMA DRREDDY CIPLA DIVISLAB APOLLOHOSP LUPIN",
    "consumer": "ITC HINDUNILVR NESTLEIND BRITANNIA DABUR GODREJCP TATACONSUM VBL ASIANPAINT PIDILITIND TITAN TRENT ETERNAL INDHOTEL IRCTC INDIGO",
    "capital": "LT BHEL HAL BEL SIEMENS HAVELLS POLYCAB ADANIPORTS ULTRACEMCO GRASIM AMBUJACEM DLF",
    "telecom": "BHARTIARTL IDEA",
}
SECTOR_OF = {s: k for k, v in SECTORS.items() for s in v.split()}


def load_global(refresh=False):
    path = CACHE / "global.pkl"
    if path.exists() and not refresh:
        return pickle.loads(path.read_bytes())
    import yfinance as yf

    df = yf.download(list(GLOBAL.values()), start="2008-01-01", progress=False, group_by="ticker",
                     auto_adjust=True, threads=True)
    df.index = pd.to_datetime(df.index).tz_localize(None)
    out = pd.DataFrame({k: df[t]["Close"] for k, t in GLOBAL.items() if t in df.columns.get_level_values(0)})
    path.write_bytes(pickle.dumps(out))
    return out


def build(horizons=(1, 5, 20), keep_latest=False, refresh=False):
    df = swing.load(refresh)
    base = pump.panel(df, keep_latest).drop(columns=["target"])
    names = sorted(base.index.get_level_values("symbol").unique())
    get = lambda col: pd.DataFrame({s: df[f"{s}.NS"][col] for s in names})
    o, c = get("Open"), get("Close")
    dates = c.index
    r1, r5, r20 = c.pct_change(fill_method=None), c / c.shift(5) - 1, c / c.shift(20) - 1
    sec = pd.Series({s: SECTOR_OF.get(s, "other") for s in names})
    extra = {}
    for k, r in (("1", r1), ("5", r5), ("20", r20)):
        s_mean = r.T.groupby(sec).transform("mean").T
        extra[f"sector_ret{k}"] = s_mean
        extra[f"vs_sector{k}"] = r - s_mean
        means = r.T.groupby(sec).mean().T
        ranks = means.rank(axis=1, pct=True)
        extra[f"sector_rank{k}"] = pd.DataFrame({s: ranks[sec[s]] for s in names}, index=dates)
    g = load_global(refresh)
    before = g.reindex(dates - pd.Timedelta(days=1), method="ffill")
    before.index = dates
    prev = g.reindex(dates - pd.Timedelta(days=2), method="ffill")
    prev.index = dates
    for k in g.columns:
        chg = before[k] / prev[k] - 1 if k != "indiavix" else before[k]
        extra[f"g_{k}"] = pd.DataFrame({s: chg for s in names}, index=dates)
        if k != "indiavix":
            w = g[k].reindex(dates - pd.Timedelta(days=1), method="ffill")
            w.index = dates
            extra[f"g_{k}_5d"] = pd.DataFrame({s: w / w.shift(5) - 1 for s in names}, index=dates)
    for h in horizons:
        fwd = o.shift(-1 - h) / o.shift(-1) - 1
        extra[f"fwd{h}"] = fwd
    ext = pd.concat({k: f.stack(future_stack=True) for k, f in extra.items()}, axis=1)
    ext.index.names = ["date", "symbol"]
    data = base.join(ext, how="left")
    data["sector"] = data.index.get_level_values("symbol").map(lambda s: list(SECTORS).index(SECTOR_OF.get(s, "it")))
    return data


def feature_sets(data):
    targets = [c for c in data.columns if c.startswith("fwd")]
    allx = [c for c in data.columns if c not in targets]
    base = [c for c in allx if not c.startswith(("sector", "vs_sector", "g_"))]
    return {"base": base, "base+sector": [c for c in allx if not c.startswith("g_")], "all": allx}


def predict(data, X, h, years):
    yrs = data.index.get_level_values("date").year
    target = f"fwd{h}"
    out = []
    for y in years:
        tr = (yrs < y) & data[target].notna()
        dates = data.index.get_level_values("date")
        cutoff = dates[yrs == y].min() - pd.Timedelta(days=int(h * 1.6) + 3)
        tr &= dates < cutoff
        te = yrs == y
        if not te.any():
            continue
        excess = data[target] - data.groupby(level="date")[target].transform("mean")
        m = HistGradientBoostingRegressor(max_iter=300, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=300,
                                          l2_regularization=1.0, random_state=0)
        m.fit(data.loc[tr, X], excess[tr].clip(-0.25, 0.25))
        t = data.loc[te, [target]].rename(columns={target: "fwd"})
        t["score"] = m.predict(data.loc[te, X])
        out.append(t)
    return pd.concat(out)


def simulate(pred, h, k, capital=100000.0, tax=0.20):
    dates = sorted(pred.index.get_level_values("date").unique())
    rebal = dates[::h]
    value = capital
    held = set()
    yearly = {}
    start_of_year = value
    year = rebal[0].year
    rets = []
    for d in rebal:
        if d.year != year:
            gain = value - start_of_year
            if gain > 0:
                value -= gain * tax
            yearly[year] = value / start_of_year - 1
            start_of_year, year = value, d.year
        day = pred.xs(d, level="date").dropna(subset=["fwd"])
        if len(day) < k:
            continue
        pick = day.nlargest(k, "score")
        size = value / k
        fees = sum(swing.cost(size, size * (1 + f), swing.BROKERS["groww"]) for s, f in pick.fwd.items() if s not in held)
        ret = pick.fwd.mean() - fees / value
        rets.append(ret)
        value *= 1 + ret
        held = set(pick.index)
    gain = value - start_of_year
    if gain > 0:
        value -= gain * tax
    yearly[year] = value / start_of_year - 1
    years = (rebal[-1] - rebal[0]).days / 365.25 + h / 252
    return {"cagr": ((value / capital) ** (1 / years) - 1) * 100, "yearly": yearly, "avg": np.mean(rets) * 100,
            "win": np.mean(np.array(rets) > 0) * 100}


def nifty_cagr(years):
    b = swing.load()["NIFTYBEES.NS"]["Close"].dropna()
    b = b[(b.index.year >= min(years)) & (b.index.year <= max(years))]
    return ((b.iloc[-1] / b.iloc[0]) ** (365.25 / (b.index[-1] - b.index[0]).days) - 1) * 100


def tune():
    data = build()
    sets = feature_sets(data)
    print(f"{len(data):,} stock-days; feature sets: " + ", ".join(f"{k}={len(v)}" for k, v in sets.items()))
    print(f"Nifty ETF 2019-2024: {nifty_cagr(TUNE):+.1f}%/yr (before its own tax)\n")
    print(f"{'version':28s} {'k':>2s} {'after-cost-and-tax CAGR':>24s} {'avg/period':>10s} {'win':>6s}")
    results = []
    for name, X in sets.items():
        for h in (1, 5, 20):
            pred = predict(data, X, h, TUNE)
            for k in (1, 3, 5):
                r = simulate(pred, h, k)
                results.append((r["cagr"], name, h, k))
                print(f"{name + f' hold {h}d':28s} {k:2d} {r['cagr']:+23.1f}% {r['avg']:+9.2f}% {r['win']:5.1f}%")
    score = lambda r: r[0] if np.isfinite(r[0]) else -100.0
    groups = {}
    for r in results:
        if r[3] > 1:
            groups.setdefault((r[1], r[2]), []).append(r)
    name, h = max(groups, key=lambda g: np.mean([score(r) for r in groups[g]]))
    best = max(groups[(name, h)], key=score)
    print(f"\nmost consistent on 2019-2024 (3-5 stocks, averaged): {name}, hold {h} days, {best[3]} stocks -> {best[0]:+.1f}%/yr")
    (CACHE / "best.pkl").write_bytes(pickle.dumps(best))
    return best


def final():
    best = pickle.loads((CACHE / "best.pkl").read_bytes())
    _, name, h, k = best
    data = build()
    X = feature_sets(data)[name]
    r = simulate(predict(data, X, h, FINAL), h, k)
    print(f"LOCKED FINAL TEST 2025-2026: {name}, hold {h} days, {k} stocks")
    print(f"  after costs and 20% tax: {r['cagr']:+.1f}%/yr, avg per period {r['avg']:+.2f}%, win {r['win']:.1f}%")
    for y, v in r["yearly"].items():
        print(f"  {y}: {v * 100:+.1f}%")
    print(f"  Nifty ETF same period: {nifty_cagr(FINAL):+.1f}%/yr")


if __name__ == "__main__":
    final() if "final" in sys.argv else tune()
