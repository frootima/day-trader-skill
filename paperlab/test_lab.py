import os
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest

os.environ.setdefault("OMP_NUM_THREADS", "1")
from fastapi.testclient import TestClient

import api
import broker
import engine
import feeds
import pipeline
from engine import Limits, connect, exit_price, rows, run, size
from signals import NY, STRATEGIES, classify, features, hours, option, triggers


@pytest.fixture
def db(tmp_path, monkeypatch):
    for module in (broker, pipeline, api):
        monkeypatch.setattr(module, "HOME", tmp_path)
    with connect(tmp_path / "paper.db") as d:
        yield d
    d.close()


@pytest.fixture(scope="module")
def bars():
    return feeds.fixture().iloc[:390]


def test_all_skills():
    assert len(pipeline.smoke()) == 11


def test_no_future_features(bars):
    pd.testing.assert_frame_equal(features(bars)[:100], features(bars[:100]))
    assert features(bars).iloc[78].vwap == pytest.approx(
        bars.iloc[78][["h", "l", "c"]].mean()
    )


def test_bad_data(bars):
    with pytest.raises(ValueError):
        features(pd.concat([bars, bars]))
    with pytest.raises(ValueError):
        features(bars.assign(v=-1))
    with pytest.raises(ValueError):
        features(bars.assign(c=0))


@pytest.mark.parametrize(
    "move,label",
    [(0, "range"), (0.004, "bull"), (-0.007, "bear"), (float("nan"), "unknown")],
)
def test_regime(move, label):
    assert classify(move) == label


def test_signal_rules():
    p = SimpleNamespace(c=100, distance=-2.1, hist=-0.01, rsi=29)
    b = SimpleNamespace(c=102, distance=0.2, hist=0.01, rsi=32, momentum=0.02, rvol=2)
    assert triggers(p, b, 101, 98, 1) == dict.fromkeys(STRATEGIES, 1)
    p.distance, p.hist, p.rsi = 2.2, 0.1, 73
    b.c, b.distance, b.hist, b.rsi, b.momentum = 96, -0.4, -0.1, 68, -0.03
    assert triggers(p, b, 101, 98, -1) == dict.fromkeys(STRATEGIES, -1)
    assert triggers(p, b, 101, 98, 0)["News"] == 0


def test_time_and_data():
    assert not hours("2026-12-25")
    assert hours("2026-11-27")[1].hour == 13
    assert feeds.fixture().index[-1].strftime("%H:%M") == "10:40"


@pytest.mark.parametrize("side", [1, -1])
def test_gap_and_same_bar(side):
    p = {"stop": 100 - side, "target": 100 + 2 * side, "side": side}
    b = SimpleNamespace(l=94, h=106, o=100, c=101)
    assert exit_price(p, b, False) == (100 - side, "stop")
    b.o = 100 - side * 3
    assert exit_price(p, b, False) == (b.o, "stop")


def test_limit():
    s = dict(price=100, side=1, risk=1, symbol="ABC")
    assert size(s, {}, 0, 0, 100000, Limits())[0] == 49
    assert size(s, {}, -250, 0, 100000, Limits())[0] == 0
    assert size(s, {}, 0, 10, 100000, Limits())[0] == 0
    assert size(s, {}, 0, 0, 90, Limits())[0] == 0
    assert size(s, dict.fromkeys("ABCDE"), 0, 0, 100000, Limits())[0] == 0
    with pytest.raises(ValueError):
        Limits(trade=300)


def test_replay_and_restart(db, bars):
    a = run(db, {"TSLA": bars})
    assert a["closed"] and not a["open"]
    assert run(db, {"TSLA": bars}) == a
    assert {x["side"] for x in rows(db, "SELECT side FROM trades")} == {1, -1}
    run(db, {"TSLA": bars[:156]}, "split")
    assert run(db, {"TSLA": bars}, "split") == dict(a, book="split")
    with pytest.raises(ValueError):
        run(db, {"TSLA": bars}, cfg=Limits(entries=3))
    assert (
        max(
            x["n"]
            for x in rows(
                db, "SELECT count(*) n FROM trades GROUP BY book,substr(opened,1,10)"
            )
        )
        <= 10
    )


def test_stop(db, bars, tmp_path):
    p = tmp_path / "STOP"
    p.touch()
    assert run(db, {"TSLA": bars}, halt=p)["closed"] == 0


def test_missing_benchmark(db, bars):
    assert run(db, {"TSLA": bars}, benchmark="SPY")["closed"] == 0


