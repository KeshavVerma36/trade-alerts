import datetime as dt
import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from bot import charges
from strategy import Candle, Quote, SymbolState, evaluate, market_regime

BASE = Path(__file__).resolve().parent
CACHE = BASE / "data"

UNIVERSE = [
    "RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "ITC", "SBIN", "BHARTIARTL", "KOTAKBANK", "LT",
    "AXISBANK", "HINDUNILVR", "BAJFINANCE", "MARUTI", "SUNPHARMA", "TITAN", "ULTRACEMCO", "NTPC", "POWERGRID",
    "ONGC", "TATASTEEL", "JSWSTEEL", "HCLTECH", "WIPRO", "TECHM", "ADANIENT", "ADANIPORTS", "COALINDIA", "BPCL",
    "IOC", "GAIL", "HINDALCO", "VEDL", "BANKBARODA", "PNB", "CANBK", "UNIONBANK", "IDFCFIRSTB", "YESBANK",
    "TATAPOWER", "SAIL", "NMDC", "BHEL", "IRFC", "RECLTD", "PFC", "JIOFIN", "NHPC", "SUZLON", "ASHOKLEY",
    "M&M", "BAJAJ-AUTO", "EICHERMOT", "HEROMOTOCO", "DRREDDY", "CIPLA", "DIVISLAB", "APOLLOHOSP", "NESTLEIND",
    "BRITANNIA", "DABUR", "GODREJCP", "ASIANPAINT", "GRASIM", "INDUSINDBK", "BAJAJFINSV", "HDFCLIFE", "SBILIFE",
    "DLF", "TRENT", "ETERNAL", "PIDILITIND", "SIEMENS", "HAL", "BEL", "TVSMOTOR", "CHOLAFIN", "SHRIRAMFIN",
    "TATACONSUM", "INDIGO", "HAVELLS", "VBL", "AMBUJACEM", "MOTHERSON", "LICI", "ADANIPOWER", "LUPIN",
    "PETRONET", "HINDPETRO", "FEDERALBNK", "IDEA", "BANKINDIA", "IRCTC", "INDHOTEL", "POLYCAB",
]
CONTEXT = ["^NSEI", "^INDIAVIX", "^GSPC", "^N225", "CL=F", "USDINR=X"]


def yf_download(tickers, **kw):
    import yfinance as yf

    return yf.download(tickers, progress=False, group_by="ticker", auto_adjust=False, threads=True, **kw)


def load(days, refresh=False):
    CACHE.mkdir(exist_ok=True)
    path = CACHE / "research.pkl"
    if path.exists() and not refresh:
        return pickle.loads(path.read_bytes())
    tickers = [f"{s}.NS" for s in UNIVERSE] + CONTEXT
    end = dt.date.today() + dt.timedelta(days=1)
    start = end - dt.timedelta(days=days)
    parts = []
    while start < end:
        stop = min(start + dt.timedelta(days=7), end)
        parts.append(yf_download(tickers, start=start.isoformat(), end=stop.isoformat(), interval="1m"))
        start = stop
    intra = pd.concat([p for p in parts if not p.empty])
    intra = intra[~intra.index.duplicated()].sort_index()
    intra.index = intra.index.tz_convert("Asia/Kolkata").tz_localize(None)
    daily = yf_download(tickers, period="6mo", interval="1d")
    daily.index = pd.to_datetime(daily.index).tz_localize(None).normalize()
    data = {"intra": intra, "daily": daily}
    path.write_bytes(pickle.dumps(data))
    return data


def part(df, t):
    if t not in df.columns.get_level_values(0):
        return None
    d = df[t].dropna(subset=["Close"])
    return d if len(d) else None


def daily_features(d, day):
    past = d[d.index < pd.Timestamp(day)]
    if len(past) < 21:
        return None
    c = past["Close"]
    return {
        "prev_close": float(c.iloc[-1]),
        "prev_ret": float(c.iloc[-1] / c.iloc[-2] - 1) * 100,
        "ret5": float(c.iloc[-1] / c.iloc[-6] - 1) * 100,
        "trend20": float(c.iloc[-1] / c.iloc[-20:].mean() - 1) * 100,
    }


def last_change(d, day):
    if d is None:
        return np.nan
    past = d[d.index < pd.Timestamp(day)]["Close"]
    return float(past.iloc[-1] / past.iloc[-2] - 1) * 100 if len(past) >= 2 else np.nan


def last_level(d, day):
    if d is None:
        return np.nan
    past = d[d.index < pd.Timestamp(day)]["Close"]
    return float(past.iloc[-1]) if len(past) else np.nan


