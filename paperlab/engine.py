"""Chronological local execution. This module has no network or broker access."""

import json
import math
import os
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from signals import FEATURES, STEP, candidates, features, hours, option

ROOT = Path(__file__).resolve().parents[1]
HOME = Path(os.environ.get("PAPERLAB_HOME", ROOT / "trader" / "lab"))


@dataclass(frozen=True)
class Limits:
    capital: float = 100000
    trade: float = 50
    daily: float = 250
    entries: int = 10
    concurrent: int = 5
    fraction: float = 0.2
    bps: float = 2
    reward: float = 2

    def __post_init__(self):
        if not (
            0 < self.trade <= self.daily <= self.capital
            and 0 < self.fraction <= 1
            and 0 <= self.bps <= 100
            and self.reward >= 1
            and self.entries >= 1
            and self.concurrent >= 1
        ):
            raise ValueError("invalid limits")


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY,book TEXT,symbol TEXT,strategy TEXT,regime TEXT,side INT,opened TEXT,entry REAL,qty INT,stop REAL,target REAL,mark REAL,closed TEXT,exit REAL,reason TEXT,pnl REAL,option_pnl REAL,UNIQUE(book,symbol,opened));
    CREATE TABLE IF NOT EXISTS decisions(book TEXT,time TEXT,symbol TEXT,strategy TEXT,side INT,regime TEXT,score REAL,price REAL,risk REAL,prob REAL,review REAL,forecast REAL,reason TEXT,x TEXT,PRIMARY KEY(book,time,symbol,strategy));
    CREATE TABLE IF NOT EXISTS checkpoints(book TEXT PRIMARY KEY,stamp TEXT,limits TEXT);
    CREATE TABLE IF NOT EXISTS events(time TEXT,kind TEXT,message TEXT);
    CREATE TABLE IF NOT EXISTS submissions(id TEXT PRIMARY KEY,status TEXT);
    """)
    return db


def rows(db, sql, *args):
    return [dict(x) for x in db.execute(sql, args)]


def walk_forward(db, book, day):
    # Label target-before-stop by session end, using strictly earlier closed positions.
    data = rows(
        db,
        """SELECT d.x,t.reason,t.exit,t.entry FROM trades t JOIN decisions d ON
      t.book=d.book AND t.symbol=d.symbol AND t.opened=d.time AND t.strategy=d.strategy
      WHERE t.book=? AND t.closed<? ORDER BY t.closed DESC LIMIT 3000""",
        book,
        day,
    )
    y = [int(t["reason"] == "target") for t in data]
    if min(y.count(1), y.count(0)) < 12 or len(y) < 60:
        return None
    from lightgbm import LGBMClassifier, LGBMRegressor
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    from xgboost import XGBClassifier

    X = pd.DataFrame([json.loads(t["x"]) for t in data])[FEATURES]
    opts = dict(
        n_estimators=32, max_depth=3, learning_rate=0.07, n_jobs=1, random_state=19
    )
    a = LGBMClassifier(**opts, verbosity=-1, num_leaves=7, min_child_samples=8).fit(
        X, y
    )
    price_model = LGBMRegressor(
        **opts, verbosity=-1, num_leaves=7, min_child_samples=8
    ).fit(X, [t["exit"] / t["entry"] - 1 for t in data])
    b = XGBClassifier(**opts, tree_method="hist").fit(X, y)
    r = make_pipeline(StandardScaler(), LogisticRegression(C=0.25)).fit(X, y)

    def predict(items):
        z = pd.DataFrame([s["x"] for s in items])[FEATURES]
        return zip(
            (a.predict_proba(z)[:, 1] + b.predict_proba(z)[:, 1]) / 2,
            r.predict_proba(z)[:, 1],
            price_model.predict(z),
        )

    return predict


def exit_price(pos, b, flat):
    d = pos["side"]
    if b.l <= pos["stop"] if d == 1 else b.h >= pos["stop"]:
        return (min if d == 1 else max)(pos["stop"], b.o), "stop"
    if b.h >= pos["target"] if d == 1 else b.l <= pos["target"]:
        return pos["target"], "target"
    if flat:
        return b.c, "time"
    return None, None


def size(s, active, profit, n, equity, cfg):
    if profit <= -cfg.daily:
        return 0, "daily stop"
    if n >= cfg.entries:
        return 0, "trade cap"
    if len(active) >= cfg.concurrent:
        return 0, "position cap"
    if s["symbol"] in active:
        return 0, "already held"
    exposure = sum(v["entry"] * v["qty"] for v in active.values())
    reserve = sum(
        (abs(v["entry"] - v["stop"]) + v["stop"] * cfg.bps / 10000) * v["qty"]
        for v in active.values()
    )
    distance = s["risk"]
    price = s["price"]
    cap = min(equity - exposure, cfg.fraction * equity)
    risk = min(cfg.trade, cfg.daily + min(profit, 0) - reserve)
    if price - distance * (cfg.reward if s["side"] == -1 else 1) <= 0:
        return 0, "invalid bracket"
    qty = math.floor(
        min(cap / price, risk / (distance + (price + distance) * cfg.bps / 10000))
    )
    return (qty, "accepted") if qty > 0 else (0, "risk or cash")


def option_result(p, price, stamp):
    # One contract shadow benchmark only. Assumes 30 days to expiry and fixed 30% IV.
    strike = round(p["entry"])
    years = 30 / 365
    dt = (stamp - pd.Timestamp(p["opened"])).total_seconds() / 31536000
    return round(
        100
        * (
            option(price, strike, years - dt, 0.30, p["side"])
            - option(p["entry"], strike, years, 0.30, p["side"])
        )
        - 2,
        2,
    )


def run(
    db,
    frames,
    book="adaptive",
    cfg=Limits(),
    news=None,
    benchmark=None,
    only=None,
    start=None,
    gate=False,
    halt=None,
):
    series = {k: features(v) for k, v in frames.items()}
    market = (
        (series[benchmark].trend.to_dict() if benchmark in series else {})
        if benchmark
        else pd.concat([v.trend for v in series.values()], axis=1)
        .median(axis=1)
        .to_dict()
    )
    bytime = defaultdict(list)
    grid = defaultdict(dict)
    for sym, f in series.items():
        if sym == benchmark:
            continue
        if start:
            # Warm indicators on prior sessions but trade only the current day.
            f = f[f.index.date == pd.Timestamp(start).date()]
        for b in f.itertuples():
            t = b.Index
            window = hours(str(t.date()))
            if (
                window
                and window[0] <= t < window[1]
                and (t - window[0]) % STEP == pd.Timedelta(0)
            ):
                grid[t + STEP][sym] = b
        for s in candidates(sym, f, market, (news or {}).get(sym, [])):
            if (not start or s["time"].isoformat() >= start) and (
                not only or only == s["strategy"]
            ):
                bytime[s["time"]].append(s)
    db.execute("BEGIN IMMEDIATE")
    try:
        saved = db.execute("SELECT * FROM checkpoints WHERE book=?", (book,)).fetchone()
        signature = json.dumps([vars(cfg), benchmark, only, gate], sort_keys=True)
        if gate and not rows(
            db, "SELECT book FROM checkpoints WHERE book=?", book + "-shadow"
        ):
            raise ValueError("run shadow portfolio first")
        if saved and saved["limits"] != signature:
            raise ValueError("choose a new book for different settings")
        last = saved["stamp"] if saved else ""
        active = {
            p["symbol"]: p
            for p in rows(
                db, "SELECT * FROM trades WHERE book=? AND closed IS NULL", book
            )
        }
        equity = (
            cfg.capital
            + db.execute(
                "SELECT coalesce(sum(pnl),0) FROM trades WHERE book=?", (book,)
            ).fetchone()[0]
        )
        day = None
        for stamp, bars in sorted(grid.items()):
            ts = stamp.isoformat()
            if ts <= last or (
                start
                and ts < start
                and (not active or not last or not last.startswith(ts[:10]))
            ):
                continue
            if day != ts[:10]:
                day = ts[:10]
                n, profit = db.execute(
                    "SELECT count(*),coalesce(sum(pnl),0) FROM trades WHERE book=? AND substr(opened,1,10)=?",
                    (book, day),
                ).fetchone()
                model = walk_forward(db, book + "-shadow" if gate else book, day)
                if model:
                    today = [
                        s
                        for slot in pd.date_range(
                            hours(day)[0], hours(day)[1], freq="5min"
                        )
                        for s in bytime.get(slot, [])
                    ]
                    if today:
                        for s, (prob, review, change) in zip(today, model(today)):
                            s.update(
                                forecast=round(float(s["price"] * (1 + change)), 4),
                                prob=round(float(prob), 5),
                                review=round(float(review), 5),
                            )
            flat = stamp >= hours(day)[1] - STEP
            stopped = bool(halt and Path(halt).exists() and (not start or ts >= start))
            for sym, p in list(active.items()):
                if sym not in bars:
                    continue
                b = bars[sym]
                price, reason = exit_price(p, b, flat)
                if p["opened"][:10] != day:
                    price, reason = b.o, "missing close"
                elif stopped and price is None:
                    price, reason = b.c, "emergency"
                if price is None:
                    p["mark"] = b.c
                    db.execute("UPDATE trades SET mark=? WHERE id=?", (b.c, p["id"]))
                    continue
                fill = round(price * (1 - p["side"] * cfg.bps / 10000), 4)
                pnl = round((fill - p["entry"]) * p["side"] * p["qty"], 2)
                db.execute(
                    "UPDATE trades SET closed=?,exit=?,reason=?,pnl=?,option_pnl=?,mark=? WHERE id=?",
                    (
                        ts,
                        fill,
                        reason,
                        pnl,
                        option_result(p, fill, stamp),
                        fill,
                        p["id"],
                    ),
                )
                profit += pnl
                equity += pnl
                del active[sym]
            items = bytime[stamp] if not start or ts >= start else []
            floating = sum(
                (p["mark"] - p["entry"]) * p["qty"] * p["side"] for p in active.values()
            )
            stopped = stopped or profit + floating <= -cfg.daily
            if stopped:
                db.execute("INSERT INTO events VALUES(?,?,?)", (ts, book, "halt"))
            lock = (
                stopped
                or db.execute(
                    "SELECT 1 FROM events WHERE kind=? AND time LIKE ? AND message='halt'",
                    (book, day + "%"),
                ).fetchone()
            )
            for s in sorted(
                items, key=lambda a: (-a["score"], a["symbol"], a["strategy"])
            ):
                d = s["side"]
                entry = round(s["price"] * (1 + d * cfg.bps / 10000), 4)
                reject = s["reason"]
                if halt and pd.Timestamp.now(tz=stamp.tz) - stamp >= STEP:
                    reject = "expired signal"
                elif lock or (halt and Path(halt).exists()):
                    reject = "halt"
                elif any(k not in bars for k in active):
                    reject = "missing mark"
                elif (
                    gate
                    and not reject
                    and (s.get("prob", 0) < 0.4 or s.get("review", 0) < 0.35)
                ):
                    reject = "review veto or cold start"
                qty, why = (
                    size(dict(s, price=entry), active, profit, n, equity, cfg)
                    if not reject
                    else (0, reject)
                )
                db.execute(
                    "INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        book,
                        ts,
                        s["symbol"],
                        s["strategy"],
                        d,
                        s["regime"],
                        s["score"],
                        s["price"],
                        s["risk"],
                        s.get("prob"),
                        s.get("review"),
                        s.get("forecast"),
                        why,
                        json.dumps(s["x"]),
                    ),
                )
                if qty:
                    stop = round(entry - d * s["risk"], 4)
                    target = round(entry + d * cfg.reward * s["risk"], 4)
                    cur = db.execute(
                        "INSERT INTO trades(book,symbol,strategy,regime,side,opened,entry,qty,stop,target,mark) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            book,
                            s["symbol"],
                            s["strategy"],
                            s["regime"],
                            d,
                            ts,
                            entry,
                            qty,
                            stop,
                            target,
                            s["price"],
                        ),
                    )
                    active[s["symbol"]] = dict(
                        db.execute(
                            "SELECT * FROM trades WHERE id=?", (cur.lastrowid,)
                        ).fetchone()
                    )
                    n += 1
            last = ts
        if last:
            db.execute(
                "INSERT OR REPLACE INTO checkpoints VALUES(?,?,?)",
                (book, last, signature),
            )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return summary(db, book)


def summary(db, book):
    t = rows(db, "SELECT * FROM trades WHERE book=? ORDER BY closed,id", book)
    p = [v["pnl"] for v in t if v["closed"]]
    curve = np.cumsum([0] + p)
    losses = -sum(x for x in p if x < 0)
    return dict(
        book=book,
        closed=len(p),
        open=len(t) - len(p),
        net=round(sum(p), 2),
        unrealized=round(
            sum(
                (v["mark"] - v["entry"]) * v["side"] * v["qty"]
                for v in t
                if not v["closed"]
            ),
            2,
        ),
        win_pct=round(100 * sum(v > 0 for v in p) / len(p), 2) if p else None,
        drawdown=round(float(max(np.maximum.accumulate(curve) - curve)), 2),
        profit_factor=round(sum(v for v in p if v > 0) / losses, 3) if losses else None,
        expectancy=round(sum(p) / len(p), 2) if p else None,
    )
