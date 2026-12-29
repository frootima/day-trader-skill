# PaperLab

This optional Python 3.12 application adds local long and short simulations, historical replay, automated paper portfolios and a read-only dashboard to the 11 original skills. Research only. Results do not establish an edge. No live brokerage mode is implemented.

## Run the offline example

From a fresh checkout, use a virtual environment outside the repository. Linux needs libgomp1 and macOS may need libomp for LightGBM.

```bash
python3.12 -m venv ../paperlab-venv
source ../paperlab-venv/bin/activate
python -m pip install -r paperlab/requirements.txt
python -m unittest discover -s tests
python -m pytest -q -p no:cacheprovider paperlab
python paperlab/lab.py smoke
python paperlab/lab.py demo
python paperlab/lab.py report --demo --book adaptive-shadow --days 90
python -m streamlit run paperlab/dashboard.py --server.address=127.0.0.1
```

Open http://127.0.0.1:8501 and choose **Historical replay**. The first run trains models and may take a minute. Replays resume at the last bar. Set PAPERLAB_HOME to a new directory for a fresh experiment. The default is trader/lab under the repo, ignored by Git. Keep this directory private. Do not point different versions at the same database.

The smoke test runs the upstream scanner, news, entry, exit, time machine, budget, risk, broker ticket, alerts, earnings and congressional disclosures against bundled data. The last two are independent research examples. The broker step only renders a proposal. The separate PaperLab engine uses its own strategy, sizing and exit rules, without overriding the original long-only planners.

## Start forward simulation

Run each long-running process in its own terminal with the same virtual environment and state directory.

```bash
python paperlab/lab.py universe
python paperlab/lab.py schedule
python -m uvicorn api:app --app-dir paperlab --host 127.0.0.1 --port 8000
python -m streamlit run paperlab/dashboard.py --server.address=127.0.0.1
```

The first command builds today's shortlist if you missed the scheduled scan. Outside market hours a tick skips trading. During the session you can test a subset with `python paperlab/lab.py tick --symbols AAPL MSFT NVDA`. Use a separate PAPERLAB_HOME for manual experiments to avoid advancing the scheduled checkpoint. Run only one scheduler per directory. A running host, persistent disk, clock synchronization and internet access are required. Closing the process ends monitoring. ChatGPT reports are separate.

| New York schedule | Work |
| --- | --- |
| 07:00 weekdays | Refresh Nasdaq Trader universe and scan daily setups, require $5 and 1M shares, retain up to 50 by dollar volume |
| 09:00 through 15:45 every 15 minutes | Collect headlines for the first 10 symbols, timestamp at first observation |
| Every five minutes during the regular session, 40 seconds after the close of each bar | Process completed bars, update virtual positions, exits and decisions |
| 16:15 and Friday 16:20 | Save daily and rolling seven-day JSON reports |

XNYS calendar controls holidays and shortened sessions. Failed data requests appear in Events. Check coverage before relying on results. A stale list, empty scan, missing benchmark, incomplete bars or a halt can prevent entries. Missing quotes can delay exits. Missed fills are not reconstructed as live fills. Check the last bar timestamp and open positions after an outage. The scanner uses unofficial Yahoo data with potential lag and rate limits. A full scan can take many minutes.

```bash
python paperlab/lab.py stop
python paperlab/lab.py resume
python paperlab/lab.py report --book forward-shadow --days 7
```

STOP blocks paper submissions and new local entries. Local positions exit on the next available bar while the flag is present. An intraday halt stays latched for that session. STOP cannot cancel or flatten any Alpaca orders. Inspect those separately at the broker.

The API at http://127.0.0.1:8000/docs exposes GET health, books, report and records. For example use /books?mode=demo and /report?mode=demo&book=adaptive-shadow&days=90. Keep it on loopback. Use the dashboard to compare portfolios, inspect rejection reasons and export trades.

### Docker alternative

```bash
docker compose -f paperlab/compose.yaml up -d --build
docker compose -f paperlab/compose.yaml exec scheduler python lab.py demo
docker compose -f paperlab/compose.yaml exec scheduler python lab.py universe
docker compose -f paperlab/compose.yaml logs scheduler
docker compose -f paperlab/compose.yaml down
```

The named volume retains data and ports bind to localhost. The default services receive no Alpaca secrets. Run a single instance of each service.

## What gets measured

Each strategy gets its own independent virtual account. The combined shadow account ranks competing signals by relative volume, relative strength and headline direction. The reviewed account applies an additional learned filter. These are overlapping experiments. Never sum their profits. Separate ledgers hold demo.db, custom.db and paper.db. Both the portfolio and individual signal decisions persist in SQLite. Re-running the same completed bar is idempotent.

