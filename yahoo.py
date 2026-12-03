import datetime as dt

from strategy import Candle, Quote

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
INDEX = "^NSEI"


def default_download(tickers, period, interval):
    import yfinance as yf

    return yf.download(
        tickers, period=period, interval=interval, progress=False,
        group_by="ticker", auto_adjust=False, threads=False,
    )


def split(df, ticker):
    if df is None or df.empty:
        return None
    if getattr(df.columns, "nlevels", 1) > 1:
        if ticker not in df.columns.get_level_values(0):
            return None
        df = df[ticker]
    df = df.dropna(subset=["Close"])
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df.index = df.index.tz_convert(IST)
    return df


class YahooData:
    def __init__(self, cfg=None, download=None, clock=None, max_age=20):
        self.cfg = cfg or {}
        self.download = download or default_download
        self.clock = clock
        self.max_age = max_age
        self.frame = None
        self.fetched = None
        self.prev = {}

    def now(self):
        return self.clock.now() if self.clock else dt.datetime.now(IST).replace(tzinfo=None)

    def login(self):
        pass

    def logout(self):
        pass

    def on_quotes(self, quotes):
        pass

    def tickers(self, symbols):
        return [f"{s}.NS" for s in symbols] + [INDEX]

    def load(self, symbols):
        now = self.now()
        if self.frame is not None and self.fetched and (now - self.fetched).total_seconds() < self.max_age:
            return self.frame
        if not self.prev:
            self.load_prev(symbols)
        self.frame = self.download(self.tickers(symbols), "1d", "1m")
        self.fetched = now
        return self.frame

    def load_prev(self, symbols):
        df = self.download(self.tickers(symbols), "5d", "1d")
        today = self.now().date()
        for t in self.tickers(symbols):
            d = split(df, t)
            if d is None:
                continue
            d = d[d.index.date < today]
            if len(d):
                self.prev[t] = float(d["Close"].iloc[-1])

    def today(self, df, ticker):
        d = split(df, ticker)
        if d is None:
            return None
        d = d[d.index.date == self.now().date()]
        return d if len(d) else None

    def quote(self, symbol, ticker, df):
        prev = self.prev.get(ticker, 0.0)
        d = self.today(df, ticker)
        if d is None:
            return Quote(symbol, prev, 0, 0, prev, prev, prev, prev)
        vol = float(d["Volume"].sum())
        typical = (d["High"] + d["Low"] + d["Close"]) / 3
        vwap = float((typical * d["Volume"]).sum() / vol) if vol > 0 else float(d["Close"].iloc[-1])
        return Quote(
            symbol, float(d["Close"].iloc[-1]), vol, vwap, float(d["Open"].iloc[0]),
            float(d["High"].max()), float(d["Low"].min()), prev,
        )

    def quotes(self, symbols):
        df = self.load(symbols)
        out = {s: self.quote(s, f"{s}.NS", df) for s in symbols}
        out = {s: q for s, q in out.items() if q.ltp > 0}
        if not out:
            raise RuntimeError("no yahoo quotes")
        return out

    def index(self):
        if self.frame is None or self.today(self.frame, INDEX) is None:
            return None
        return self.quote("NIFTY", INDEX, self.frame)

    def history(self, symbols, minutes, or_start, or_end):
        df = self.load(symbols)
        now = self.now()
        out = {}
        for s in symbols:
            d = self.today(df, f"{s}.NS")
            if d is None:
                continue
            d = d.tz_localize(None)
            bars = d.resample(f"{minutes}min").agg(
                {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
            ).dropna(subset=["Close"])
            candles = [
                Candle(t.to_pydatetime(), float(r.Open), float(r.High), float(r.Low), float(r.Close), float(r.Volume))
                for t, r in bars.iterrows()
                if t.to_pydatetime() + dt.timedelta(minutes=minutes) <= now
            ]
            w = d[(d.index.time >= or_start) & (d.index.time < or_end)]
            rng = [float(w["High"].max()), float(w["Low"].min())] if len(w) and now.time() >= or_end else None
            out[s] = (candles, rng)
        return out
