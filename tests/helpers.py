import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fakes"))

from strategy import Quote

DAY = dt.date(2026, 12, 3)
OPEN = dt.datetime.combine(DAY, dt.time(9, 15))


def at(h, m, s=0):
    return dt.datetime.combine(DAY, dt.time(h, m, s))


class Crash(BaseException):
    pass


class SimClock:
    def __init__(self, start):
        self.t = start
        self.hook = None

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += dt.timedelta(seconds=seconds)
        if self.hook:
            self.hook(self.t)


class Notes:
    def __init__(self):
        self.msgs = []

    def send(self, text):
        self.msgs.append(text)

    def has(self, text):
        return any(text in m for m in self.msgs)


def interp(points, m):
    if m <= points[0][0]:
        return points[0][1]
    for (m0, p0), (m1, p1) in zip(points, points[1:]):
        if m <= m1:
            return p0 + (p1 - p0) * (m - m0) / (m1 - m0)
    return points[-1][1]


def breakout_path(after):
    head = [(0, 100.0), (2.99, 100.0), (3, 100.5), (5.99, 100.5), (6, 99.5), (8.99, 99.5), (9, 100.0), (14.99, 100.0), (15, 100.2), (19.99, 101.0), (20, 101.05)]
    return lambda m: interp(head + after, m)


WINNER = [(25, 102.0), (27, 102.1), (30, 103.0), (60, 103.0)]
TRAILER = [(25, 102.0), (29.99, 102.0), (30, 102.3), (35, 102.4), (40, 101.5), (60, 101.5)]
LOSER = [(25, 100.0), (60, 100.0)]
GAPPER = [(20.99, 101.05), (21, 98.0), (60, 98.0)]
FLAT = lambda m: 50.0


def default_rate(m):
    return 30 if 15 <= m < 20 else 10


class ScriptedData:
    def __init__(self, clock, paths, rate=default_rate, prev_close=100.0, nifty=None):
        self.clock = clock
        self.paths = paths
        self.rate = rate
        self.prev_close = prev_close
        self.nifty = nifty or (lambda m: 22000.0)
        self.state = {}
        self.logins = 0
        self.fail = lambda now: False

    def minutes(self):
        return (self.clock.now() - OPEN).total_seconds() / 60

    def login(self):
        self.logins += 1

    def logout(self):
        pass

    def quotes(self, symbols):
        now = self.clock.now()
        if self.fail(now):
            raise RuntimeError("quote error")
        m = self.minutes()
        out = {}
        for s in symbols:
            if s not in self.paths:
                continue
            price = self.paths[s](max(m, 0))
            if m < 0:
                out[s] = Quote(s, price, 0, price, price, price, price, self.prev_close)
                continue
            st = self.state.get(s)
            if st is None:
                vol = self.rate(0) * 60 * m
                st = self.state[s] = {
                    "last": now, "vol": vol, "pv": vol * price, "open": price, "high": price, "low": price,
                }
            else:
                dvol = self.rate(m) * (now - st["last"]).total_seconds()
                st["vol"] += dvol
                st["pv"] += dvol * price
                st["last"] = now
                st["high"] = max(st["high"], price)
                st["low"] = min(st["low"], price)
            vwap = st["pv"] / st["vol"] if st["vol"] > 0 else price
            out[s] = Quote(s, price, st["vol"], vwap, st["open"], st["high"], st["low"], self.prev_close)
        return out

    def index(self):
        m = max(self.minutes(), 0)
        return Quote("NIFTY", self.nifty(m), 0, 0, 22000.0, 22000.0, 22000.0, 22000.0)


def make_cfg(**over):
    cfg = json.loads((ROOT / "config.json").read_text())
    cfg["watchlist"] = ["AAA", "BBB"]
    cfg.update(mode="paper", data="kotak", poll_seconds=5, square_off="15:10", holiday_check="09:16")
    cfg.pop("max_runtime_minutes", None)
    cfg.update(over)
    return cfg


def scenario(after, **over):
    clock = SimClock(at(9, 0))
    paths = {"AAA": breakout_path(after), "BBB": FLAT}
    data = ScriptedData(clock, paths)
    return make_cfg(**over), clock, data
