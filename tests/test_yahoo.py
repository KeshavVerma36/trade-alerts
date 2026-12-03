import datetime as dt
import tempfile
import unittest

import pandas as pd

import helpers
from bot import Bot
from helpers import DAY, Notes, SimClock, at, make_cfg
from strategy import Candle
from yahoo import YahooData

FIELDS = ["Open", "High", "Low", "Close", "Adj Close", "Volume"]


def frame(bars):
    parts = {}
    for ticker, rows in bars.items():
        idx = pd.DatetimeIndex([r[0] for r in rows]).tz_localize("Asia/Kolkata")
        parts[ticker] = pd.DataFrame([r[1:5] + (r[4], r[5]) for r in rows], index=idx, columns=FIELDS)
    return pd.concat(parts, axis=1)


def minute_bars(start, n, price=100.0, step=0.1, volume=1000):
    out = []
    for i in range(n):
        p = price + step * i
        out.append((start + dt.timedelta(minutes=i), p, p + 0.05, p - 0.05, p + 0.02, volume))
    return out


class FakeYahoo:
    def __init__(self):
        yesterday = at(15, 29) - dt.timedelta(days=1)
        self.intraday = frame({
            "AAA.NS": [(yesterday, 90.0, 90.0, 90.0, 90.0, 5)] + minute_bars(at(9, 15), 30),
            "^NSEI": minute_bars(at(9, 15), 30, price=22000.0, step=1.0, volume=0),
        })
        self.daily = frame({
            "AAA.NS": [(at(0, 0) - dt.timedelta(days=1), 99.0, 101.0, 98.0, 100.0, 9), (at(0, 0), 100.0, 103.0, 99.9, 102.0, 9)],
            "^NSEI": [(at(0, 0) - dt.timedelta(days=1), 21900.0, 22000.0, 21800.0, 21950.0, 0)],
        })
        self.calls = []

    def __call__(self, tickers, period, interval):
        self.calls.append((tuple(tickers), period, interval))
        return self.daily if interval == "1d" else self.intraday


class YahooDataTests(unittest.TestCase):
    def setUp(self):
        self.clock = SimClock(at(9, 45, 30))
        self.fake = FakeYahoo()
        self.y = YahooData({}, download=self.fake, clock=self.clock)

    def test_quote_from_todays_bars(self):
        q = self.y.quotes(["AAA", "BBB"])
        self.assertEqual(list(q), ["AAA"])
        a = q["AAA"]
        self.assertAlmostEqual(a.ltp, 100.0 + 0.1 * 29 + 0.02)
        self.assertEqual(a.volume, 30000)
        self.assertEqual(a.open, 100.0)
        self.assertAlmostEqual(a.high, 100.0 + 0.1 * 29 + 0.05)
        self.assertAlmostEqual(a.low, 99.95)
        self.assertEqual(a.prev_close, 100.0)
        self.assertTrue(a.low < a.vwap < a.high)
        self.assertEqual(self.fake.calls[0], (("AAA.NS", "BBB.NS", "^NSEI"), "5d", "1d"))

    def test_index(self):
        self.y.quotes(["AAA"])
        n = self.y.index()
        self.assertEqual((n.open, n.prev_close), (22000.0, 21950.0))

    def test_cache_and_refresh(self):
        self.y.quotes(["AAA"])
        self.y.quotes(["AAA"])
        self.assertEqual(len([c for c in self.fake.calls if c[2] == "1m"]), 1)
        self.clock.t += dt.timedelta(seconds=30)
        self.y.quotes(["AAA"])
        self.assertEqual(len([c for c in self.fake.calls if c[2] == "1m"]), 2)

    def test_history_candles_and_opening_range(self):
        h = self.y.history(["AAA", "BBB"], 5, dt.time(9, 15), dt.time(9, 30))
        candles, rng = h["AAA"]
        self.assertEqual([c.start.time() for c in candles], [dt.time(9, m) for m in (15, 20, 25, 30, 35, 40)])
        self.assertEqual(candles[0].volume, 5000)
        self.assertAlmostEqual(candles[0].open, 100.0)
        self.assertAlmostEqual(rng[0], 100.0 + 0.1 * 14 + 0.05)
        self.assertAlmostEqual(rng[1], 99.95)
        self.assertNotIn("BBB", h)

    def test_open_candle_is_left_out(self):
        self.clock.t = at(9, 44, 0)
        candles, _ = self.y.history(["AAA"], 5, dt.time(9, 15), dt.time(9, 30))["AAA"]
        self.assertEqual(candles[-1].start.time(), dt.time(9, 35))

    def test_no_opening_range_before_window_ends(self):
        self.clock.t = at(9, 25)
        _, rng = self.y.history(["AAA"], 5, dt.time(9, 15), dt.time(9, 30))["AAA"]
        self.assertIsNone(rng)


class SeedTests(unittest.TestCase):
    def test_late_start_is_seeded_from_history(self):
        class Stub:
            def history(self, symbols, minutes, a, b):
                return {"AAA": ([Candle(at(9, 15), 1, 2, 0.5, 1.5, 10)], [100.5, 99.5])}

        with tempfile.TemporaryDirectory() as base:
            bot = Bot(make_cfg(), base, notify=Notes(), clock=SimClock(at(11, 0)), data=Stub())
            bot.seed()
            st = bot.syms["AAA"]
            self.assertEqual((len(st.candles), st.or_high, st.or_low), (1, 100.5, 99.5))

    def test_yahoo_is_default_data_source(self):
        with tempfile.TemporaryDirectory() as base:
            bot = Bot(make_cfg(data="yahoo"), base, notify=Notes(), clock=SimClock(at(9, 0)))
            self.assertIsInstance(bot.data, YahooData)

    def test_runtime_limit_squares_off(self):
        from helpers import scenario
        cfg, clock, data = scenario([(25, 101.5), (400, 101.5)], max_runtime_minutes=60)
        with tempfile.TemporaryDirectory() as base:
            bot = Bot(cfg, base, notify=Notes(), clock=clock, data=data)
            bot.run()
            self.assertLess(clock.now(), at(10, 1))
            with open(f"{base}/trades.csv") as f:
                self.assertIn("squareoff", f.read())


if __name__ == "__main__":
    unittest.main()
