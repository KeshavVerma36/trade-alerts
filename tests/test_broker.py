import os
import unittest
from unittest import mock

import helpers
import neo_api_client as neo
from broker import KotakClient, PaperBroker, classify, rows_of
from strategy import Quote

ENV = {
    "KOTAK_CONSUMER_KEY": "key", "KOTAK_MOBILE": "+919999999999", "KOTAK_UCC": "U1",
    "KOTAK_MPIN": "123456", "KOTAK_TOTP_SECRET": "SECRET",
}


def row(token, ltp):
    return {
        "exchange_token": token, "ltp": str(ltp), "last_volume": "5000", "avg_cost": "99.5",
        "ohlc": {"open": "99", "high": "101", "low": "98", "close": "100"},
    }


def source(tokens):
    return [row(t, 100.0) for t in tokens if t in ("1001", "1002", "Nifty 50")]


class KotakClientTests(unittest.TestCase):
    def setUp(self):
        neo.reset()
        neo.WORLD["source"] = source
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = KotakClient({"index_token": "Nifty 50"})
        self.client.login()

    def test_login_calls(self):
        calls = {c[0]: c for c in neo.WORLD["calls"]}
        self.assertEqual(calls["init"][2], "prod")
        self.assertEqual(calls["totp_login"][1:], ("+919999999999", "U1", "123456"))
        self.assertEqual(calls["totp_validate"][1], "123456")

    def test_quotes_parse(self):
        out = self.client.quotes(["AAA", "BBB", "MISSING"])
        self.assertEqual(sorted(out), ["AAA", "BBB"])
        q = out["AAA"]
        self.assertEqual((q.ltp, q.volume, q.vwap, q.open, q.high, q.low, q.prev_close), (100.0, 5000, 99.5, 99, 101, 98, 100))

    def test_quotes_wrapped_in_data(self):
        neo.WORLD["wrap"] = True
        self.assertEqual(sorted(self.client.quotes(["AAA"])), ["AAA"])

    def test_quotes_empty_raises(self):
        neo.WORLD["source"] = lambda tokens: []
        with self.assertRaises(RuntimeError):
            self.client.quotes(["AAA"])

    def test_index(self):
        self.assertEqual(self.client.index().ltp, 100.0)

    def test_index_failure_returns_none(self):
        def boom(tokens):
            raise RuntimeError("no index")

        neo.WORLD["source"] = boom
        self.assertIsNone(self.client.index())

    def test_place_status_cancel(self):
        neo.WORLD["source"] = source
        self.client.quotes(["AAA"])
        oid = self.client.place("AAA", "B", 5, 99.0)
        self.assertEqual(self.client.status(oid)["state"], "open")
        self.client.cancel(oid)
        self.assertEqual(self.client.status(oid)["state"], "dead")
        with self.assertRaises(RuntimeError):
            self.client.cancel(oid)
        oid = self.client.place("AAA", "B", 5, 100.5)
        st = self.client.status(oid)
        self.assertEqual((st["state"], st["filled"], st["avg"]), ("filled", 5, 100.0))
        args = [c[1] for c in neo.WORLD["calls"] if c[0] == "place_order"][0]
        self.assertEqual(
            (args["product"], args["validity"], args["price"], args["quantity"], args["trading_symbol"], args["trigger_price"]),
            ("MIS", "DAY", "99.00", "5", "AAA-EQ", "0"),
        )

    def test_stop_order(self):
        self.client.quotes(["AAA"])
        oid = self.client.place("AAA", "S", 5, 99.5, "SL", 99.8)
        args = [c[1] for c in neo.WORLD["calls"] if c[0] == "place_order"][-1]
        self.assertEqual((args["order_type"], args["trigger_price"]), ("SL", "99.80"))
        self.assertEqual(self.client.status(oid)["state"], "open")

    def test_rejection_raises(self):
        neo.WORLD["reject"] = True
        with self.assertRaises(RuntimeError):
            self.client.place("AAA", "B", 5, 99.0)


class ParsingTests(unittest.TestCase):
    def test_rows_of(self):
        self.assertEqual(rows_of([1]), [1])
        self.assertEqual(rows_of({"data": [1]}), [1])
        self.assertEqual(rows_of({"data": {"a": 1}}), [{"a": 1}])
        self.assertEqual(rows_of({"error": "x"}), [])
        self.assertEqual(rows_of(None), [])

    def test_classify(self):
        cases = {
            "complete": "filled", "Traded": "filled", "REJECTED": "dead", "cancelled": "dead",
            "lapsed": "dead", "expired": "dead", "open": "open", "trigger pending": "open",
            "partially filled": "open",
        }
        for s, expected in cases.items():
            self.assertEqual(classify({"ordSt": s})["state"], expected, s)


class PaperBrokerTests(unittest.TestCase):
    def setUp(self):
        self.b = PaperBroker()
        self.b.on_quotes({"AAA": Quote("AAA", 100.0, 0, 0, 0, 0, 0, 0)})

    def test_marketable_limit_fills_at_ltp(self):
        oid = self.b.place("AAA", "B", 3, 100.1)
        self.assertEqual(self.b.status(oid), {"state": "filled", "filled": 3, "avg": 100.0, "reason": ""})

    def test_unmarketable_limit_waits_then_cancels(self):
        oid = self.b.place("AAA", "B", 3, 99.0)
        self.assertEqual(self.b.status(oid)["state"], "open")
        self.b.cancel(oid)
        self.assertEqual(self.b.status(oid)["state"], "dead")
        with self.assertRaises(RuntimeError):
            self.b.cancel(oid)

    def test_stop_triggers(self):
        oid = self.b.place("AAA", "S", 3, 99.0, "SL", 99.5)
        self.assertEqual(self.b.status(oid)["state"], "open")
        self.b.on_quotes({"AAA": Quote("AAA", 99.4, 0, 0, 0, 0, 0, 0)})
        self.assertEqual(self.b.status(oid)["avg"], 99.4)

    def test_stop_gap_through_limit_stays_open(self):
        oid = self.b.place("AAA", "S", 3, 99.0, "SL", 99.5)
        self.b.on_quotes({"AAA": Quote("AAA", 97.0, 0, 0, 0, 0, 0, 0)})
        self.assertEqual(self.b.status(oid)["state"], "open")


if __name__ == "__main__":
    unittest.main()