def test_model_warmup(db, bars):
    run(db, {"TSLA": bars}, "test-shadow")
    assert run(db, {"TSLA": bars}, "test", gate=True)["closed"] == 0


def test_news_timestamp():
    ts = pd.Timestamp("2026-12-22T15:00:00Z")
    data = [
        dict(
            ticker="ABC",
            time=(ts - pd.Timedelta(minutes=14)).isoformat(),
            title="ABC beats and raises",
        )
    ]
    assert pipeline.news_items(data, ts) == {"ABC": [(ts, 1)]}


def test_options():
    assert option(105, 100, 0, 0.3, 1) == 5 and option(95, 100, 0, 0.3, -1) == 5
    assert option(105, 100, 0.1, 0.3, 1) > option(100, 100, 0.1, 0.3, 1)


def test_api(db):
    client = TestClient(api.app)
    assert client.get("/health").json()["orders_api"] is False
    assert client.get("/books").json() == []
    assert client.post("/orders").status_code == 404
    assert client.get("/records?book=a&kind=bogus").status_code == 422


def test_credentials(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "LIVE")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "dummy")
    with pytest.raises(ValueError):
        feeds.credentials()
    monkeypatch.setenv("ALPACA_API_KEY", "PKfake")
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "false")
    with pytest.raises(ValueError):
        feeds.credentials()
    with pytest.raises(ValueError):
        broker.request("https://example.org")
    with pytest.raises(ValueError):
        broker.request("account", {"x": 1})


def test_manual_approval_and_duplicate(db, monkeypatch, tmp_path):
    now = pd.Timestamp("2026-10-19 10:15", tz=NY)
    monkeypatch.setattr(broker.pd.Timestamp, "now", lambda tz: now)
    db.execute(
        "INSERT INTO trades(book,symbol,side,entry,qty,stop,target,opened) VALUES('forward','TSLA',1,100,10,99,102,?)",
        (now.isoformat(),),
    )
    db.commit()
    sent = []

    def mock(path, payload=None):
        if payload:
            sent.append(payload)
        return {
            "account": {
                "status": "ACTIVE",
                "trading_blocked": False,
                "cash": 10000,
                "equity": 10000,
                "last_equity": 10000,
            },
            "orders": {"status": "pending_new"},
            "clock": {"is_open": True},
            "positions": [],
            "orders?status=open": [],
        }[path]

    monkeypatch.setattr(broker, "request", mock)
    with pytest.raises(ValueError):
        broker.approve(db, 1, lambda _: "yes")
    with pytest.raises(ValueError):
        broker.ticket(db, 1, now + pd.Timedelta(minutes=6))
    confirm = lambda prompt: " ".join(prompt.split()[1:3])
    broker.approve(db, 1, confirm)
    with pytest.raises(sqlite3.IntegrityError):
        broker.approve(db, 1, confirm)
    assert len(sent) == 1 and sent[0]["order_class"] == "bracket"
    (tmp_path / "STOP").touch()
    with pytest.raises(ValueError):
        broker.ticket(db, 1, now)


def test_stale(db, bars, monkeypatch):
    monkeypatch.setattr(feeds, "yahoo", lambda *a: bars)
    with pytest.raises(ValueError):
        feeds.latest(db, "TSLA", pd.Timestamp("2026-10-19 10:15", tz=NY))


def test_intraday_feed(db, bars, monkeypatch):
    end = bars.index[-1] + pd.Timedelta(minutes=5)

    def get(db, sym, now):
        return "fixture", bars

    monkeypatch.setattr(pipeline, "latest", get)
    monkeypatch.setattr(pipeline.pd.Timestamp, "now", lambda tz: end)
    assert len(pipeline.tick(db, ["TSLA"])) == 10
    assert pipeline.tick(db, ["TSLA"])[0]["closed"] == 0


def test_contracts(db):
    from contracts import simulate

    db.execute(
        "INSERT INTO trades(book,symbol,side,entry,qty,opened,closed) VALUES('opt','TSLA',1,100,1,'2026-10-19T10:15:00-04:00','2026-10-19T10:25:00-04:00')"
    )
    quotes = pd.DataFrame(
        [
            dict(
                symbol="TSLA",
                type="call",
                expiry="2026-11-20",
                strike=100,
                time="2026-10-19T14:" + m + ":00Z",
                bid=b,
                ask=b + 0.1,
            )
            for m, b in [("15", 3), ("25", 4), ("26", 8)]
        ]
    )
    assert simulate(db, "opt", quotes.iloc[1:])[0]["status"] == "no liquid entry"
    r = simulate(db, "opt", quotes)[0]
    assert r["pnl"] == 88 and 0 < r["delta"] < 1 and r["gamma"] > 0 and r["vega"] > 0


