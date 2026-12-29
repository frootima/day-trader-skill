"""All timestamps are bar OPEN times in New York. Features use closed bars."""

import math
from functools import lru_cache

import exchange_calendars as xc
import numpy as np
import pandas as pd

NY = "America/New_York"
STEP = pd.Timedelta(minutes=5)
COLS = ["o", "h", "l", "c", "v"]
FEATURES = [
    "trend",
    "relative",
    "rvol",
    "rsi",
    "distance",
    "hist",
    "volatility",
    "direction",
    "news",
    "market",
]
STRATEGIES = [
    "ORB",
    "VWAP",
    "MACD",
    "RSI",
    "Momentum",
    "Mean reversion",
    "Volume",
    "News",
]


@lru_cache(None)
def hours(day):
    cal = xc.get_calendar("XNYS")
    if not cal.is_session(day):
        return None
    return tuple(
        t.tz_convert(NY) for t in (cal.session_open(day), cal.session_close(day))
    )


def validate(frame):
    f = frame[COLS].astype(float).sort_index()
    if f.empty or f.index.tz is None or f.index.has_duplicates or f.index.hasnans:
        raise ValueError("missing or duplicate timestamp")
    f.index = f.index.tz_convert(NY)
    if (
        not np.isfinite(f.values).all()
        or (f.v < 0).any()
        or (f.l <= 0).any()
        or (f.h < f[["o", "c", "l"]].max(axis=1)).any()
        or (f.l > f[["o", "c"]].min(axis=1)).any()
    ):
        raise ValueError("invalid OHLCV")
    return f


def features(frame):
    f = validate(frame)
    c = f.c
    ema = lambda x, n: x.ewm(span=n, adjust=False, min_periods=n).mean()
    macd = ema(c, 12) - ema(c, 26)
    f["hist"] = (macd - ema(macd, 9)) / c
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    f["rsi"] = (100 * gain / (gain + loss)).where(gain + loss != 0, 50)
    f["atr"] = (
        pd.concat([f.h - f.l, (f.h - c.shift()).abs(), (f.l - c.shift()).abs()], axis=1)
        .max(axis=1)
        .rolling(14)
        .mean()
    )
    f["volatility"] = f.atr / c
    f["momentum"] = c.pct_change(3)
    f["rvol"] = f.v / f.v.shift().rolling(20).mean().replace(0, np.nan)
    dates = f.index.date
    f["vwap"] = (((f.h + f.l + c) / 3) * f.v).groupby(dates).cumsum() / f.v.groupby(
        dates
    ).cumsum().replace(0, np.nan)
    f["distance"] = (c - f.vwap) / f.atr.replace(0, np.nan)
    f["trend"] = c / f.o.groupby(dates).transform("first") - 1
    return f


def classify(move):
    if not math.isfinite(move):
        return "unknown"
    return "bull" if move >= 0.002 else "bear" if move <= -0.002 else "range"


def triggers(p, b, hi, lo, news):
    def cross(a, z):
        return 1 if a <= 0 < z else -1 if a >= 0 > z else 0

    orb = 1 if p.c <= hi < b.c else -1 if p.c >= lo > b.c else 0
    mom = 1 if b.momentum > 0.004 else -1 if b.momentum < -0.004 else 0
    return dict(
        zip(
            STRATEGIES,
            [
                orb,
                cross(p.distance, b.distance),
                cross(p.hist, b.hist),
                1 if p.rsi <= 30 < b.rsi else -1 if p.rsi >= 70 > b.rsi else 0,
                mom,
                1
                if p.distance <= -2 < b.distance
                else -1
                if p.distance >= 2 > b.distance
                else 0,
                mom if b.rvol >= 1.5 else 0,
                mom if news * mom > 0 else 0,
            ],
        )
    )


def candidates(sym, f, market, news):
    for day, g in f.groupby(f.index.date):
        session = hours(str(day))
        if not session:
            continue
        start, end = session
        hi = g.h.iloc[:3].max()
        lo = g.l.iloc[:3].min()
        records = list(g.itertuples())
        for i in range(3, len(g)):
            t = g.index[i]
            if t != start + i * STEP or t + STEP > end - 6 * STEP:
                break
            p, b = records[i - 1], records[i]
            if (
                not np.isfinite(
                    [b.hist, b.rvol, b.distance, b.rsi, b.atr, b.momentum]
                ).all()
                or b.atr <= 0
            ):
                continue
            m = market.get(t, float("nan"))
            regime = classify(m)
            sentiment = sum(
                v for ts, v in news if t + STEP - pd.Timedelta("60min") < ts <= t + STEP
            )
            for strategy, d in triggers(p, b, hi, lo, sentiment).items():
                if not d:
                    continue
                reason = ""
                if regime == "unknown":
                    reason = "benchmark missing"
                elif b.c < 5 or b.v <= 0:
                    reason = "price or volume"
                elif strategy in ("RSI", "Mean reversion") and regime != "range":
                    reason = "requires range"
                elif strategy not in ("RSI", "Mean reversion") and regime == (
                    "bear" if d > 0 else "bull"
                ):
                    reason = "countertrend"
                elif strategy == "ORB" and (
                    b.rvol < 1
                    or d * (b.c - (hi if d > 0 else lo)) < 0.1 * b.atr
                    or d * (b.c - b.o) <= 0
                ):
                    reason = "weak breakout"
                elif b.rvol < 0.4:
                    reason = "thin bar"
                market_move = m if math.isfinite(m) else 0
                x = {k: float(getattr(b, k)) for k in FEATURES if hasattr(b, k)}
                x.update(
                    relative=b.trend - market_move,
                    direction=d,
                    news=sentiment,
                    market=market_move,
                )
                yield dict(
                    time=t + STEP,
                    symbol=sym,
                    strategy=strategy,
                    side=d,
                    regime=regime,
                    price=b.c,
                    risk=max(0.02, round(b.atr * 1.5, 2)),
                    reason=reason,
                    score=round(
                        min(5, b.rvol) + d * 100 * x["relative"] + 0.1 * d * sentiment,
                        4,
                    ),
                    x=x,
                )


def option(spot, strike, years, vol, side):
    """Synthetic European call (+1) or put (-1), zero interest and dividends."""
    if years <= 0:
        return max(0, side * (spot - strike))
    if min(spot, strike, vol) <= 0 or side not in (-1, 1):
        raise ValueError("invalid contract")
    z = vol * math.sqrt(years)
    d = math.log(spot / strike) / z + z / 2
    normal = lambda a: (1 + math.erf(a / math.sqrt(2))) / 2
    return side * (spot * normal(side * d) - strike * normal(side * (d - z)))
