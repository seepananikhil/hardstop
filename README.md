# 🛡️ HardStop (`hardstop`)

**HardStop** is a standalone, automated Risk Guardian and discipline enforcement service built for retail options buyers. It runs as an independent daemon with its own SQLite state store, monitors live MTM and per-lot position drawdowns in real time, triggers automatic market square-offs on breach, and delivers instant alerts via Telegram.

## Core Architecture

```
hardstop/
├── guardian/                  # Standalone Risk Guardian Daemon (Core)
│   ├── adapters/
│   │   ├── base.py            # Abstract BrokerAdapter interface + MockBrokerAdapter
│   │   └── kotak_neo.py       # Kotak Neo API & WebSocket implementation
│   ├── engine/
│   │   ├── monitor.py         # Sub-second MTM & SL-per-lot evaluation loop
│   │   ├── enforcer.py        # Order cancellation, market exit & post-breach guard
│   │   └── state_lock.py      # Anti-tamper daily lock & IST 08:00 day-rollover logic
│   ├── notifications/
│   │   └── telegram_bot.py    # Proactive alerts & /status, /panic handlers
│   ├── storage/
│   │   └── database.py        # SQLite persistence (survives restarts)
│   └── server.py              # FastAPI REST, WebSocket & external engine hooks
├── ui/                        # Single-page frontend
│   ├── index.html             # Kotak Neo connect + Risk setup + Locked dashboard
│   └── app.js                 # Live WebSocket/polling UI binding
└── tests/
    ├── test_sl_per_lot.py     # Dynamic SL scaling by lot size
    ├── test_no_reset.py       # Strict no-reset & tightening-only enforcement
    └── test_breach_flow.py    # Global hard stop, post-breach guard & API hooks
```

## Quick Start

```bash
cd hardstop
pip install -r requirements.txt
cp .env.example .env
python -m guardian.server
```

Open `http://127.0.0.1:8765` in your browser.

## Key Safeguards

- **Dynamic SL Per Lot**: `Allowed Loss = SL_per_lot × num_lots` evaluated per open position.
- **Daily Loss Limit (Global Hard Stop)**: Cancels all open orders, squares off all open positions at `MARKET`, and transitions to `BREACHED_LOCKED`.
- **Max Trades Per Day**: Caps total executed entry trades per session.
- **Strict No-Reset Rule**: No `/reset` or `/unlock` exists in the UI, REST API, or Telegram bot. Once locked, limits can only be tightened until `08:00 IST` the next day.
- **Post-Breach Guard**: Any manual order or position opened while `BREACHED_LOCKED` is immediately cancelled/squared off.
- **Engine Hooks**: External trading engines can query `GET /api/engine/pre-trade-check` before placing orders and report executions to `POST /api/engine/order-event`.

## Running Tests

```bash
pytest -v
```
