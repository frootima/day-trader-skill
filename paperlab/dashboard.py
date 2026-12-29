from contextlib import closing

import pandas as pd
import streamlit as st

from engine import HOME, connect, rows, summary

st.set_page_config(page_title="PaperLab", layout="wide")
st.title("PaperLab")
st.caption("SIMULATION ONLY   /   US equities   /   New York time   /   USD")
mode = st.sidebar.radio(
    "Ledger",
    ["paper", "demo", "custom"],
    format_func=lambda x: {
        "paper": "Forward simulation",
        "demo": "Historical replay",
        "custom": "Imported bars",
    }[x],
)
st.sidebar.info(
    "Forward tracks eight individual strategies and two combined virtual portfolios. The shadow portfolio trains the reviewer. The reviewed portfolio can stay flat while it learns."
)
if mode == "demo":
    st.warning(
        "Historical TSLA only. The market proxy is TSLA itself. No recorded news in this sample."
    )


@st.fragment(run_every="15s")
def show():
    with closing(connect(HOME / (mode + ".db"))) as db:
        if (HOME / "STOP").exists():
            st.error("Local halt active")
        books = rows(db, "SELECT * FROM checkpoints ORDER BY book")
        events = rows(db, "SELECT * FROM events ORDER BY rowid DESC LIMIT 50")
        if not books:
            st.info("No sessions yet. Run the demo or start a forward scan.")
            if events:
                st.dataframe(events)
            return
        names = [r["book"] for r in books]
        b = st.selectbox(
            "Portfolio",
            names,
            index=names.index("adaptive-shadow") if "adaptive-shadow" in names else 0,
        )
        st.caption(
            "Last processed bar  " + next(r["stamp"] for r in books if r["book"] == b)
        )
        metrics = summary(db, b)
        for col, (k, t) in zip(
            st.columns(5),
            [
                ("net", "Realized P&L"),
                ("unrealized", "Open P&L"),
                ("closed", "Closed trades"),
                ("win_pct", "Win rate (%)"),
                ("drawdown", "Closed drawdown"),
            ],
        ):
            col.metric(t, metrics[k] if metrics[k] is not None else "N/A")
        df = pd.DataFrame(
            rows(db, "SELECT * FROM trades WHERE book=? ORDER BY opened,id", b)
        )
        if not df.empty:
            x = df.dropna(subset=["closed"]).sort_values("closed").copy()
            if not x.empty:
                x["Cumulative P&L"] = x.pnl.cumsum()
                st.line_chart(x.set_index("closed")["Cumulative P&L"], color="#028578")
                st.subheader("Results by direction and regime")
                st.dataframe(
                    x.groupby(["regime", "side", "strategy"]).pnl.agg(
                        ["count", "mean", "sum"]
                    )
                )
        t1, t2, t3, t4 = st.tabs(
            ["Trades", "Signal decisions", "Compare portfolios", "Data quality"]
        )
        t1.dataframe(df)
        t1.caption(
            "Side +1 is long and -1 is short. Option P&L is a synthetic one-contract comparison, excluded from equity."
        )
        t1.download_button("Download trades", df.to_csv(index=False), "trades.csv")
        t2.dataframe(
            rows(
                db,
                "SELECT * FROM decisions WHERE book=? ORDER BY rowid DESC LIMIT 250",
                b,
            )
        )
        t3.dataframe([summary(db, n) for n in names])
        t4.dataframe(events)


show()