def simulate_exit(bars, c5, entry_time, entry, side, stop, cfg):
    sign = 1 if side == "B" else -1
    if sign * (entry - stop) <= 0:
        stop = entry * (1 - sign * cfg["stop_min_pct"] / 100)
    risk = abs(entry - stop)
    target = entry + sign * cfg["target_r"] * risk
    be = False
    square = dt.time.fromisoformat(cfg["square_off"])
    after = bars[bars.index > entry_time]
    for t, b in zip(after.index, after.itertuples()):
        if t.time() >= square:
            return b.Open, "squareoff"
        if (sign > 0 and b.Low <= stop) or (sign < 0 and b.High >= stop):
            return (min(stop, b.Open) if sign > 0 else max(stop, b.Open)), ("trail" if be else "stop")
        if (sign > 0 and b.High >= target) or (sign < 0 and b.Low <= target):
            return (max(target, b.Open) if sign > 0 else min(target, b.Open)), "target"
        if not be and sign * (b.Close - entry) >= cfg["breakeven_r"] * risk:
            stop = entry * (1 + sign * cfg["breakeven_buffer_pct"] / 100)
            be = True
        if be and (t.minute + 1) % 5 == 0:
            start = t - pd.Timedelta(minutes=4)
            if start > entry_time and start in c5.index:
                new = c5.at[start, "Low"] if sign > 0 else c5.at[start, "High"]
                if sign * (new - stop) > 0 and sign * (b.Close - new) > 0:
                    stop = new
    return (after["Close"].iloc[-1] if len(after) else entry), "eod"


