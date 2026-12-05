# 🛡️ HardStop — Automated Risk Guardian

**HardStop** *(by Nikhil Seepana)* is a standalone, automated Risk Guardian and discipline enforcement daemon built for retail options buyers. It monitors live MTM and per-lot position drawdowns in real time, triggers automatic market square-offs upon breach, enforces a strict **No-Reset** daily lock, and sends instant alerts via Telegram.

---

## Core Safeguards

- **Dynamic SL Per Lot**: `Allowed Loss = SL_per_lot × num_lots` evaluated per open option position.
- **Daily Loss Limit (Global Hard Stop)**: Cancels all pending open orders, squares off all open positions at `MARKET`, and locks the account (`BREACHED_LOCKED`) until `08:00 IST` the next day.
- **Max Trades Per Day**: Caps total executed entry orders per session.
- **Block Averaging Down**: Auto-exits a losing position if you add quantity to it.
- **Strict No-Reset Rule**: No `/reset` or `/unlock` exists in the UI, REST API, or Telegram bot. Once locked, limits can only be tightened until `08:00 IST` tomorrow.
- **Post-Breach Guard**: Any manual order or position opened while `BREACHED_LOCKED` is immediately cancelled/squared off.

---

## Installation

### Option A: Windows `.exe` (Recommended — No Python Required)

1. Go to the **Releases** page (or **Actions → Build HardStop Windows EXE → Artifacts**) on GitHub:
   `https://github.com/seepananikhil/hardstop`
2. Download **`HardStop.exe`** (`HardStop-Windows-EXE.zip` if from Actions).
3. Double-click **`HardStop.exe`**.
   - Windows SmartScreen may ask for confirmation on first run → click **More info → Run anyway**.
   - Your browser will automatically open `http://127.0.0.1:8765/`.
   - A local `hardstop.db` file is created next to the `.exe` to persist your daily lock across restarts.

---

### Option B: Run from Source (Python 3.10+)

```bash
git clone https://github.com/seepananikhil/hardstop.git
cd hardstop
pip install -r requirements.txt
cp .env.example .env
python -m guardian.server
```

Open **`http://127.0.0.1:8765/`** in your browser.

---

## Kotak Neo & TOTP Setup

1. **Get API Credentials (`Consumer Key` & `Access Token`)**
   - Follow this step-by-step walkthrough if you need help setting up Kotak Neo API without a static IP:
     👉 [Copy Trading with Kotak Without Static IP (AlgoDelta Guide)](https://algodelta.com/blog/copy-trading-with-kotak-without-static-ip/)
   - Log in to the **Kotak Neo** web/app and navigate to **More → Trade API** (or the Kotak Neo Developer Portal).
   - Create/activate an API app to get your **Consumer Key** and generate your OAuth **Access Token (Bearer)**.
2. **Enable & Get TOTP (6-Digit Code)**
   - In Kotak Neo **Security / 2FA Settings**, enable **TOTP (Authenticator App)**.
   - Scan the QR code using **Google Authenticator**, **Microsoft Authenticator**, or **Authy**.
   - Your authenticator app will now generate a rotating **6-digit TOTP** every 30 seconds.
3. **Connect Inside HardStop**
   - Open `http://127.0.0.1:8765/` → click **⚙️ Rules & Broker** → **Broker & Telegram** tab.
   - Enter:
     - **Consumer Key** (API Key)
     - **Mobile Number** (e.g. `+9198XXXXXXXX`)
     - **UCC (Client Code)**
     - **MPIN** (your 6-digit Kotak Neo MPIN)
     - **TOTP** (current 6-digit code from your authenticator app)
   - Click **Connect Kotak Neo**.

---

## Telegram Bot Setup (Alerts & Remote `/status`, `/panic`)

1. **Create Your Bot & Get `Bot Token`**
   - Open Telegram and search for **`@BotFather`**.
   - Send `/newbot`, choose a name (e.g. `My HardStop Guardian`) and a username ending in `bot` (e.g. `my_hardstop_bot`).
   - Copy the **HTTP API Token** (looks like `123456789:ABCdefGHIjklMNOpqrsTUVwxyz`).
2. **Get Your `Chat ID`**
   - Open your newly created bot in Telegram and click **Start** (send `/start`).
   - Search for **`@userinfobot`** (or `@RawDataBot`) in Telegram and send `/start` to see your numeric **Id** (e.g. `987654321`).
   - *(Alternatively, visit `https://api.telegram.org/bot<YOUR_BOT_TOKEN>/getUpdates` in your browser after messaging your bot and copy `"chat":{"id": ...}`.)*
3. **Test Inside HardStop**
   - Open **⚙️ Rules & Broker → Broker & Telegram**.
   - Paste your **Bot Token** and **Chat ID**, then click **Send Test Ping**.
   - You should immediately receive: `🛡️ HardStop Risk Guardian — Test ping successful!`

### Telegram Alerts & Commands

- **Automatic Alerts**: Morning Armed summary, 50% & 80% Drawdown Warnings, Per-Lot SL Triggered, Hard Stop Triggered, and Post-Breach Order Blocked.
- **Commands**:
  - `/status` — Live MTM, remaining daily risk buffer, and trades left.
  - `/panic` — Immediate market square-off of all positions + day lock.
  - *(Note: `/reset` and `/unlock` are strictly disabled.)*

---

## External Trading Engine Hooks

If you run an automated algo engine alongside HardStop, query these endpoints on `http://127.0.0.1:8765`:

- `GET /api/engine/pre-trade-check` — Check `allowed: true/false`, `remaining_daily_risk`, and `trades_remaining` before placing an order.
- `POST /api/engine/order-event` — Report executed orders (`order_id`, `symbol`, `side`, `quantity`, `status`, `price`).

---

## Running Tests

```bash
python -m pytest -v
```
