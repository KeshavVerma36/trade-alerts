import unittest

import helpers
from bot import charges
from helpers import at, make_cfg
from strategy import Candle, Quote, SymbolState, evaluate, market_regime, round_tick


def build(or_high=100.5, or_low=99.5, volumes=(100, 100, 100), close=101.0, low=100.2, high=101.1, last_volume=400):
    st = SymbolState("AAA", or_high, or_low)
    for i, v in enumerate(volumes):
        st.candles.append(Candle(at(9, 15 + 5 * i), 100, 100.5, 99.5, 100, v))
    c = Candle(at(9, 30), 100.2, high, low, close, last_volume)
    st.candles.append(c)
    return st, c


def quote(ltp=101.05, vwap=100.4, open_=100.0, prev=100.0):
    return Quote("AAA", ltp, 1000, vwap, open_, 101.1, 99.5, prev)


class TickTests(unittest.TestCase):
    def test_rounding(self):
        self.assertEqual(round_tick(100.07), 100.05)
        self.assertEqual(round_tick(100.07, "up"), 100.1)
        self.assertEqual(round_tick(100.07, "down"), 100.05)
        self.assertEqual(round_tick(100.05, "up"), 100.05)
        self.assertEqual(round_tick(1234.56, "up"), 1234.6)
        self.assertEqual(round_tick(7000.4), 7000.0)


class RegimeTests(unittest.TestCase):
    def test_regime(self):
        self.assertEqual(market_regime(22050, 22000, 0.1), "up")
        self.assertEqual(market_regime(21950, 22000, 0.1), "down")
        self.assertEqual(market_regime(22010, 22000, 0.1), "flat")
        self.assertEqual(market_regime(0, 22000, 0.1), "flat")


class CandleTests(unittest.TestCase):
    def test_candles_and_volume(self):
        st = SymbolState("AAA")
        qs = [(at(9, 15, 0), 100, 1000), (at(9, 15, 5), 101, 1100), (at(9, 19, 55), 99, 1300), (at(9, 20, 0), 100, 1400)]
        closed = [st.update(Quote("AAA", p, v, 100, 100, 101, 99, 100), t, 5, True) for t, p, v in qs]
        self.assertEqual(closed[:3], [None, None, None])
        c = closed[3]
        self.assertEqual((c.open, c.high, c.low, c.close, c.volume), (100, 101, 99, 99, 300))
        self.assertEqual(st.cur.volume, 100)
        self.assertEqual(st.or_high, 101)


class EvaluateTests(unittest.TestCase):
    cfg = make_cfg()

    def test_long_signal(self):
        st, c = build()
        sig = evaluate(st, c, quote(), "flat", self.cfg)
        self.assertEqual((sig.side, sig.stop), ("B", 100.2))

    def test_stop_is_clamped(self):
        st, c = build(low=95.0)
        self.assertEqual(evaluate(st, c, quote(), "flat", self.cfg).stop, 100.05)
        st, c = build(low=101.0)
        self.assertEqual(evaluate(st, c, quote(), "flat", self.cfg).stop, 100.75)

    def test_regime_blocks(self):
        st, c = build()
        self.assertIsNone(evaluate(st, c, quote(), "down", self.cfg))
        self.assertIsNotNone(evaluate(st, c, quote(), "up", self.cfg))

    def test_filters(self):
        cases = {
            "low volume": dict(last_volume=140),
            "no breakout": dict(close=100.5),
            "narrow or": dict(or_high=100.2, or_low=100.0),
            "wide or": dict(or_high=105.0, or_low=100.0),
        }
        for name, kw in cases.items():
            st, c = build(**kw)
            self.assertIsNone(evaluate(st, c, quote(), "flat", self.cfg), name)

    def test_quote_filters(self):
        st, c = build()
        self.assertIsNone(evaluate(st, c, quote(vwap=101.5), "flat", self.cfg))
        self.assertIsNone(evaluate(st, c, quote(ltp=102.0), "flat", self.cfg))
        self.assertIsNone(evaluate(st, c, quote(ltp=100.4), "flat", self.cfg))
        self.assertIsNone(evaluate(st, c, quote(open_=104.0), "flat", self.cfg))

    def test_side_only_once(self):
        st, c = build()
        st.traded.add("B")
        self.assertIsNone(evaluate(st, c, quote(), "flat", self.cfg))

    def test_needs_history(self):
        st, c = build(volumes=(100, 100))
        self.assertIsNone(evaluate(st, c, quote(), "flat", self.cfg))

    def test_short_signal(self):
        st, c = build(close=99.0, low=98.9, high=99.8)
        q = quote(ltp=98.95, vwap=99.6)
        sig = evaluate(st, c, q, "flat", self.cfg)
        self.assertEqual((sig.side, sig.stop), ("S", 99.8))
        self.assertIsNone(evaluate(st, c, q, "up", self.cfg))


class ChargesTests(unittest.TestCase):
    def test_charges(self):
        fees = charges(10000, 10000)
        stt = 2.5
        exch = 20000 * 0.0000297
        sebi = 20000 * 0.000001
        stamp = 0.3
        self.assertAlmostEqual(fees, stt + exch + sebi + stamp + 0.18 * (exch + sebi), places=6)


if __name__ == "__main__":
    unittest.main()
