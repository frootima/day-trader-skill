"""Manual and opt-in scheduled brackets for Alpaca paper accounts only."""

import os
import hashlib
import json

import httpx
import pandas as pd

from engine import HOME, rows
from feeds import credentials, symbol
from signals import NY, hours

BASE = "https://paper-api.alpaca.markets/v2/"


def request(path, payload=None):
    if path not in (
        "account",
        "positions",
        "clock",
        "orders",
        "orders?status=open",
    ) or (payload is not None and path != "orders"):
        raise ValueError("unsupported operation")
    key, secret = credentials()
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    r = httpx.request(
        "POST" if payload else "GET",
        BASE + path,
        json=payload,
        headers=headers,
        timeout=12,
        follow_redirects=False,
    )
    if r.status_code // 100 != 2:
        raise RuntimeError("paper API HTTP " + str(r.status_code))
    return r.json()


def account():
    a = request("account")
    return dict(
        status=a["status"],
        blocked=a["trading_blocked"],
        positions=len(request("positions")),
        market_open=request("clock")["is_open"],
    )


def ticket(db, tid, now):
    if (HOME / "STOP").exists():
        raise ValueError("halted")
    found = rows(
        db,
        "SELECT * FROM trades WHERE book='forward' AND id=? AND closed IS NULL AND side=1",
        tid,
    )
    if not found:
        raise ValueError("requires an open reviewed forward long")
    t = found[0]
    when = pd.Timestamp(t["opened"])
    if not pd.Timedelta(0) <= now - when < pd.Timedelta(minutes=5) or now >= hours(
        str(now.date())
    )[1] - pd.Timedelta(minutes=30):
        raise ValueError("expired")
    qty = t["qty"]
    limit = round(t["entry"], 2)
    stop = round(t["stop"], 2)
    target = round(t["target"], 2)
    if not (
        0 < stop < limit < target
        and qty > 0
        and (limit - stop) * qty <= 50
        and limit * qty <= 20000
    ):
        raise ValueError("unsafe order")
    order = dict(
        symbol=symbol(t["symbol"]),
        qty=str(qty),
        side="buy",
        type="limit",
        limit_price=str(limit),
        time_in_force="day",
        order_class="bracket",
        take_profit={"limit_price": str(target)},
        stop_loss={"stop_price": str(stop)},
    )
    token = hashlib.sha256(
        (t["opened"] + json.dumps(order, sort_keys=True)).encode()
    ).hexdigest()[:24]
    order["client_order_id"] = "lab-" + token
    return order


def approve(db, tid, confirm=input):
    now = lambda: pd.Timestamp.now(tz=NY)
    order = ticket(db, tid, now())
    ident = order["client_order_id"]
    print(json.dumps(order, indent=2))
    if (
        confirm("Type PAPER " + ident + " to send this one simulated order: ")
        != "PAPER " + ident
    ):
        raise ValueError("cancelled")
    return _submit(db, tid, order)


def automatic():
    return os.getenv("PAPERLAB_AUTO") == "alpaca-paper"


def scheduled(db, after_id):
    """Select only a reviewed long opened by this cycle, never a backlog."""
    if not automatic():
        return "disabled"
    credentials()
    now = pd.Timestamp.now(tz=NY)
    day = str(now.date())
    if (HOME / "STOP").exists() or rows(
        db, "SELECT 1 FROM events WHERE kind='forward' AND message='halt' AND time LIKE ?",
        day + "%"
    ):
        return "halted"
    if rows(db, "SELECT 1 FROM submissions WHERE status='pending reconciliation'"):
        return "reconciliation required"
    eligible = rows(db, """
        SELECT t.id FROM trades t JOIN decisions d
        ON d.book=t.book AND d.time=t.opened AND d.symbol=t.symbol
        AND d.strategy=t.strategy AND d.side=t.side
        WHERE t.id>? AND t.book='forward' AND t.side=1 AND t.closed IS NULL
        AND d.reason='accepted' AND d.prob BETWEEN 0.4 AND 1
        AND d.review BETWEEN 0.35 AND 1 AND t.opened=?
        ORDER BY d.score DESC,t.id LIMIT 1
    """, after_id, now.floor("5min").isoformat())
    if not eligible:
        return "no fresh reviewed long"
    tid = eligible[0]["id"]
    return _submit(db, tid, ticket(db, tid, now), day)


def _submit(db, tid, order, auto_day=None):
    ident = order["client_order_id"]
    a = request("account")
    cost = float(order["limit_price"]) * int(order["qty"])
    if (
        a["status"] != "ACTIVE"
        or a["trading_blocked"]
        or a.get("account_blocked")
        or not float(a["cash"]) >= cost
    ):
        raise ValueError("account check")
    if not float(a["equity"]) - float(a["last_equity"]) > -200:
        raise ValueError("daily loss guard")
    if (
        not request("clock")["is_open"]
        or request("positions")
        or request("orders?status=open")
    ):
        raise ValueError("requires open market and flat paper account")
    if ticket(db, tid, pd.Timestamp.now(tz=NY)) != order:
        raise ValueError("ticket changed")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if rows(db, "SELECT 1 FROM submissions WHERE status='pending reconciliation'"):
            raise ValueError("reconciliation required")
        if auto_day:
            db.execute("CREATE TABLE IF NOT EXISTS auto_days(day TEXT PRIMARY KEY, ticket TEXT)")
            if rows(db, "SELECT 1 FROM auto_days WHERE day=?", auto_day):
                return "daily automatic limit"
            db.execute("INSERT INTO auto_days VALUES(?,?)", (auto_day, ident))
        db.execute(
            "INSERT INTO submissions VALUES(?,'pending reconciliation')", (ident,)
        )
    if (HOME / "STOP").exists():
        raise ValueError("halted")
    if ticket(db, tid, pd.Timestamp.now(tz=NY)) != order:
        raise ValueError("expired during reservation")
    result = request("orders", order)
    with db:
        db.execute(
            "UPDATE submissions SET status=? WHERE id=?", (result["status"], ident)
        )
    return {"status": result["status"], "ticket": ident}
