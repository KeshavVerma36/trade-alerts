import contextlib
import csv
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers
import neo_api_client as neo
from bot import Bot, report
from broker import KotakClient, PaperBroker
from helpers import GAPPER, LOSER, TRAILER, WINNER, Crash, Notes, ScriptedData, SimClock, at, breakout_path, make_cfg, scenario
from strategy import Quote


class RejectingBroker(PaperBroker):
    def place(self, *args, **kwargs):
        raise RuntimeError("RMS: insufficient margin")


class NeverFillBroker(PaperBroker):
    def fill(self, o):
        if o["type"] != "L":
            super().fill(o)


class HoldBroker(PaperBroker):
    hold = True

    def fill(self, o):
        if o["type"] == "L" and self.hold:
            return
        super().fill(o)


class BotTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.notes = Notes()

    def run_bot(self, cfg, clock, data, broker=None):
        bot = Bot(cfg, self.base, notify=self.notes, clock=clock, data=data, broker=broker)
        bot.run()
        return bot

    def trades(self):
        path = self.base / "trades.csv"
        if not path.exists():
            return []
        with open(path, newline="") as f:
            return list(csv.DictReader(f))

    def saved_state(self):
        return json.loads((self.base / "state" / "2026-12-03.json").read_text())


class TradeLifecycleTests(BotTestCase):
    def test_winner_hits_target(self):
        cfg, clock, data = scenario(WINNER)
        bot = self.run_bot(cfg, clock, data)
        rows = self.trades()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["symbol"], r["side"], r["qty"], r["reason"], r["mode"]), ("AAA", "LONG", "9", "target", "paper"))
        self.assertEqual(float(r["entry"]), 101.05)
        self.assertGreater(float(r["net"]), 0)
        self.assertGreater(float(r["charges"]), 0)
        self.assertTrue(self.notes.has("ENTRY LONG AAA x9"))
        self.assertTrue(self.notes.has("BREAKEVEN AAA"))
        self.assertTrue(self.notes.has("day done"))
        self.assertIsNone(self.saved_state()["position"])
        self.assertGreaterEqual(clock.now(), at(15, 10))
        self.assertEqual(bot.state["wins"], 1)

    def test_winner_trails_then_stops_out_in_profit(self):
        cfg, clock, data = scenario(TRAILER)
        self.run_bot(cfg, clock, data)
        r = self.trades()[0]
        self.assertEqual(r["reason"], "trail")
        self.assertGreater(float(r["net"]), 0)
        self.assertTrue(self.notes.has("TRAIL AAA stop -> 102.00"))

    def test_loser_stops_out(self):
        cfg, clock, data = scenario(LOSER)
        bot = self.run_bot(cfg, clock, data)
        r = self.trades()[0]
        self.assertEqual(r["reason"], "stop")
        self.assertLess(float(r["net"]), 0)
        self.assertEqual(bot.state["streak"], 1)
        self.assertIsNotNone(bot.state["last_loss"])
        self.assertEqual(len(self.trades()), 1)

    def test_gap_through_stop_limit_exits_manually(self):
        cfg, clock, data = scenario(GAPPER)
        self.run_bot(cfg, clock, data)
        r = self.trades()[0]
        self.assertEqual(r["reason"], "stop_gap")
        self.assertEqual(float(r["exit"]), 98.0)

    def test_max_trades_ends_day_early(self):
        cfg, clock, data = scenario(WINNER, max_trades=1)
        self.run_bot(cfg, clock, data)
        self.assertEqual(len(self.trades()), 1)
        self.assertLess(clock.now(), at(10, 0))

    def test_squareoff_closes_open_position(self):
        flat = [(25, 101.5), (400, 101.5)]
        cfg, clock, data = scenario(flat)
        self.run_bot(cfg, clock, data)
        r = self.trades()[0]
        self.assertEqual(r["reason"], "squareoff")
        self.assertGreaterEqual(r["exit_time"], "2026-12-03T15:10:00")

    def test_stop_file_closes_position(self):
        cfg, clock, data = scenario([(25, 101.5), (400, 101.5)])

        def hook(t):
            if t >= at(9, 38):
                (self.base / "STOP").write_text("")

        clock.hook = hook
        self.run_bot(cfg, clock, data)
        self.assertEqual(self.trades()[0]["reason"], "stop_file")
        self.assertLess(clock.now(), at(9, 40))


