# LINE PC → MT5 → Telegram Interactive SL/TP Bot

Automated trading bridge that listens to **LINE PC Windows Toast Notifications**, parses signals (pre-configured for the `HT-PC` Gold Buy/Sell format), executes orders on **MetaTrader 5** with risk guardrails, and lets you monitor or adjust **SL/TP interactively via Telegram**.

## Project Structure

```text
.
├── .env.example                # Config template (copy to .env)
├── config.py                   # Loads & validates .env configuration
├── main.py                     # Asyncio entry point (LINE watcher + Telegram bot)
├── requirements.txt            # Python dependencies
├── services/
│   ├── line_watcher.py         # WinRT Windows Toast Notification watcher
│   ├── signal_parser.py        # Signal parser & casual-chat filter
│   ├── mt5_trader.py           # MT5 execution, guardrails, SL/TP & close
│   └── telegram_bot.py         # Alerts & interactive Reply/Command handlers
├── storage/
│   └── state_db.py             # SQLite state (tickets, Telegram msg IDs, cooldowns)
├── tests/
│   └── test_signal_parser.py   # Unit tests with real HT-PC signal formats
└── logs/
    └── bot.log                 # Rotating log file (created on first run)
```

## Quick Start (Windows)

### 1. Install Python (3.11 or 3.12 recommended for `MetaTrader5` + `winrt`)
Download Python 3.11/3.12 (64-bit) from https://www.python.org/downloads/windows/ and check **"Add python.exe to PATH"**.

### 2. Create Virtual Environment & Install Dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 3. Run Unit Tests
```powershell
pytest -v
```

### 4. Configure `.env`
```powershell
Copy-Item .env.example .env
```
Edit `.env` and fill in:
- `TELEGRAM_BOT_TOKEN`, `ALLOWED_TELEGRAM_USER_IDS`, `TELEGRAM_ALERT_CHAT_ID`
- `TARGET_GROUP_NAME` (your LINE group name) and `ALLOWED_SENDERS=HT-PC`
- `SYMBOL_MAP` (match your broker's exact Gold symbol, e.g. `GOLD:XAUUSD` or `GOLD:XAUUSDm`)
- Keep `DRY_RUN=true` during initial testing!

### 5. Prepare LINE PC & MT5
- **LINE PC**: Enable **Use Windows notifications** and **Message preview**. Do **not** leave the target group chat window focused/open (Windows suppresses Toast notifications for the active chat).
- **Windows Privacy**: Ensure **Settings → Privacy & security → Notifications** allows desktop apps to access notifications.
- **MT5**: Log into your **Demo** account and enable **Algo Trading**.

### 6. Run the Bot
```powershell
python main.py
```

## Telegram Commands
- **Reply to an order alert** with `SL TP` (e.g. `3770 3787` or `3770 0` to set SL only)
- `/sltp <ticket> <sl> <tp>` — Modify SL/TP directly by ticket
- `/status` — Show open positions managed by the bot
- `/close <ticket>` — Emergency close a position
- `/help` — Show command help

