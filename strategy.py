import datetime as dt
import math
from dataclasses import dataclass


@dataclass
class Quote:
    symbol: str
    ltp: float
    volume: float
    vwap: float
    open: float
    high: float
    low: float
    prev_close: float


@dataclass
class Candle:
    start: dt.datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Signal:
    symbol: str
    side: str
    stop: float
    score: float


def tick(price):
    if price < 1000:
        return 0.05
    if price < 5000:
        return 0.10
    return 1.0


def round_tick(price, mode="nearest"):
    t = tick(price)
    n = price / t
    if mode == "down":
        n = math.floor(n + 1e-9)
    elif mode == "up":
        n = math.ceil(n - 1e-9)
    else:
        n = round(n)
    return round(n * t, 2)


def market_regime(ltp, day_open, band_pct):
    if ltp <= 0 or day_open <= 0:
        return "flat"
    if ltp > day_open * (1 + band_pct / 100):
        return "up"
    if ltp < day_open * (1 - band_pct / 100):
        return "down"
    return "flat"


class SymbolState:
    def __init__(self, symbol, or_high=None, or_low=None, traded=None):
        self.symbol = symbol
        self.or_high = or_high
        self.or_low = or_low
        self.traded = set(traded or [])
        self.candles = []
        self.cur = None
        self.last_volume = None

    def update(self, q, now, minutes, in_or):
        if in_or:
            self.or_high, self.or_low = q.high, q.low
        delta = 0 if self.last_volume is None else max(q.volume - self.last_volume, 0)
        self.last_volume = q.volume
        start = now.replace(minute=now.minute - now.minute % minutes, second=0, microsecond=0)
        closed = None
        if self.cur is None or start != self.cur.start:
            if self.cur is not None:
                closed = self.cur
                self.candles.append(closed)
            self.cur = Candle(start, q.ltp, q.ltp, q.ltp, q.ltp, delta)
        else:
            c = self.cur
            c.high = max(c.high, q.ltp)
            c.low = min(c.low, q.ltp)
            c.close = q.ltp
            c.volume += delta
        return closed


def evaluate(st, c, q, regime, cfg):
    hi, lo = st.or_high, st.or_low
    if not hi or not lo or hi <= lo or q.prev_close <= 0 or q.vwap <= 0:
        return None
    if not cfg["or_min_pct"] <= (hi - lo) / lo * 100 <= cfg["or_max_pct"]:
        return None
    if abs(q.open - q.prev_close) / q.prev_close * 100 >= cfg["max_gap_pct"]:
        return None
    hist = [x.volume for x in st.candles[-1 - cfg["volume_lookback"]:-1]]
    if len(hist) < cfg["min_history"]:
        return None
    avg = sum(hist) / len(hist)
    if avg <= 0:
        return None
    rel = c.volume / avg
    if rel < cfg["volume_mult"]:
        return None
    buf = cfg["breakout_buffer_pct"] / 100
    chase = cfg["max_chase_pct"] / 100
    smin = cfg["stop_min_pct"] / 100
    smax = cfg["stop_max_pct"] / 100
    if (
        "B" not in st.traded
        and regime != "down"
        and c.close > hi * (1 + buf)
        and hi < q.ltp <= hi * (1 + chase)
        and c.close > q.vwap
    ):
        stop = min(max(c.low, q.ltp * (1 - smax)), q.ltp * (1 - smin))
        strength = (c.close - hi) / hi * 100
        return Signal(q.symbol, "B", round_tick(stop), rel * strength)
    if (
        "S" not in st.traded
        and regime != "up"
        and c.close < lo * (1 - buf)
        and lo * (1 - chase) <= q.ltp < lo
        and c.close < q.vwap
    ):
        stop = max(min(c.high, q.ltp * (1 + smax)), q.ltp * (1 + smin))
        strength = (lo - c.close) / lo * 100
        return Signal(q.symbol, "S", round_tick(stop), rel * strength)
    return None