- The SPY session return classifies a move of at least +0.2% as bullish or at most -0.2% as bearish. Otherwise the regime is range-bound. The bundled TSLA replay uses its own trend as a proxy because it has no contemporaneous SPY data.
- Strategies include a 15-minute opening range breakout with body, ATR and volume confirmation, session VWAP crosses, 12/26/9 MACD, RSI-14 recovery, three-bar momentum, a reversal from two ATR away from VWAP, volume-confirmed momentum, and headline-confirmed momentum. News uses keyword counts and can misclassify unrelated headlines. The TSLA demo has no continuous news feed, so the news book stays empty.
- The shadow book trains on earlier completed sessions only. LightGBM and XGBoost estimate target-hit scores. A separate logistic regression reviews the same features. A LightGBM regressor estimates exit price from the predicted return. Model scores are experimental and uncalibrated. These models share training data and are not independent evidence. A reviewed trade needs ensemble score >= 0.40 and review score >= 0.35. The reviewed book waits for 60 earlier closed shadow samples, at least 12 of each class. The report compares price MAE with an unchanged-price baseline and gives a Brier score.
- Defaults in engine.Limits use $100,000 per book, $50 planned risk per trade, $250 daily loss guard, 10 entries, five simultaneous positions, 20% notional cap per symbol, no leverage. Stops use 1.5 ATR and targets twice the planned price risk. At the end of the session entries stop 30 minutes before close and local positions flatten five minutes before close when bars are available.
- Local fills assume the signal close plus adverse two basis points per side. Stops win ties and gap exits use the worse price. Filling at a completed bar close is optimistic. Borrow availability, halts, queue priority, spreads beyond modeled costs, financing, commissions and exact exchange fills are not modeled. Loss limits can be exceeded. Drawdown uses closed trades only.
- A synthetic one-contract comparison uses 30 days to expiry, 30% fixed IV, zero rates and dividends, and $2 round-trip cost. It is excluded from portfolio results. For historical option quotes the optional comparison below buys at ask, sells at bid, uses the same underlying trade times and flags missing fills. No real options orders.

### Custom data

```bash
python paperlab/lab.py csv --file bars.csv --book experiment1
python paperlab/lab.py options --file quotes.csv --book experiment1
```

Bars CSV columns are time,symbol,o,h,l,c,v with ISO UTC five-minute bar start timestamps, complete regular-session bars, SPY and at least one stock. Use a new book per experiment. Quotes CSV columns are time,symbol,expiry,strike,type,bid,ask with UTC timestamps, YYYY-MM-DD expiry and call or put. Use --demo --book adaptive-shadow on the options command to compare the demo against your own quotes. Contract selection uses 7 to 45 days to expiry, near-the-money strike, maximum ask/bid ratio 1.2 and quotes under one minute old. Direction selects call or put. IV, delta, gamma, theta and vega are model estimates.

### Optional Alpaca paper integration

Rotate previously disclosed keys. Provide fresh ALPACA_API_KEY, ALPACA_SECRET_KEY and ALPACA_PAPER_TRADE=true via a local secret manager. Do not paste secrets into chat, source, images, logs or Git. No keys are needed for offline tests or local simulated fills.

```bash
python paperlab/lab.py account
python paperlab/lab.py stream --symbols SPY TSLA AAPL
```

Stream runs separately and aggregates five complete IEX minutes. The scheduler uses Yahoo five-minute bars when the cache lacks warmup history or is stale. The feeds can differ. Restart the stream after a disconnect. Account shows status, count of positions and exchange clock.

By default the CLI command `python paperlab/lab.py approve --id NUMBER` can submit a paper bracket. It shows one fresh open reviewed forward long and requires typing its exact ticket confirmation. It checks account status, buying cash, losses, open orders and positions. A durable client ID prevents automatic resubmission after a timeout. Reconcile uncertain submissions, unfilled day orders, exits and overnight positions directly at Alpaca. Local P&L and alerts describe the simulator only. The HTTP API never submits orders. All shorts and options remain local simulations.

### Automatic paper orders

Supply the fresh paper credentials above to the scheduler process only. Run one scheduler on a persistent host. Choose either Python or Compose, never both. From the repository root run `PAPERLAB_AUTO=alpaca-paper python paperlab/lab.py schedule` or `PAPERLAB_AUTO=alpaca-paper docker compose -f paperlab/compose.yaml up -d --build` with credentials exported from your secret manager. Start before 07:00 Eastern or run the universe command first in the same state directory. Unset PAPERLAB_AUTO and restart or recreate the scheduler to disable automatic orders.

Each successful five-minute cycle may submit the highest scoring newly accepted reviewed long as a DAY limit bracket without confirmation. At most one automatic attempt per New York day per database. No entries in the final 30 minutes. Maximum planned stop risk $50, notional $20,000. An account equity drop of $200 or more from prior close, existing positions or open orders block submission. Stops do not guarantee a fill price. Cold models can produce no orders. Local exits do not close broker positions. Check the paper account for partial fills and residual exposure before the close.

Check the events and submissions tables. After a timeout, pending reconciliation blocks further submissions. Stop the scheduler, match the client ID against Alpaca paper order history and verify positions. Only after resolving the outcome, record the verified status in submissions for that ID. Never delete reservations to retry. STOP blocks new orders but leaves existing broker orders intact.

[Alpaca paper trading](https://docs.alpaca.markets/us/docs/paper-trading) · [Market stream](https://docs.alpaca.markets/us/docs/real-time-stock-pricing-data) · [Bracket orders](https://docs.alpaca.markets/us/docs/orders-at-alpaca)
