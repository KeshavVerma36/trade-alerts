WORLD = {}


def reset():
    WORLD.clear()
    WORLD.update(
        scrips={"AAA": "1001", "BBB": "1002"},
        orders={},
        n=0,
        last={},
        source=None,
        reject=False,
        wrap=False,
        calls=[],
    )


reset()


def fill_all():
    tokens = {f"{s}-EQ": t for s, t in WORLD["scrips"].items()}
    for o in WORLD["orders"].values():
        if o["ordSt"] not in ("open", "trigger pending"):
            continue
        ltp = WORLD["last"].get(tokens[o["trdSym"]])
        if ltp is None:
            continue
        buy = o["trnsTp"] == "B"
        if o["type"] == "SL" and not (ltp >= o["trigger"] if buy else ltp <= o["trigger"]):
            continue
        if not (ltp <= o["price"] if buy else ltp >= o["price"]):
            continue
        o.update(ordSt="complete", fldQty=o["qty"], avgPrc=ltp)


class NeoAPI:
    def __init__(self, consumer_key=None, environment=None, access_token=None, neo_fin_key=None):
        WORLD["calls"].append(("init", consumer_key, environment))

    def totp_login(self, mobile_number, ucc, totp):
        WORLD["calls"].append(("totp_login", mobile_number, ucc, totp))
        return {"data": {"status": "success"}}

    def totp_validate(self, mpin):
        WORLD["calls"].append(("totp_validate", mpin))
        return {"data": {"status": "success"}}

    def search_scrip(self, exchange_segment, symbol, **kw):
        tok = WORLD["scrips"].get(symbol)
        if not tok:
            return []
        return [
            {"pSymbol": "9999", "pTrdSymbol": f"{symbol}-BE"},
            {"pSymbol": tok, "pTrdSymbol": f"{symbol}-EQ"},
        ]

    def quotes(self, instrument_tokens, quote_type="all", **kw):
        rows = WORLD["source"]([t["instrument_token"] for t in instrument_tokens])
        for r in rows:
            WORLD["last"][r["exchange_token"]] = float(r["ltp"])
        return {"data": rows} if WORLD["wrap"] else rows

    def place_order(self, **kw):
        WORLD["calls"].append(("place_order", kw))
        if WORLD["reject"]:
            return {"stat": "Not_Ok", "emsg": "rejected"}
        WORLD["n"] += 1
        oid = str(1000 + WORLD["n"])
        WORLD["orders"][oid] = {
            "nOrdNo": oid,
            "ordSt": "trigger pending" if kw["order_type"] == "SL" else "open",
            "fldQty": "0",
            "avgPrc": "0",
            "qty": kw["quantity"],
            "trdSym": kw["trading_symbol"],
            "trnsTp": kw["transaction_type"],
            "type": kw["order_type"],
            "price": float(kw["price"]),
            "trigger": float(kw["trigger_price"]),
        }
        return {"stat": "Ok", "nOrdNo": oid}

    def order_report(self):
        fill_all()
        rows = []
        for o in WORLD["orders"].values():
            row = {k: o[k] for k in ("nOrdNo", "ordSt", "fldQty", "avgPrc", "qty", "trdSym", "trnsTp")}
            row["qty"] = o["qty"]
            row["fldQty"] = str(o["fldQty"])
            row["avgPrc"] = str(o["avgPrc"])
            rows.append(row)
        return {"data": rows}

    def cancel_order(self, order_id):
        fill_all()
        o = WORLD["orders"].get(order_id)
        if not o or o["ordSt"] not in ("open", "trigger pending"):
            return {"stat": "Not_Ok", "emsg": "not cancellable"}
        o["ordSt"] = "cancelled"
        return {"stat": "Ok"}

    def logout(self):
        WORLD["calls"].append(("logout",))
        return {"stat": "Ok"}