def test_models(db, bars):
    import json

    for i in range(65):
        ts = f"2026-10-01T{9 + i // 60:02}:{i % 60:02}:00-04:00"
        x = json.dumps({k: i % 3 for k in engine.FEATURES})
        db.execute(
            "INSERT INTO decisions(book,time,symbol,strategy,x) VALUES('train',?,'A','ORB',?)",
            (ts, x),
        )
        db.execute(
            "INSERT INTO trades(book,opened,closed,symbol,strategy,reason,entry,exit) VALUES('train',?,?,'A','ORB',?,100,?)",
            (ts, ts, "target" if i % 3 else "stop", 102 if i % 3 else 99),
        )
    assert engine.walk_forward(db, "train", "2026-10-01") is None
    model = engine.walk_forward(db, "train", "2026-10-02")
    prob, review, forecast = next(model([dict(x=json.loads(x))]))
    assert 0 <= prob <= 1 and 0 <= review <= 1 and -0.02 < forecast < 0.03


def test_stream_minute_rollup(db):
    db.execute(
        "CREATE TABLE minute(symbol TEXT,ts TEXT,o REAL,h REAL,l REAL,c REAL,v REAL)"
    )
    for i in range(9):
        db.execute(
            "INSERT INTO minute VALUES(?,?,?,?,?,?,?)",
            ("ABC", f"2026-10-19T13:3{i}:00Z", 100, 102, 99, 101, 10),
        )
    data = feeds.iex(db, "ABC", pd.Timestamp("2026-10-19 09:40", tz=NY))
    assert len(data) == 1 and data.iloc[0].v == 50


def test_scheduler(monkeypatch):
    from apscheduler.schedulers.blocking import BlockingScheduler

    import lab

    seen = []
    monkeypatch.setattr(
        BlockingScheduler, "start", lambda s: seen.extend(j.id for j in s.get_jobs())
    )
    lab.schedule()
    assert set(seen) == {"tick", "news", "universe", "daily", "weekly"}


@pytest.mark.parametrize("case", ["success", "timeout", "loss", "occupied", "halt", "cold", "old", "closed"])
def test_auto_paper(db, monkeypatch, tmp_path, case):
    now = pd.Timestamp("2026-10-19 10:15:40", tz=NY)
    monkeypatch.setattr(broker.pd.Timestamp, "now", lambda tz: now)
    monkeypatch.delenv("PAPERLAB_AUTO", raising=False)
    assert broker.scheduled(db, 0) == "disabled"
    monkeypatch.setenv("PAPERLAB_AUTO", "alpaca-paper")
    monkeypatch.setenv("ALPACA_API_KEY", "PK-test")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "dummy")
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")
    ts = now.floor("5min").isoformat()
    db.execute("""INSERT INTO trades(book,symbol,strategy,side,entry,qty,stop,target,opened)
        VALUES('forward','TSLA','orb',1,100,10,99,102,?)""", (ts,))
    db.execute("""INSERT INTO decisions(book,symbol,strategy,side,time,prob,review,reason)
        VALUES('forward','TSLA','orb',1,?,0.7,?,'accepted')""",
        (ts, None if case == "cold" else 0.6))
    db.commit()
    sent = []

    def mock(path, payload=None):
        if payload:
            sent.append(payload)
            if case == "timeout":
                raise TimeoutError()
            return {"status": "new"}
        return {
            "account": dict(status="ACTIVE", trading_blocked=False, cash=5000,
                            equity=4800 if case == "loss" else 5000, last_equity=5000),
            "clock": {"is_open": case != "closed"},
            "positions": [1] if case == "occupied" else [],
            "orders?status=open": [],
        }[path]

    monkeypatch.setattr(broker, "request", mock)
    if case == "halt":
        (tmp_path / "STOP").touch()
    if case == "timeout":
        with pytest.raises(TimeoutError):
            broker.scheduled(db, 0)
        assert broker.scheduled(db, 0) == "reconciliation required"
    elif case == "success":
        assert broker.scheduled(db, 0)["status"] == "new"
        assert broker.scheduled(db, 0) == "daily automatic limit"
        assert sent[0]["side"] == "buy" and sent[0]["order_class"] == "bracket"
    elif case in ("loss", "occupied", "closed"):
        with pytest.raises(ValueError):
            broker.scheduled(db, 0)
    else:
        broker.scheduled(db, int(case == "old"))
    assert len(sent) == int(case in ("timeout", "success"))
