import argparse
import json
from pathlib import Path

import pandas as pd

import broker
from engine import HOME, connect, rows, run, summary
from feeds import fixture, stream, symbol
from pipeline import event, headlines, smoke, tick, universe, watch
from signals import NY, STRATEGIES, hours


def report(db, book, days=1, asof=None):
    asof = asof or pd.Timestamp.now(tz=NY).date()
    start = str(asof - pd.Timedelta(days=days - 1))
    data = rows(
        db,
        """SELECT strategy,regime,side,count(*) trades,round(sum(pnl),2) net,
        round(avg(pnl),2) expectancy,round(avg(pnl>0)*100,1) win_pct FROM trades
        WHERE book=? AND substr(closed,1,10) BETWEEN ? AND ? GROUP BY strategy,regime,side ORDER BY net DESC""",
        book,
        start,
        str(asof),
    )
    quality = rows(
        db,
        """SELECT count(*) scored,round(avg((d.prob-(t.reason='target'))*(d.prob-(t.reason='target'))),5) brier,
    round(avg(abs(d.forecast-t.exit)),4) price_mae,round(avg(abs(d.price-t.exit)),4) unchanged_price_mae
    FROM decisions d JOIN trades t ON t.book=d.book AND t.symbol=d.symbol AND t.opened=d.time AND t.strategy=d.strategy
    WHERE t.book=? AND d.prob IS NOT NULL AND substr(t.closed,1,10) BETWEEN ? AND ?""",
        book,
        start,
        str(asof),
    )[0]
    return dict(
        start=start,
        end=str(asof),
        period=data,
        model=quality,
        lifetime=summary(db, book),
    )


def demo(db):
    f = fixture()
    # Only complete sessions. Single ticker trend is a proxy in offline mode.
    f = f[f.index.date < f.index[-1].date()]
    result = []
    for strategy in STRATEGIES:
        result.append(run(db, {"TSLA": f}, strategy, only=strategy))
    for name in ["adaptive-shadow", "adaptive"]:
        result.append(run(db, {"TSLA": f}, name, gate=name == "adaptive"))
    return result


def schedule():
    from apscheduler.schedulers.blocking import BlockingScheduler

    if broker.automatic():
        broker.credentials()
        print("Alpaca paper auto mode enabled, max one attempt per session", flush=True)
    s = BlockingScheduler(
        timezone=NY,
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 45},
    )

    def job(name):
        db = connect(HOME / "paper.db")
        try:
            now = pd.Timestamp.now(tz=NY)
            if not hours(str(now.date())) and name != "weekly":
                return
            if name == "universe":
                data = universe(db)
            elif name == "news":
                data = headlines(db, watch(now))
            elif name == "tick":
                before = db.execute("SELECT coalesce(max(id),0) FROM trades").fetchone()[0]
                data = tick(db)
                if broker.automatic() and isinstance(data, list):
                    result = broker.scheduled(db, before)
                    event(db, "paper submission", json.dumps(result))
                    data = {"simulation": data, "paper": result}
            else:
                data = [
                    report(db, b, 7 if name == "weekly" else 1)
                    for b in ["forward", "forward-shadow"]
                    + ["forward-" + name for name in STRATEGIES]
                ]
                (HOME / (name + "-" + str(now.date()) + ".json")).write_text(
                    json.dumps(data, indent=2)
                )
            event(db, name, "ok")
            print(name, json.dumps(data), flush=True)
        except Exception as e:
            event(db, name, "failed " + type(e).__name__)
            print(name, "failed", type(e).__name__, flush=True)
        finally:
            db.close()

    for name, h, m in [
        ("universe", 7, 0),
        ("news", "9-15", "*/15"),
        ("tick", "9-16", "*/5"),
        ("daily", 16, 15),
        ("weekly", 16, 20),
    ]:
        s.add_job(
            job,
            "cron",
            args=[name],
            id=name,
            day_of_week="fri" if name == "weekly" else "mon-fri",
            hour=h,
            minute=m,
            second=40 if name == "tick" else 0,
        )
    s.start()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=[
            "smoke",
            "demo",
            "universe",
            "tick",
            "news",
            "stream",
            "account",
            "approve",
            "report",
            "stop",
            "resume",
            "schedule",
            "csv",
            "options",
        ],
    )
    parser.add_argument("--symbols", nargs="+", type=symbol)
    parser.add_argument("--id", type=int)
    parser.add_argument("--file", type=Path)
    parser.add_argument("--book", default="forward-shadow")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--demo", action="store_true")
    a = parser.parse_args()
    if a.command == "schedule":
        return schedule()
    if a.command == "smoke":
        return smoke()
    if a.command == "account":
        return broker.account()
    if a.demo and a.command not in ("report", "options"):
        parser.error("--demo applies to report and options")
    target = (
        "demo.db"
        if a.command == "demo" or a.demo
        else "custom.db"
        if a.command in ("csv", "options")
        else "paper.db"
    )
    db = connect(HOME / target)
    if a.command == "demo":
        return demo(db)
    if a.command == "report":
        return report(
            db, a.book, a.days, pd.Timestamp("2026-10-16").date() if a.demo else None
        )
    if a.command == "universe":
        return universe(db)
    if a.command == "tick":
        return tick(db, a.symbols)
    if a.command == "news":
        return headlines(db, a.symbols or watch(pd.Timestamp.now(tz=NY)))
    if a.command == "stream":
        return stream(db, a.symbols or watch(pd.Timestamp.now(tz=NY))[:29] + ["SPY"])
    if a.command == "approve":
        return broker.approve(db, a.id)
    if a.command == "options":
        from contracts import simulate

        return simulate(db, a.book, pd.read_csv(a.file))
    if a.command == "csv":
        data = pd.read_csv(a.file)
        data.index = pd.to_datetime(data.time, utc=True)
        frames = {symbol(k): v for k, v in data.groupby("symbol")}
        if "SPY" not in frames or len(frames) < 2:
            raise ValueError("include SPY and at least one equity")
        return run(db, frames, a.book, benchmark="SPY")
    if a.command == "stop":
        (HOME / "STOP").touch()
    if a.command == "resume":
        (HOME / "STOP").unlink(missing_ok=True)
    return {"halted": (HOME / "STOP").exists()}


if __name__ == "__main__":
    print(json.dumps(main(), indent=2))