class FailureTests(BotTestCase):
    def test_entry_rejection_does_not_crash(self):
        cfg, clock, data = scenario(WINNER)
        self.run_bot(cfg, clock, data, broker=RejectingBroker())
        self.assertEqual(self.trades(), [])
        self.assertTrue(self.notes.has("ENTRY REJECTED AAA"))
        self.assertEqual(self.saved_state()["trades"], 0)

    def test_unfilled_entry_is_cancelled(self):
        cfg, clock, data = scenario(WINNER)
        broker = NeverFillBroker()
        self.run_bot(cfg, clock, data, broker=broker)
        self.assertEqual(self.trades(), [])
        self.assertTrue(self.notes.has("entry not filled AAA"))
        self.assertEqual([o["state"] for o in broker.orders.values()], ["dead"])
        self.assertIsNone(self.saved_state()["position"])

    def test_quote_errors_are_survived(self):
        cfg, clock, data = scenario(WINNER)
        data.fail = lambda now: at(9, 36) <= now < at(9, 37)
        self.run_bot(cfg, clock, data)
        self.assertTrue(self.notes.has("ERROR"))
        self.assertEqual(data.logins, 2)
        self.assertEqual(self.trades()[0]["reason"], "target")

    def test_too_many_errors_gives_up_and_exits(self):
        cfg, clock, data = scenario([(25, 101.5), (400, 101.5)])
        data.fail = lambda now: now >= at(9, 40)
        self.run_bot(cfg, clock, data)
        self.assertTrue(self.notes.has("too many errors"))
        self.assertEqual(self.trades()[0]["reason"], "error")

    def test_crash_mid_trade_then_restart_resumes(self):
        cfg, clock, data = scenario(WINNER)
        broker = PaperBroker()

        def hook(t):
            if t >= at(9, 38):
                raise Crash()

        clock.hook = hook
        with self.assertRaises(Crash):
            self.run_bot(cfg, clock, data, broker=broker)
        self.assertEqual(self.trades(), [])
        self.assertEqual(self.saved_state()["position"]["symbol"], "AAA")
        clock.hook = None
        bot = self.run_bot(cfg, clock, data, broker=broker)
        rows = self.trades()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "target")
        self.assertEqual(bot.state["trades"], 1)
        self.assertGreaterEqual(clock.now(), at(15, 10))

    def test_crash_with_pending_entry_is_recovered(self):
        cfg, clock, data = scenario(WINNER)
        broker = HoldBroker()

        def hook(t):
            if t >= at(9, 35, 2):
                raise Crash()

        clock.hook = hook
        with self.assertRaises(Crash):
            self.run_bot(cfg, clock, data, broker=broker)
        state = self.saved_state()
        self.assertIsNone(state["position"])
        self.assertEqual(state["pending"]["symbol"], "AAA")
        clock.hook = None
        broker.hold = False
        self.run_bot(cfg, clock, data, broker=broker)
        self.assertEqual(len(self.trades()), 1)
        self.assertTrue(self.notes.has("ENTRY LONG AAA x9"))

    def test_crash_with_pending_entry_never_filled_is_cancelled(self):
        cfg, clock, data = scenario(WINNER)
        broker = HoldBroker()

        def hook(t):
            if t >= at(9, 35, 2):
                raise Crash()

        clock.hook = hook
        with self.assertRaises(Crash):
            self.run_bot(cfg, clock, data, broker=broker)
        clock.hook = None
        self.run_bot(cfg, clock, data, broker=broker)
        self.assertEqual(self.trades(), [])
        self.assertTrue(self.notes.has("entry not filled AAA"))
        self.assertIsNone(self.saved_state()["pending"])

    def test_holiday_detected_from_zero_volume(self):
        cfg, clock, data = scenario(WINNER)
        data.rate = lambda m: 0
        broker = PaperBroker()
        self.run_bot(cfg, clock, data, broker=broker)
        self.assertTrue(self.notes.has("holiday"))
        self.assertEqual(broker.orders, {})
        self.assertLess(clock.now(), at(9, 30))

    def test_midday_restart_keeps_running_until_squareoff(self):
        cfg, clock, data = scenario(WINNER)
        clock.t = at(11, 0)
        broker = PaperBroker()
        self.run_bot(cfg, clock, data, broker=broker)
        self.assertGreaterEqual(clock.now(), at(15, 10))
        self.assertLess(clock.now(), at(15, 11))
        self.assertEqual(broker.orders, {})
        self.assertFalse(self.notes.has("holiday"))

    def test_weekend_does_nothing(self):
        cfg, clock, data = scenario(WINNER)
        clock.t = at(9, 0).replace(day=5)
        bot = Bot(cfg, self.base, notify=self.notes, clock=clock, data=data)
        bot.run()
        self.assertEqual(data.logins, 0)


