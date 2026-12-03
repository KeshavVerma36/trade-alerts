import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

import pandas as pd
import yfinance as yf

from bot import Bot, report
from broker import PaperBroker
from yahoo import INDEX

BASE = Path(__file__).resolve().parent


class Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += dt.timedelta(seconds=seconds)


class Silent:
    def send(self, text):
        pass


def get(tickers, **kw):
    return yf.download(tickers, progress=False, group_by="ticker", auto_adjust=False, threads=False, **kw)


def fetch(tickers, days):
    end = dt.date.today() + dt.timedelta(days=1)
    start = end - dt.timedelta(days=days)
    parts = []
    while start < end:
        stop = min(start + dt.timedelta(days=7), end)
        parts.append(get(tickers, start=start.isoformat(), end=stop.isoformat(), interval="1m"))
        start = stop
    df = pd.concat([p for p in parts if not p.empty])
    df = df[~df.index.duplicated()].sort_index()
    df.index = df.index.tz_convert("Asia/Kolkata")
    return df


def main(days=29, delay_minutes=1):
    cfg = json.loads((BASE / "config.json").read_text())
    tickers = [f"{s}.NS" for s in cfg["watchlist"]] + [INDEX]
    intraday = fetch(tickers, days)
    daily = get(tickers, period="3mo", interval="1d")
    naive = intraday.index.tz_localize(None)
    out = Path(tempfile.mkdtemp())
    for day in sorted(set(naive.date)):
        rows = intraday[naive.date == day]
        local = naive[naive.date == day]
        clock = Clock(dt.datetime.combine(day, dt.time(9, 5)))

        def download(t, period, interval, rows=rows, local=local, clock=clock):
            if interval == "1d":
                return daily
            return rows[local <= clock.now() - dt.timedelta(minutes=delay_minutes)]

        from yahoo import YahooData

        Bot(cfg, out, notify=Silent(), clock=clock, data=YahooData(cfg, download=download, clock=clock), broker=PaperBroker()).run()
        print(day, "done")
    print(f"\nresults in {out / 'trades.csv'}\n")
    report(out)
    return out


if __name__ == "__main__":
    main(*[int(a) for a in sys.argv[1:]])
