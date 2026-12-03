import csv
import datetime as dt
import json
import logging
import os
import sys
import time
from pathlib import Path

from broker import SEG, KotakClient, PaperBroker
from notify import Notifier
from strategy import SymbolState, evaluate, market_regime, round_tick, tick
from yahoo import YahooData

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
TIMES = ["or_start", "or_end", "holiday_check", "no_entry_after", "square_off", "market_close"]
FIELDS = [
    "date", "mode", "symbol", "side", "qty", "entry_time", "exit_time",
    "entry", "exit", "gross", "charges", "net", "reason",
]

log = logging.getLogger("bot")


class RealClock:
    def now(self):
        return dt.datetime.now(IST).replace(tzinfo=None)

    def sleep(self, seconds):
        time.sleep(seconds)


def charges(buy_value, sell_value):
    turnover = buy_value + sell_value
    exch = turnover * 0.0000297
    sebi = turnover * 0.000001
    return sell_value * 0.00025 + exch + sebi + buy_value * 0.00003 + 0.18 * (exch + sebi)


def hm(s):
    return dt.time.fromisoformat(s)


def iso(d):
    return d.isoformat(timespec="seconds")


class Bot:
    def __init__(self, cfg, base=".", notify=None, clock=None, data=None, broker=None):
        self.cfg = cfg
        self.base = Path(base)
        self.clock = clock or RealClock()
        self.notifier = notify or Notifier()
        self.data = data or (YahooData(cfg) if cfg.get("data") == "yahoo" else KotakClient(cfg))
        self.mode = cfg["mode"]
        self.live = self.mode == "live"
        self.alerts = self.mode == "alerts"
        self.broker = broker or (self.data if self.live else PaperBroker())
        self.t = {k: hm(cfg[k]) for k in TIMES}
        self.symbols = cfg["watchlist"]
        self.price_cap = min(cfg["max_price"], cfg["capital"] * cfg["leverage"])
        self.quotes = {}
        self.regime = "flat"
        self.today = self.clock.now().date().isoformat()
        self.deadline = self.clock.now() + dt.timedelta(minutes=cfg.get("max_runtime_minutes", 10 ** 6))
        self.state = self.load_state()
        self.syms = {
            s: SymbolState(s, *(self.state["or"] or {}).get(s, [None, None]), self.state["traded"].get(s, []))
            for s in self.symbols
        }

    def load_state(self):
        path = self.base / "state" / f"{self.today}.json"
        if path.exists():
            return json.loads(path.read_text())
        return {
            "trades": 0, "wins": 0, "net": 0.0, "streak": 0, "last_loss": None,
            "halted": None, "position": None, "pending": None,
            "traded": {}, "or": None, "holiday_checked": False,
        }

    def save(self):
        folder = self.base / "state"
        folder.mkdir(exist_ok=True)
        path = folder / f"{self.today}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state))
        os.replace(tmp, path)

    def say(self, text):
        msg = f"[{self.mode.upper()}] {text}"
        log.info(msg)
        self.notifier.send(msg)

    def run(self):
        now = self.clock.now()
        if now.weekday() >= 5 or now.time() >= self.t["market_close"]:
            log.info("market closed")
            return
        self.data.login()
        self.say(f"started, {len(self.symbols)} symbols")
        try:
            self.data.quotes(self.symbols)
        except Exception as e:
            log.warning("warm-up failed: %s", e)
        self.seed()
        if self.state["pending"]:
            self.finish_entry(0)
        while self.clock.now().time() < self.t["or_start"] and not self.state["position"]:
            target = dt.datetime.combine(self.clock.now().date(), self.t["or_start"])
            wait = (target - self.clock.now()).total_seconds()
            self.clock.sleep(max(1, min(30, wait)))
        fails = 0
        while True:
            try:
                if self.step():
                    break
                fails = 0
            except Exception as e:
                fails += 1
                log.exception("step failed")
                if fails == 1 or fails % 10 == 0:
                    self.say(f"ERROR {e!r}")
                if fails == 6:
                    try:
                        self.data.login()
                    except Exception as e2:
                        log.warning("relogin failed: %s", e2)
                if fails >= 30:
                    self.say("too many errors, giving up for the day")
                    if self.state["position"]:
                        self.exit_position("error")
                    break
            self.clock.sleep(self.cfg["poll_seconds"])
        self.finish()

    def seed(self):
        history = getattr(self.data, "history", None)
        if not history:
            return
        try:
            h = history(self.symbols, self.cfg["candle_minutes"], self.t["or_start"], self.t["or_end"])
        except Exception as e:
            log.warning("history failed: %s", e)
            return
        for sym, (candles, rng) in h.items():
            st = self.syms[sym]
            st.candles = candles
            if rng and st.or_high is None:
                st.or_high, st.or_low = rng
        log.info("seeded %d symbols from history", len(h))

    def closing(self, now):
        return now.time() >= self.t["square_off"] or now >= self.deadline

    def finish(self):
        s = self.state
        if s["position"]:
            self.say(f"POSITION STILL OPEN {s['position']['symbol']} x{s['position']['qty']}, check broker app")
        self.say(f"day done: trades {s['trades']}, wins {s['wins']}, net {s['net']:.2f}, halted: {s['halted']}")
        self.save()
        for target in {id(self.data): self.data, id(self.broker): self.broker}.values():
            target.logout()

    def step(self):
        now = self.clock.now()
        t = now.time()
        s = self.state
        if t >= self.t["market_close"]:
            return True
        if (self.base / "STOP").exists():
            self.say("STOP file found, closing everything")
            s["halted"] = "stop file"
            if s["position"]:
                self.exit_position("stop_file")
            return True
        self.quotes = self.data.quotes(self.symbols)
        self.broker.on_quotes(self.quotes)
        try:
            nq = self.data.index()
        except Exception:
            nq = None
        self.regime = market_regime(nq.ltp, nq.open, self.cfg["regime_band_pct"]) if nq else "flat"
        if not s["holiday_checked"] and t >= self.t["holiday_check"] and not s["position"]:
            s["holiday_checked"] = True
            self.save()
            if sum(q.volume for q in self.quotes.values()) == 0:
                self.say("no volume in any stock, market holiday, stopping")
                return True
        in_or = self.t["or_start"] <= t < self.t["or_end"]
        closed = {}
        for sym, q in self.quotes.items():
            if q.ltp <= 0:
                continue
            c = self.syms[sym].update(q, now, self.cfg["candle_minutes"], in_or)
            if c:
                closed[sym] = c
        if t >= self.t["or_end"] and s["or"] is None:
            s["or"] = {k: [v.or_high, v.or_low] for k, v in self.syms.items() if v.or_high and v.or_low}
            self.save()
        p = s["position"]
        if p:
            self.manage(p, closed, now)
        elif not s["halted"]:
            self.maybe_enter(now, closed)
        if not s["position"]:
            if s["halted"] or s["trades"] >= self.cfg["max_trades"] or self.closing(now):
                return True
        return False

    def maybe_enter(self, now, closed):
        s, cfg = self.state, self.cfg
        if s["trades"] >= cfg["max_trades"] or now.time() >= self.t["no_entry_after"]:
            return
        if s["last_loss"]:
            until = dt.datetime.fromisoformat(s["last_loss"]) + dt.timedelta(minutes=cfg["cooldown_minutes"])
            if now < until:
                return
        found = []
        for sym, c in closed.items():
            if c.start.time() < self.t["or_end"]:
                continue
            q = self.quotes[sym]
            if q.ltp > self.price_cap:
                continue
            sig = evaluate(self.syms[sym], c, q, self.regime, cfg)
            if sig:
                found.append(sig)
        if found:
            self.enter(max(found, key=lambda x: x.score))

    def enter(self, sig):
        cfg, s = self.cfg, self.state
        q = self.quotes[sig.symbol]
        st = self.syms[sig.symbol]
        st.traded.add(sig.side)
        s["traded"][sig.symbol] = sorted(st.traded)
        dist = abs(q.ltp - sig.stop)
        risk = cfg["capital"] * cfg["risk_pct"] / 100
        qty = int(min(risk // dist, cfg["capital"] * cfg["leverage"] // q.ltp))
        if qty < 1:
            self.save()
            log.info("skip %s: quantity is zero", sig.symbol)
            return
        slip = cfg["entry_slippage_pct"] / 100
        if sig.side == "B":
            price = round_tick(q.ltp * (1 + slip), "up")
        else:
            price = round_tick(q.ltp * (1 - slip), "down")
        try:
            oid = self.broker.place(sig.symbol, sig.side, qty, price)
        except Exception as e:
            self.save()
            self.say(f"ENTRY REJECTED {sig.symbol} {sig.side}: {e}")
            return
        s["pending"] = {
            "symbol": sig.symbol, "side": sig.side, "qty": qty, "order_id": oid,
            "stop": sig.stop, "limit": price,
        }
        self.save()
        self.finish_entry(cfg["entry_wait_seconds"])

    def wait_order(self, oid, seconds):
        start = self.clock.now()
        while True:
            st = self.broker.status(oid)
            if st["state"] != "open":
                return st
            if (self.clock.now() - start).total_seconds() >= seconds:
                return st
            self.clock.sleep(2)

    def safe_cancel(self, oid):
        try:
            self.broker.cancel(oid)
            return True
        except Exception as e:
            log.info("cancel %s: %s", oid, e)
            return False

    def finish_entry(self, wait):
        s, cfg = self.state, self.cfg
        p = s["pending"]
        st = self.wait_order(p["order_id"], wait)
        if st["state"] == "open":
            self.safe_cancel(p["order_id"])
            st = self.broker.status(p["order_id"])
        s["pending"] = None
        if st["filled"] <= 0:
            self.save()
            self.say(f"entry not filled {p['symbol']} {p['side']} {st['state']} {st['reason']}")
            return
        qty = st["filled"]
        fill = st["avg"] or p["limit"]
        sign = 1 if p["side"] == "B" else -1
        stop = p["stop"]
        if sign * (fill - stop) <= 0:
            stop = round_tick(fill * (1 - sign * cfg["stop_min_pct"] / 100))
        risk = abs(fill - stop)
        pos = {
            "symbol": p["symbol"], "side": p["side"], "qty": qty, "entry": fill,
            "stop": stop, "risk": risk, "target": round_tick(fill + sign * cfg["target_r"] * risk),
            "entry_time": iso(self.clock.now()), "sl_id": None, "sl_reason": "stop",
            "be": False, "exit_filled": 0, "exit_value": 0.0,
        }
        s["position"] = pos
        s["trades"] += 1
        self.save()
        if self.alerts:
            self.say(
                f"{'BUY' if sign > 0 else 'SHORT SELL'} {pos['symbol']} x{qty} now, intraday, near {fill:.2f}\n"
                f"Stop loss {stop:.2f} | Target {pos['target']:.2f}"
            )
        else:
            self.say(
                f"ENTRY {'LONG' if sign > 0 else 'SHORT'} {pos['symbol']} x{qty} @ {fill:.2f} "
                f"SL {stop:.2f} TP {pos['target']:.2f}"
            )
        self.place_stop(pos)

    def place_stop(self, p):
        buf = self.cfg["sl_limit_buffer_pct"] / 100
        if p["side"] == "B":
            side, limit = "S", round_tick(p["stop"] * (1 - buf), "down")
        else:
            side, limit = "B", round_tick(p["stop"] * (1 + buf), "up")
        try:
            p["sl_id"] = self.broker.place(p["symbol"], side, p["qty"], limit, "SL", p["stop"])
        except Exception as e:
            p["sl_id"] = None
            self.save()
            self.say(f"STOP ORDER FAILED {p['symbol']}: {e}; exiting")
            self.exit_position("stop_failed")
            return False
        self.save()
        return True

    def check_stop(self, p):
        if not p["sl_id"]:
            return not self.place_stop(p)
        st = self.broker.status(p["sl_id"])
        if st["state"] == "filled":
            self.close(p, st["avg"], p["sl_reason"])
            return True
        if st["state"] == "dead":
            self.say(f"stop order {st['state']} {st['reason']}, replacing")
            return not self.place_stop(p)
        return False

    def move_stop(self, p, new_stop):
        old = p["sl_id"]
        if old and not self.safe_cancel(old):
            st = self.broker.status(old)
            if st["state"] == "filled":
                self.close(p, st["avg"], p["sl_reason"])
                return
        p["stop"] = new_stop
        p["sl_id"] = None
        if self.alerts:
            self.say(f"MOVE STOP LOSS {p['symbol']} to {new_stop:.2f} ({p['sl_reason']})")
        else:
            self.say(f"{p['sl_reason'].upper()} {p['symbol']} stop -> {new_stop:.2f}")
        self.place_stop(p)

    def manage(self, p, closed, now):
        cfg = self.cfg
        if p.get("exiting"):
            if now >= dt.datetime.fromisoformat(p["retry_at"]):
                self.exit_position(p["exit_reason"])
            return
        if self.closing(now):
            self.exit_position("squareoff")
            return
        if self.check_stop(p):
            return
        q = self.quotes.get(p["symbol"])
        if q is None or q.ltp <= 0:
            return
        sign = 1 if p["side"] == "B" else -1
        ltp = q.ltp
        if sign * (ltp - p["stop"]) < -p["stop"] * cfg["sl_limit_buffer_pct"] / 100:
            self.exit_position("stop_gap")
            return
        if sign * (ltp - p["target"]) >= 0:
            self.exit_position("target")
            return
        if not p["be"] and sign * (ltp - p["entry"]) >= cfg["breakeven_r"] * p["risk"]:
            p["be"] = True
            p["sl_reason"] = "breakeven"
            lock = p["entry"] * (1 + sign * cfg["breakeven_buffer_pct"] / 100)
            self.move_stop(p, round_tick(lock, "up" if sign > 0 else "down"))
            return
        c = closed.get(p["symbol"])
        if c and p["be"] and c.start > dt.datetime.fromisoformat(p["entry_time"]):
            new = c.low if sign > 0 else c.high
            if sign * (new - p["stop"]) > 0 and sign * (ltp - new) > tick(ltp):
                p["sl_reason"] = "trail"
                self.move_stop(p, round_tick(new))

    def exit_position(self, reason):
        cfg, p = self.cfg, self.state["position"]
        if p["sl_id"] and not self.safe_cancel(p["sl_id"]):
            st = self.broker.status(p["sl_id"])
            if st["state"] == "filled":
                self.close(p, st["avg"], p["sl_reason"])
                return
        p["sl_id"] = None
        long = p["side"] == "B"
        remaining = p["qty"] - p["exit_filled"]
        slips = cfg["exit_slippage_pct"]
        for i in range(cfg["exit_retries"]):
            if remaining <= 0:
                break
            q = self.quotes.get(p["symbol"])
            ltp = q.ltp if q and q.ltp > 0 else p["entry"]
            slip = slips[min(i, len(slips) - 1)] / 100
            if long:
                side, price = "S", round_tick(ltp * (1 - slip), "down")
            else:
                side, price = "B", round_tick(ltp * (1 + slip), "up")
            try:
                oid = self.broker.place(p["symbol"], side, remaining, price)
            except Exception as e:
                log.warning("exit order failed: %s", e)
                self.clock.sleep(1)
                continue
            st = self.wait_order(oid, cfg["exit_wait_seconds"])
            if st["state"] == "open":
                self.safe_cancel(oid)
                st = self.broker.status(oid)
            if st["filled"] > 0:
                p["exit_filled"] += st["filled"]
                p["exit_value"] += st["filled"] * st["avg"]
                remaining -= st["filled"]
            self.save()
        if remaining <= 0:
            self.close(p, p["exit_value"] / p["exit_filled"], reason)
            return
        if not p.get("exiting"):
            self.say(f"EXIT NOT COMPLETE {p['symbol']} {remaining} left, reason {reason}")
        p["exiting"] = True
        p["exit_reason"] = reason
        p["retry_at"] = iso(self.clock.now() + dt.timedelta(seconds=30))
        self.save()

    def close(self, p, price, reason):
        s, cfg = self.state, self.cfg
        long = p["side"] == "B"
        buy, sell = (p["entry"], price) if long else (price, p["entry"])
        gross = (sell - buy) * p["qty"]
        fees = charges(buy * p["qty"], sell * p["qty"])
        net = gross - fees
        now = self.clock.now()
        row = {
            "date": self.today, "mode": self.mode, "symbol": p["symbol"],
            "side": "LONG" if long else "SHORT", "qty": p["qty"], "entry_time": p["entry_time"],
            "exit_time": iso(now), "entry": round(p["entry"], 2), "exit": round(price, 2),
            "gross": round(gross, 2), "charges": round(fees, 2), "net": round(net, 2), "reason": reason,
        }
        path = self.base / "trades.csv"
        new = not path.exists()
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)
        s["position"] = None
        s["net"] += net
        if net < 0:
            s["streak"] += 1
            s["last_loss"] = iso(now)
        else:
            s["streak"] = 0
            s["wins"] += 1
        if s["net"] <= -cfg["max_daily_loss"]:
            s["halted"] = "daily loss limit"
        elif s["streak"] >= cfg["max_consecutive_losses"]:
            s["halted"] = "consecutive losses"
        self.save()
        if self.alerts and reason not in ("stop", "breakeven", "trail"):
            self.say(
                f"{'SELL' if long else 'BUY BACK'} {p['symbol']} x{p['qty']} now ({reason}), near {price:.2f}\n"
                f"Tool result {net:+.2f}, day {s['net']:+.2f}"
            )
        elif self.alerts:
            self.say(
                f"STOP LOSS HIT {p['symbol']} near {price:.2f}, check Groww that your stop order filled\n"
                f"Tool result {net:+.2f}, day {s['net']:+.2f}"
            )
        else:
            self.say(
                f"EXIT {p['symbol']} {row['side']} x{p['qty']} @ {price:.2f} ({reason}) "
                f"net {net:+.2f}, day {s['net']:+.2f}"
            )
        if s["halted"]:
            self.say(f"trading halted for the day: {s['halted']}")


def load_env(path):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def pid_alive(pid):
    if os.name != "posix":
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_lock(path):
    if path.exists():
        try:
            pid = int(path.read_text())
        except ValueError:
            pid = 0
        if pid and pid_alive(pid):
            return False
    path.write_text(str(os.getpid()))
    return True


def setup_logging(base):
    (base / "logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.FileHandler(base / "logs" / "bot.log"), logging.StreamHandler()],
    )


def run(cfg, base):
    lock = base / ".lock"
    if not acquire_lock(lock):
        print("another instance is running")
        return 1
    notifier = Notifier()
    try:
        Bot(cfg, base, notify=notifier).run()
        return 0
    except Exception as e:
        log.exception("crashed")
        notifier.send(f"BOT CRASHED: {e!r}. Check broker app for open positions.")
        return 1
    finally:
        lock.unlink(missing_ok=True)


def check(cfg):
    from pprint import pprint

    if cfg.get("data") == "yahoo":
        y = YahooData(cfg)
        pprint(y.quotes(cfg["watchlist"]))
        print("index", y.index())
        h = y.history(cfg["watchlist"][:3], cfg["candle_minutes"], hm(cfg["or_start"]), hm(cfg["or_end"]))
        for s, (candles, rng) in h.items():
            print(s, "candles", len(candles), "opening range", rng)
        return 0
    client = KotakClient(cfg)
    client.login()
    sym = cfg["watchlist"][0]
    print("search_scrip")
    pprint(client.api.search_scrip(exchange_segment=SEG, symbol=sym))
    tok = client.token(sym)
    print("token", tok)
    print("quotes raw")
    pprint(client.api.quotes(instrument_tokens=[{"instrument_token": tok, "exchange_segment": SEG}], quote_type="all"))
    print("quotes parsed")
    pprint(client.quotes([sym]))
    print("index raw")
    try:
        pprint(client.api.quotes(
            instrument_tokens=[{"instrument_token": cfg["index_token"], "exchange_segment": SEG}],
            quote_type="all",
        ))
    except Exception as e:
        print("ERROR", e)
    print("index parsed")
    pprint(client.index())
    print("order_report")
    pprint(client.api.order_report())
    client.logout()
    return 0


def report(base, mode=None):
    path = base / "trades.csv"
    if not path.exists():
        print("no trades yet")
        return 0
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    if mode:
        rows = [r for r in rows if r["mode"] == mode]
    if not rows:
        print("no trades yet")
        return 0
    nets = [float(r["net"]) for r in rows]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    peak = equity = drawdown = 0.0
    for x in nets:
        equity += x
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    days = {}
    for r in rows:
        days[r["date"]] = days.get(r["date"], 0.0) + float(r["net"])
    print(f"trades          {len(rows)}")
    print(f"win rate        {len(wins) / len(rows) * 100:.1f}%")
    print(f"gross           {sum(float(r['gross']) for r in rows):+.2f}")
    print(f"charges         {sum(float(r['charges']) for r in rows):.2f}")
    print(f"net             {sum(nets):+.2f}")
    print(f"avg win         {sum(wins) / len(wins) if wins else 0:+.2f}")
    print(f"avg loss        {sum(losses) / len(losses) if losses else 0:+.2f}")
    print(f"profit factor   {sum(wins) / -sum(losses) if sum(losses) < 0 else float('inf'):.2f}")
    print(f"max drawdown    {drawdown:.2f}")
    print(f"green days      {sum(1 for v in days.values() if v > 0)}/{len(days)}")
    print(f"50+ trades and net positive: {len(rows) >= 50 and sum(nets) > 0}")
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "run"
    base = Path(__file__).resolve().parent
    load_env(base / ".env")
    cfg = json.loads((base / "config.json").read_text())
    if cmd == "report":
        return report(base, argv[2] if len(argv) > 2 else None)
    setup_logging(base)
    if cmd == "ping":
        Notifier().send(f"[{cfg['mode'].upper()}] Test alert: notifications are working")
        return 0
    if cmd == "check":
        return check(cfg)
    if cmd == "run":
        return run(cfg, base)
    print("usage: python bot.py [run|check|report [alerts|paper|live]]")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