class RiskLimitTests(BotTestCase):
    def make(self, **over):
        cfg, clock, data = scenario(WINNER, **over)
        clock.t = at(10, 0)
        return Bot(cfg, self.base, notify=self.notes, clock=clock, data=data)

    def position(self):
        return {
            "symbol": "AAA", "side": "B", "qty": 10, "entry": 100.0, "stop": 99.0, "risk": 1.0,
            "target": 102.0, "entry_time": "2026-12-03T09:40:00", "sl_id": None, "sl_reason": "stop",
            "be": False, "exit_filled": 0, "exit_value": 0.0,
        }

    def test_three_losses_halt(self):
        bot = self.make()
        for _ in range(3):
            bot.state["position"] = self.position()
            bot.close(bot.state["position"], 99.8, "stop")
        self.assertEqual(bot.state["halted"], "consecutive losses")

    def test_win_resets_streak(self):
        bot = self.make()
        for price in (99.8, 99.8, 100.5, 99.8, 99.8):
            bot.state["position"] = self.position()
            bot.close(bot.state["position"], price, "stop")
        self.assertIsNone(bot.state["halted"])
        self.assertEqual(bot.state["streak"], 2)

    def test_daily_loss_halts(self):
        bot = self.make()
        bot.state["position"] = self.position()
        bot.close(bot.state["position"], 96.0, "stop")
        self.assertEqual(bot.state["halted"], "daily loss limit")
        self.assertTrue(self.notes.has("trading halted"))

    def test_short_pnl(self):
        bot = self.make()
        p = self.position()
        p["side"] = "S"
        bot.state["position"] = p
        bot.close(p, 99.0, "target")
        r = self.trades()[0]
        self.assertEqual((r["side"], float(r["gross"])), ("SHORT", 10.0))
        self.assertLess(float(r["net"]), 10.0)


class LiveModeTests(BotTestCase):
    def test_full_day_through_kotak_client(self):
        neo.reset()
        env = {
            "KOTAK_CONSUMER_KEY": "key", "KOTAK_MOBILE": "+919999999999", "KOTAK_UCC": "U1",
            "KOTAK_MPIN": "123456", "KOTAK_TOTP_SECRET": "SECRET",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        cfg, clock, data = scenario(WINNER, mode="live")
        tokens = {v: k for k, v in neo.WORLD["scrips"].items()}

        def source(toks):
            rows = []
            for t in toks:
                q = data.index() if t == "Nifty 50" else data.quotes([tokens[t]])[tokens[t]]
                rows.append({
                    "exchange_token": t, "ltp": str(q.ltp), "last_volume": str(q.volume), "avg_cost": str(q.vwap),
                    "ohlc": {"open": str(q.open), "high": str(q.high), "low": str(q.low), "close": str(q.prev_close)},
                })
            return rows

        neo.WORLD["source"] = source
        self.run_bot(cfg, clock, KotakClient(cfg))
        r = self.trades()[0]
        self.assertEqual((r["mode"], r["reason"], r["qty"]), ("live", "target", "9"))
        self.assertTrue(self.notes.msgs[0].startswith("[LIVE]"))
        placed = [c[1] for c in neo.WORLD["calls"] if c[0] == "place_order"]
        self.assertEqual([p["order_type"] for p in placed], ["L", "SL", "SL", "L"])
        self.assertEqual([p["transaction_type"] for p in placed], ["B", "S", "S", "S"])
        self.assertTrue(all(p["product"] == "MIS" for p in placed))
        self.assertEqual([p["trigger_price"] for p in placed[1:3]], ["100.20", "101.15"])
        states = [o["ordSt"] for o in neo.WORLD["orders"].values()]
        self.assertEqual(states, ["complete", "cancelled", "cancelled", "complete"])
        self.assertIn(("logout",), neo.WORLD["calls"])


class AlertsModeTests(BotTestCase):
    def test_alerts_tell_you_what_to_do(self):
        cfg, clock, data = scenario(WINNER, mode="alerts")
        bot = self.run_bot(cfg, clock, data)
        self.assertIsInstance(bot.broker, PaperBroker)
        self.assertTrue(self.notes.has("[ALERTS] BUY AAA x9 now, intraday, near 101.05\nStop loss 100.20 | Target 102.75"))
        self.assertTrue(self.notes.has("MOVE STOP LOSS AAA to 101.15 (breakeven)"))
        self.assertTrue(self.notes.has("SELL AAA x9 now (target)"))
        self.assertEqual(self.trades()[0]["mode"], "alerts")

    def test_alerts_stop_hit(self):
        cfg, clock, data = scenario(LOSER, mode="alerts")
        self.run_bot(cfg, clock, data)
        self.assertTrue(self.notes.has("STOP LOSS HIT AAA"))


class ReportTests(BotTestCase):
    def test_report_output(self):
        cfg, clock, data = scenario(WINNER)
        self.run_bot(cfg, clock, data)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            report(self.base)
        out = buf.getvalue()
        self.assertIn("trades          1", out)
        self.assertIn("win rate        100.0%", out)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            report(self.base, "live")
        self.assertIn("no trades yet", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