def signals(data, cfg, delay=1, slip_pct=0.02):
    intra, daily = data["intra"], data["daily"]
    nifty = part(intra, "^NSEI")
    days = sorted(set(intra.index.date))
    no_entry = dt.time.fromisoformat(cfg["no_entry_after"])
    rows = []
    for day in days:
        ctx = {
            "vix": last_level(part(daily, "^INDIAVIX"), day),
            "spx_prev": last_change(part(daily, "^GSPC"), day),
            "nikkei_prev": last_change(part(daily, "^N225"), day),
            "crude_prev": last_change(part(daily, "CL=F"), day),
            "usdinr_prev": last_change(part(daily, "USDINR=X"), day),
        }
        nd = nifty[nifty.index.date == day] if nifty is not None else None
        if nd is None or len(nd) < 30:
            continue
        for sym in UNIVERSE:
            bars = part(intra, f"{sym}.NS")
            dd = part(daily, f"{sym}.NS")
            if bars is None or dd is None:
                continue
            bars = bars[bars.index.date == day]
            feats = daily_features(dd, day)
            if len(bars) < 200 or not feats:
                continue
            opening = bars.between_time("09:15", "09:29")
            if len(opening) < 10:
                continue
            st = SymbolState(sym, float(opening["High"].max()), float(opening["Low"].min()))
            c5 = bars.resample("5min").agg(
                {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
            ).dropna(subset=["Close"])
            cumv = bars["Volume"].cumsum()
            cumpv = (((bars["High"] + bars["Low"] + bars["Close"]) / 3) * bars["Volume"]).cumsum()
            highs = bars["High"].cummax()
            lows = bars["Low"].cummin()
            day_open = float(bars["Open"].iloc[0])
            for start, r in c5.iterrows():
                c = Candle(start.to_pydatetime(), r.Open, r.High, r.Low, r.Close, r.Volume)
                st.candles.append(c)
                if start.time() < dt.time(9, 30):
                    continue
                close_time = start + pd.Timedelta(minutes=5)
                if close_time.time() > no_entry:
                    break
                et = close_time + pd.Timedelta(minutes=delay)
                if et not in bars.index or cumv[et] <= 0:
                    continue
                ltp = float(bars.at[et, "Close"])
                q = Quote(sym, ltp, float(cumv[et]), float(cumpv[et] / cumv[et]), day_open,
                          float(highs[et]), float(lows[et]), feats["prev_close"])
                nq = nd[nd.index <= et]
                n_open, n_now = float(nd["Open"].iloc[0]), float(nq["Close"].iloc[-1])
                regime = market_regime(n_now, n_open, cfg["regime_band_pct"])
                sig = evaluate(st, c, q, "flat", cfg)
                if not sig:
                    continue
                st.traded.add(sig.side)
                exit_px, reason = simulate_exit(bars, c5, et, ltp, sig.side, sig.stop, cfg)
                s = 1 if sig.side == "B" else -1
                gross = s * (exit_px / ltp - 1) * 100
                buy, sell = (1000, 1000 * exit_px / ltp) if s > 0 else (1000 * exit_px / ltp, 1000)
                cost = charges(buy, sell) / 10 + 2 * slip_pct
                hist = [x.volume for x in st.candles[-1 - cfg["volume_lookback"]:-1]]
                n15 = nd[nd.index <= et - pd.Timedelta(minutes=15)]
                rows.append({
                    "day": day, "symbol": sym, "side": sig.side, "time": et, "price": ltp, "reason": reason,
                    "net": gross - cost, "gross": gross, "regime_ok": not (regime == ("down" if s > 0 else "up")),
                    "minute": (et - pd.Timestamp.combine(day, dt.time(9, 15))).seconds / 60,
                    "relvol": c.volume / (sum(hist) / len(hist)),
                    "strength": s * (c.close - (st.or_high if s > 0 else st.or_low)) / ltp * 100,
                    "or_width": (st.or_high - st.or_low) / st.or_low * 100,
                    "gap": s * (day_open / feats["prev_close"] - 1) * 100,
                    "vwap_dist": s * (ltp / q.vwap - 1) * 100,
                    "stop_pct": abs(ltp - sig.stop) / ltp * 100,
                    "day_move": s * (ltp / day_open - 1) * 100,
                    "nifty_move": s * (n_now / n_open - 1) * 100,
                    "nifty_15m": s * (n_now / float(n15["Close"].iloc[-1]) - 1) * 100 if len(n15) else 0.0,
                    "prev_ret": s * feats["prev_ret"],
                    "ret5": s * feats["ret5"],
                    "trend20": s * feats["trend20"],
                    "spx_prev": s * ctx["spx_prev"],
                    "nikkei_prev": s * ctx["nikkei_prev"],
                    "crude_prev": s * ctx["crude_prev"],
                    "usdinr_prev": s * ctx["usdinr_prev"],
                    "vix": ctx["vix"],
                })
    return pd.DataFrame(rows)


FEATURES = [
    "minute", "relvol", "strength", "or_width", "gap", "vwap_dist", "stop_pct", "day_move", "nifty_move",
    "nifty_15m", "prev_ret", "ret5", "trend20", "spx_prev", "nikkei_prev", "crude_prev", "usdinr_prev", "vix",
]


def summary(d):
    if len(d) == 0:
        return "n=0"
    return f"n={len(d):4d}  win={(d.net > 0).mean() * 100:5.1f}%  avg net={d.net.mean():+.3f}%  total={d.net.sum():+.2f}%"


def conditions(d):
    out = [("side", "==", "B"), ("side", "==", "S"), ("regime_ok", "==", True)]
    for f in FEATURES:
        x = d[f].dropna()
        for qv in (0.2, 0.4, 0.6, 0.8):
            v = float(x.quantile(qv))
            out += [(f, ">=", v), (f, "<=", v)]
    return out


def apply(d, rules):
    m = pd.Series(True, index=d.index)
    for f, op, v in rules:
        m &= (d[f] == v) if op == "==" else (d[f] >= v) if op == ">=" else (d[f] <= v)
    return d[m]


def search(train, max_rules=3, min_share=0.15):
    rules = []
    best = train.net.mean()
    floor = max(40, int(len(train) * min_share))
    for _ in range(max_rules):
        pick = None
        for cnd in conditions(train):
            sub = apply(train, rules + [cnd])
            if len(sub) >= floor and sub.net.mean() > best + 0.005:
                best, pick = sub.net.mean(), cnd
        if pick is None:
            break
        rules.append(pick)
    return rules


def main(days=29, refresh=False):
    cfg = json.loads((BASE / "config.json").read_text())
    data = load(days, refresh)
    d = signals(data, cfg)
    d.to_csv(CACHE / "signals.csv", index=False)
    days_all = sorted(d.day.unique())
    print(f"{len(days_all)} days, {d.symbol.nunique()} stocks\n")
    print("all signals            ", summary(d))
    print("bot's own rules        ", summary(d[d.regime_ok]))
    print("\nper factor, avg net % by quintile (low -> high):")
    for f in FEATURES:
        try:
            g = d.groupby(pd.qcut(d[f], 5, duplicates="drop"), observed=True).net.mean()
            print(f"  {f:12s}", "  ".join(f"{v:+.3f}" for v in g.values))
        except ValueError:
            pass
    print("\nby side:", {k: round(v, 3) for k, v in d.groupby("side").net.mean().items()})
    print("by exit:", {k: round(v, 3) for k, v in d.groupby("reason").net.mean().items()})
    cut = days_all[int(len(days_all) * 0.6)]
    train, test = d[d.day < cut], d[d.day >= cut]
    rules = search(train)
    print(f"\nwalk-forward: tuned on {train.day.nunique()} older days, tested on {test.day.nunique()} newer days")
    print("rules found:", rules)
    print("  train before ", summary(train))
    print("  train after  ", summary(apply(train, rules)))
    print("  TEST before  ", summary(test))
    print("  TEST after   ", summary(apply(test, rules)))
    return d, rules


if __name__ == "__main__":
    main(*(int(a) for a in sys.argv[1:2]), refresh="refresh" in sys.argv)
