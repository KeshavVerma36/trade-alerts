import logging
import os

from strategy import Quote

log = logging.getLogger("broker")

SEG = "nse_cm"


def rows_of(resp):
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict):
        data = resp.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return [data]
    return []


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def failed(resp):
    if not isinstance(resp, dict):
        return False
    return bool(resp.get("error")) or str(resp.get("stat", "")).lower() == "not_ok"


def order_id_of(resp):
    if not isinstance(resp, dict):
        return None
    oid = resp.get("nOrdNo")
    if oid is None and isinstance(resp.get("data"), dict):
        oid = resp["data"].get("nOrdNo")
    return str(oid) if oid else None


def parse_quote(symbol, row):
    ohlc = row.get("ohlc") or {}
    return Quote(
        symbol,
        num(row.get("ltp")),
        num(row.get("last_volume")),
        num(row.get("avg_cost")),
        num(ohlc.get("open")),
        num(ohlc.get("high")),
        num(ohlc.get("low")),
        num(ohlc.get("close")),
    )


def classify(row):
    s = str(row.get("ordSt", "")).lower()
    if any(k in s for k in ("reject", "cancel", "lapse", "expire")):
        state = "dead"
    elif "partial" in s:
        state = "open"
    elif any(k in s for k in ("complete", "traded", "filled")):
        state = "filled"
    else:
        state = "open"
    return {
        "state": state,
        "filled": int(num(row.get("fldQty"))),
        "avg": num(row.get("avgPrc")),
        "reason": str(row.get("rejRsn", "")),
    }


class KotakClient:
    def __init__(self, cfg=None):
        self.cfg = cfg or {}
        self.api = None
        self.scrips = {}

    def login(self):
        import pyotp
        from neo_api_client import NeoAPI

        env = os.environ
        self.api = NeoAPI(
            consumer_key=env["KOTAK_CONSUMER_KEY"],
            environment="prod",
            access_token=None,
            neo_fin_key=None,
        )
        r = self.api.totp_login(
            mobile_number=env["KOTAK_MOBILE"],
            ucc=env["KOTAK_UCC"],
            totp=pyotp.TOTP(env["KOTAK_TOTP_SECRET"]).now(),
        )
        if failed(r):
            raise RuntimeError(f"totp_login failed: {r}")
        r = self.api.totp_validate(mpin=env["KOTAK_MPIN"])
        if failed(r):
            raise RuntimeError(f"totp_validate failed: {r}")

    def logout(self):
        try:
            self.api.logout()
        except Exception as e:
            log.warning("logout failed: %s", e)

    def token(self, symbol):
        if symbol in self.scrips:
            return self.scrips[symbol]
        rows = rows_of(self.api.search_scrip(exchange_segment=SEG, symbol=symbol))
        hit = next((r for r in rows if r.get("pTrdSymbol") == f"{symbol}-EQ"), None)
        if hit is None:
            log.warning("symbol not found: %s", symbol)
        self.scrips[symbol] = str(hit["pSymbol"]) if hit else None
        return self.scrips[symbol]

    def raw_quotes(self, tokens):
        out = []
        for i in range(0, len(tokens), 50):
            chunk = tokens[i:i + 50]
            r = self.api.quotes(
                instrument_tokens=[{"instrument_token": t, "exchange_segment": SEG} for t in chunk],
                quote_type="all",
            )
            if failed(r):
                raise RuntimeError(f"quotes failed: {r}")
            out.extend(rows_of(r))
        return out

    def quotes(self, symbols):
        by_token = {}
        for s in symbols:
            tok = self.token(s)
            if tok:
                by_token[tok] = s
        out = {}
        for row in self.raw_quotes(list(by_token)):
            sym = by_token.get(str(row.get("exchange_token")))
            if sym:
                out[sym] = parse_quote(sym, row)
        if not out:
            raise RuntimeError("no quotes returned")
        return out

    def index(self):
        try:
            rows = self.raw_quotes([self.cfg.get("index_token", "Nifty 50")])
            q = parse_quote("NIFTY", rows[0]) if rows else None
            return q if q and q.ltp > 0 else None
        except Exception as e:
            log.warning("index quote failed: %s", e)
            return None

    def on_quotes(self, quotes):
        pass

    def place(self, symbol, side, qty, price, order_type="L", trigger=0):
        r = self.api.place_order(
            exchange_segment=SEG,
            product="MIS",
            price=f"{price:.2f}",
            order_type=order_type,
            quantity=str(int(qty)),
            validity="DAY",
            trading_symbol=f"{symbol}-EQ",
            transaction_type=side,
            trigger_price=f"{trigger:.2f}" if trigger else "0",
        )
        oid = order_id_of(r)
        if not oid:
            raise RuntimeError(f"order not accepted: {r}")
        return oid

    def cancel(self, oid):
        r = self.api.cancel_order(order_id=str(oid))
        if failed(r):
            raise RuntimeError(f"cancel failed: {r}")

    def status(self, oid):
        for row in rows_of(self.api.order_report()):
            if str(row.get("nOrdNo")) == str(oid):
                return classify(row)
        return {"state": "open", "filled": 0, "avg": 0.0, "reason": "not in order book"}


class PaperBroker:
    def __init__(self):
        self.orders = {}
        self.prices = {}
        self.n = 0

    def on_quotes(self, quotes):
        self.prices = {s: q.ltp for s, q in quotes.items()}

    def place(self, symbol, side, qty, price, order_type="L", trigger=0):
        self.n += 1
        oid = f"P{self.n}"
        self.orders[oid] = {
            "symbol": symbol, "side": side, "qty": int(qty), "price": price,
            "type": order_type, "trigger": trigger, "state": "open", "filled": 0, "avg": 0.0,
        }
        return oid

    def fill(self, o):
        ltp = self.prices.get(o["symbol"])
        if o["state"] != "open" or not ltp:
            return
        buy = o["side"] == "B"
        if o["type"] == "SL":
            if not (ltp >= o["trigger"] if buy else ltp <= o["trigger"]):
                return
        if not (ltp <= o["price"] if buy else ltp >= o["price"]):
            return
        o.update(state="filled", filled=o["qty"], avg=ltp)

    def status(self, oid):
        o = self.orders[oid]
        self.fill(o)
        return {"state": o["state"], "filled": o["filled"], "avg": o["avg"], "reason": ""}

    def cancel(self, oid):
        o = self.orders[oid]
        self.fill(o)
        if o["state"] != "open":
            raise RuntimeError("order not open")
        o["state"] = "dead"

    def logout(self):
        pass
