import gzip
import json
import os
import re
import ssl
from urllib.request import Request, urlopen

import pandas as pd

from engine import ROOT
from signals import COLS, NY, STEP, hours, validate

FIX = ROOT / "tests" / "fixtures"
DEMO = FIX / "trader-timemachine" / "TSLA-60d5m.json.gz"


def symbol(s):
    if not re.fullmatch("[A-Z]{1,5}([.-][A-Z])?", s):
        raise ValueError("invalid symbol")
    return s


def chart(raw, now):
    r = json.loads(raw)["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    stamp = pd.to_datetime(r["timestamp"], unit="s", utc=True).tz_convert(NY)
    f = pd.DataFrame(
        {k[0]: q[k] for k in ["open", "high", "low", "close", "volume"]}, index=stamp
    )
    f = f[(f.index.floor("5min") == f.index) & (f.index + STEP <= now)].dropna()
    keep = []
    for day, g in f.groupby(f.index.date):
        w = hours(str(day))
        if w:
            keep.append(g[(g.index >= w[0]) & (g.index < w[1])])
    return validate(pd.concat(keep))


def fixture():
    return chart(gzip.open(DEMO).read(), pd.Timestamp("2026-10-19 10:49", tz=NY))


def yahoo(sym, now):
    path = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + symbol(sym).replace(".", "-")
        + "?interval=5m&range=5d"
    )
    with urlopen(
        Request(path, headers={"User-Agent": "Mozilla/5.0"}), timeout=12
    ) as resp:
        raw = resp.read()
    if json.loads(raw)["chart"]["result"][0]["meta"]["symbol"].replace(
        ".", "-"
    ) != sym.replace(".", "-"):
        raise ValueError("symbol mismatch")
    return chart(raw, now)


def credentials():
    key = os.environ.get("ALPACA_API_KEY", "")
    secret = os.environ.get("ALPACA_SECRET_KEY", "")
    if (
        not key.startswith("PK")
        or not secret
        or os.getenv("ALPACA_PAPER_TRADE", "true").lower() != "true"
    ):
        raise ValueError("paper credentials required")
    return key, secret


def stream(db, syms):
    from websockets.sync.client import connect

    key, secret = credentials()
    symbols = list(dict.fromkeys(map(symbol, syms)))
    if not 1 <= len(symbols) <= 30:
        raise ValueError("select 1 to 30 symbols")
    db.execute(
        "CREATE TABLE IF NOT EXISTS minute(symbol TEXT,ts TEXT,o REAL,h REAL,l REAL,c REAL,v REAL,PRIMARY KEY(symbol,ts))"
    )
    with connect(
        "wss://stream.data.alpaca.markets/v2/iex",
        ssl=ssl.create_default_context(),
        open_timeout=12,
    ) as ws:

        def expect(msg):
            if json.loads(ws.recv(timeout=10))[0].get("msg") != msg:
                raise RuntimeError("stream handshake failed")

        expect("connected")
        ws.send(json.dumps(dict(action="auth", key=key, secret=secret)))
        expect("authenticated")
        ws.send(json.dumps(dict(action="subscribe", bars=symbols)))
        for packet in ws:
            for b in json.loads(packet):
                if b["T"] == "error":
                    raise RuntimeError("stream error " + str(b["code"]))
                if b["T"] == "b" and b["S"] in symbols:
                    with db:
                        db.execute(
                            "INSERT OR REPLACE INTO minute VALUES(?,?,?,?,?,?,?)",
                            (b["S"], b["t"], *[b[k] for k in COLS]),
                        )


def iex(db, sym, now):
    f = pd.read_sql(
        "SELECT * FROM minute WHERE symbol=? AND ts>=? ORDER BY ts",
        db,
        params=(sym, str((now - pd.Timedelta(days=7)).date())),
    )
    f.index = pd.to_datetime(f.ts, utc=True).dt.tz_convert(NY)
    f = f[f.index + pd.Timedelta(minutes=1) <= now]
    grouped = f.resample("5min")
    v = grouped.agg(dict(o="first", h="max", l="min", c="last", v="sum"))
    v = v[grouped.size() == 5]
    return validate(v.between_time("09:30", "15:55"))


def latest(db, sym, now):
    for src, fetch in [
        ("iex", lambda: iex(db, sym, now)),
        ("yahoo", lambda: yahoo(sym, now)),
    ]:
        try:
            f = fetch()
            if len(f) >= 35 and f.index[-1] + STEP == now.floor("5min"):
                today = f[f.index.date == now.date()]
                if len(today) * STEP == now.floor("5min") - hours(str(now.date()))[0]:
                    return src, f
        except Exception:
            continue
    raise ValueError("stale, missing or incomplete bars for " + sym)
