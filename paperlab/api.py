"""Read-only local API. No execution endpoints."""

from contextlib import closing
from typing import Literal

from fastapi import FastAPI, Query

from engine import HOME, connect, rows, summary
from lab import report

app = FastAPI(title="PaperLab", version="2.0")
Mode = Literal["paper", "demo", "custom"]


def database(mode):
    return closing(connect(HOME / (mode + ".db")))


@app.get("/health")
def health():
    return {
        "mode": "simulation",
        "halted": (HOME / "STOP").exists(),
        "orders_api": False,
    }


@app.get("/books")
def books(mode: Mode = "paper"):
    with database(mode) as db:
        return [
            summary(db, b["book"]) for b in rows(db, "SELECT book FROM checkpoints")
        ]


@app.get("/report")
def review(book: str, mode: Mode = "paper", days: int = Query(7, ge=1, le=365)):
    import datetime

    with database(mode) as db:
        latest = db.execute(
            "SELECT stamp FROM checkpoints WHERE book=?", (book,)
        ).fetchone()
        date = (
            datetime.date.fromisoformat(latest[0][:10])
            if latest and mode != "paper"
            else None
        )
        return report(db, book, days, date)


@app.get("/records")
def records(
    book: str,
    kind: Literal["trades", "decisions", "events"] = "trades",
    mode: Mode = "paper",
    limit: int = Query(100, ge=1, le=500),
):
    with database(mode) as db:
        if kind == "events":
            return rows(db, "SELECT * FROM events ORDER BY rowid DESC LIMIT ?", limit)
        return rows(
            db,
            "SELECT * FROM " + kind + " WHERE book=? ORDER BY rowid DESC LIMIT ?",
            book,
            limit,
        )
