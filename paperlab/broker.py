"""Explicit per-ticket approval. No scheduled submission, live URL or live-key mode."""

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
    if ticket(db, tid, now()) != order:
        raise ValueError("ticket changed")
    with db:
        db.execute(
            "INSERT INTO submissions VALUES(?,'pending reconciliation')", (ident,)
        )
    if (HOME / "STOP").exists():
        raise ValueError("halted")
    result = request("orders", order)
    with db:
        db.execute(
            "UPDATE submissions SET status=? WHERE id=?", (result["status"], ident)
        )
    return {"status": result["status"], "ticket": ident}
