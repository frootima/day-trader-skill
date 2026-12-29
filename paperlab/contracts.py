"""Historical quotes only. Match an equity trade to one long call or put."""

import math

import pandas as pd

from engine import rows
from signals import NY, option


def greeks(spot, strike, days, mid, direction):
    t = days / 365

    def value(vol, s=spot, years=t):
        return option(s, strike, years, vol, direction)

    lo, hi = 0.0001, 6.0
    if not value(lo) <= mid <= value(hi):
        return {}
    for _ in range(50):
        v = (lo + hi) / 2
        if value(v) < mid:
            lo = v
        else:
            hi = v
    bump = spot * 0.001
    up, down = value(v, spot + bump), value(v, spot - bump)
    return dict(
        iv=round(v, 5),
        delta=round((up - down) / (2 * bump), 4),
        gamma=round((up + down - 2 * mid) / bump**2, 5),
        theta=round(value(v, spot, t - 1 / 365) - mid, 5),
        vega=round(value(v + 0.01) - mid, 5),
    )


def simulate(db, book, data):
    df = data.copy()
    df["time"] = pd.to_datetime(df.time, utc=True).dt.tz_convert(NY)
    df["expiry"] = pd.to_datetime(df.expiry).dt.date
    if df.duplicated(["time", "symbol", "expiry", "strike", "type"]).any():
        raise ValueError("duplicate quotes")
    results = []
    for p in rows(db, "SELECT * FROM trades WHERE book=? AND closed IS NOT NULL", book):
        opened, closed = pd.Timestamp(p["opened"]), pd.Timestamp(p["closed"])
        kind = "call" if p["side"] == 1 else "put"
        chain = df[(df.symbol == p["symbol"]) & (df.type == kind)].copy()

        def snapshot(frame, stamp):
            frame = frame[
                (frame.time <= stamp) & (frame.time > stamp - pd.Timedelta(minutes=1))
            ]
            return frame.sort_values("time").drop_duplicates(
                ["expiry", "strike"], keep="last"
            )

        current = snapshot(chain, opened).copy()
        current["days"] = current.expiry.map(lambda x: (x - opened.date()).days)
        current = current[current.days.between(7, 45)]
        current = current[
            (current.ask > 0)
            & (current.bid > 0)
            & (current.ask >= current.bid)
            & (current.strike > 0)
            & (current.ask / current.bid <= 1.2)
        ]
        current["distance"] = abs(current.strike - p["entry"])
        row = dict(trade=p["id"], symbol=p["symbol"], type=kind)
        results.append(row)
        if current.empty:
            row.update(status="no liquid entry")
            continue
        q = current.sort_values(["distance", "expiry", "strike"]).iloc[0]
        row.update(
            strike=float(q.strike),
            expiry=str(q.expiry),
            premium=float(q.ask),
            **greeks(p["entry"], q.strike, q.days, (q.ask + q.bid) / 2, p["side"]),
        )
        exitq = snapshot(
            chain[(chain.strike == q.strike) & (chain.expiry == q.expiry)], closed
        )
        if (
            exitq.empty
            or not 0 <= exitq.iloc[0].bid <= exitq.iloc[0].ask
            or not math.isfinite(exitq.iloc[0].bid)
        ):
            row.update(status="no valid exit")
            continue
        row.update(
            status="closed", pnl=round(float(100 * (exitq.iloc[0].bid - q.ask) - 2), 2)
        )
    return results
