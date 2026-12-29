"""Read-only upstream CLI integration, including a deterministic 11-skill smoke test."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from engine import HOME, ROOT, connect, rows, run
from feeds import DEMO, FIX, latest, symbol
from signals import NY, STEP, STRATEGIES, hours

TOOLS = dict(
    scanner="scan",
    news="news",
    entry="entry",
    exit="exit",
    timemachine="timemachine",
    budget="size",
    risk="check",
    broker="ticket",
    alerts="alerts",
    analyst="facts",
    pelosi="ptr",
)


def cli(folder, name, *args, timeout=120, empty_ok=False):
    command = [
        sys.executable,
        str(ROOT / f"trader-{name}" / (TOOLS[name] + ".py")),
        *map(str, args),
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        in (
            "PATH",
            "HOME",
            "SSL_CERT_FILE",
            "LANG",
            "TZ",
            "https_proxy",
            "http_proxy",
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "NO_PROXY",
            "no_proxy",
            "ALL_PROXY",
        )
    }
    p = subprocess.run(
        command, cwd=folder, env=env, text=True, capture_output=True, timeout=timeout
    )
    if p.returncode and not (empty_ok and p.returncode == 1 and '"hits"' in p.stdout):
        raise RuntimeError(name + ": " + (p.stderr or p.stdout)[:200])
    return p.stdout


def smoke():
    with tempfile.TemporaryDirectory() as folder:
        result = {}

        def call(name, *args):
            out = cli(folder, name, *args)
            result[name] = out.splitlines()[0][:110]
            return out

        state = Path(folder) / "trader"
        state.mkdir()
        shutil.copy(ROOT / "trader-budget/config.example.json", state / "config.json")
        t = ["--now", "2026-10-19 10:15"]
        call(
            "scanner",
            "orb",
            "--offline",
            FIX / "trader-scanner/wall5m-2026-10-19.json.gz",
            "--min-price",
            "0",
            *t,
        )
        call(
            "news",
            "--tickers",
            "TSLA",
            "--offline",
            FIX / "trader-news",
            "--now",
            "2026-10-19T14:15:00Z",
            "--no-moves",
            "--dry-run",
        )
        call(
            "entry",
            "check",
            "TSLA",
            "--offline",
            FIX / "trader-entry/TSLA-2026-10-19-5m.json",
            *t,
            "--write",
        )
        call("exit", "plan", "--stop", "or-mid", "--target", "1R", "--write")
        call("timemachine", "run", "--offline", DEMO, *t, "--until", "15:55", "--write")
        call("budget", "--write", *t)
        call("risk", *t)
        ticket = call("broker", "show", *t)
        if "READY" not in ticket:
            raise RuntimeError("no ready ticket")
        call("alerts", "add", "--from-plan")
        call(
            "alerts",
            "check",
            "--now",
            "2026-10-19 15:55",
            "--offline",
            FIX / "trader-alerts",
        )
        call("analyst", "AAPL", "--offline", FIX / "trader-analyst")
        call(
            "pelosi",
            "index",
            "--offline",
            FIX / "trader-pelosi/2026FD.zip",
            "--year",
            "2026",
            "--limit",
            "2",
        )
        return result


def news_items(items, seen=None):
    signals = {}
    for r in items:
        words = set(re.findall("[a-z]+", r["title"].lower()))
        pos = len(
            words
            & {
                "beats",
                "raises",
                "upgrade",
                "surges",
                "record",
                "wins",
                "approves",
                "upgrades",
            }
        )
        neg = len(
            words
            & {
                "misses",
                "cuts",
                "downgrade",
                "falls",
                "probe",
                "recall",
                "plunges",
                "downgrades",
            }
        )
        if pos != neg and r.get("time"):
            ts = pd.Timestamp(r["time"]).tz_convert(NY)
            if seen is not None:
                ts = max(ts, seen)
            signals.setdefault(r["ticker"], []).append((ts, 1 if pos > neg else -1))
    return signals


def event(db, kind, msg):
    with db:
        db.execute(
            "INSERT INTO events VALUES(?,?,?)",
            (pd.Timestamp.now(tz=NY).isoformat(), kind, msg),
        )


def universe(db):
    now = pd.Timestamp.now(tz=NY)
    if not hours(str(now.date())):
        return "exchange closed"
    with tempfile.TemporaryDirectory() as wd:
        cli(wd, "scanner", "universe", timeout=240)
        report = json.loads(
            cli(
                wd,
                "scanner",
                "daily",
                "--json",
                "--min-price",
                "5",
                "--min-volume",
                "1000000",
                timeout=5400,
                empty_ok=True,
            )
        )
        hits = sorted(
            report["hits"], key=lambda x: x["volume"] * x["price"], reverse=True
        )
        syms = [symbol(x["symbol"]) for x in hits[:50]]
        if report["failed"] or report["scanned"] == 0:
            event(db, "coverage warning", str(report["failed"]) + " failed")
        if not syms:
            raise ValueError("empty universe shortlist")
        doc = {k: report[k] for k in ["as_of", "universe", "failed", "scanned"]}
        doc.update(day=str(now.date()), symbols=syms)
        if not str(doc["as_of"]).startswith(str(previous_day(now))):
            raise ValueError("stale daily data")
        HOME.mkdir(exist_ok=True, parents=True)
        temp = HOME / "watch.tmp"
        temp.write_text(json.dumps(doc))
        temp.replace(HOME / "watch.json")
        event(db, "watchlist", json.dumps(doc))
        return doc


def previous_day(now):
    day = (
        now.date()
        if now >= hours(str(now.date()))[1]
        else now.date() - pd.Timedelta(days=1)
    )
    while not hours(str(day)):
        day -= pd.Timedelta(days=1)
    return day


def watch(now):
    doc = json.loads((HOME / "watch.json").read_text())
    if doc["day"] != str(now.date()):
        raise ValueError("watchlist expired")
    return [symbol(x) for x in doc["symbols"]]


def headlines(db, syms):
    if not syms:
        return
    with tempfile.TemporaryDirectory() as wd:
        doc = json.loads(
            cli(
                wd,
                "news",
                "--tickers",
                *syms[:10],
                "--no-sec",
                "--no-moves",
                "--json",
                "--dry-run",
                "--hours",
                "1",
            )
        )
        seen = pd.Timestamp.now(tz=NY)
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS headlines(id TEXT,symbol TEXT,seen TEXT,value INT,PRIMARY KEY(id,symbol))"
            )
            for r in doc["items"]:
                for sym, values in news_items([r], seen).items():
                    db.execute(
                        "INSERT OR IGNORE INTO headlines VALUES(?,?,?,?)",
                        (r["id"], sym, values[0][0].isoformat(), values[0][1]),
                    )


def tick(db, syms=None):
    now = pd.Timestamp.now(tz=NY)
    w = hours(str(now.date()))
    if not w or not w[0] + STEP <= now < w[1] + STEP:
        return "exchange closed"
    held = [
        x["symbol"]
        for x in rows(
            db,
            "SELECT DISTINCT symbol FROM trades WHERE closed IS NULL AND book LIKE 'forward%'",
        )
    ]
    if not syms:
        try:
            syms = watch(now)
        except (FileNotFoundError, ValueError):
            if not held:
                raise
            syms = []
    syms = list(dict.fromkeys(["SPY", *held, *syms]))

    def get(sym):
        with connect(HOME / "paper.db") as d:
            try:
                return latest(d, sym, min(now, w[1]))
            except ValueError:
                return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(zip(syms, pool.map(get, syms)))
    missing = [s for s in syms if results[s] is None]
    if missing:
        event(db, "missing", ",".join(missing))
    if not any(v for k, v in results.items() if k != "SPY"):
        raise ValueError("universe unavailable")
    if pd.Timestamp.now(tz=NY) - now.floor("5min") >= STEP:
        raise ValueError("scan expired")
    frames = {s: v[1] for s, v in results.items() if v}
    event(db, "feed", json.dumps({s: v[0] for s, v in results.items() if v}))
    news = {}
    if rows(db, "SELECT name FROM sqlite_master WHERE name='headlines'"):
        for r in rows(db, "SELECT * FROM headlines WHERE seen>=?", str(now.date())):
            news.setdefault(r["symbol"], []).append(
                (pd.Timestamp(r["seen"]), r["value"])
            )
    out = []
    for book in ["forward-shadow", "forward"] + [
        "forward-" + name for name in STRATEGIES
    ]:
        out.append(
            run(
                db,
                frames,
                book,
                benchmark="SPY",
                news=news,
                start=now.floor("5min").isoformat(),
                gate=book == "forward",
                only=book[8:] if book[8:] in STRATEGIES else None,
                halt=HOME / "STOP",
            )
        )
    return out
