# Setup

## Cloud alerts on GitHub Actions (₹0, laptop can be off)
Prices come from Yahoo Finance (`"data": "yahoo"`), so no broker login is needed. `.github/workflows/alerts.yml` runs every weekday at 09:05 IST on GitHub's servers, scans until 14:50, and pushes alerts to the ntfy app on your phone. After each day it commits `trades.csv` and `state/` back to the repo, which also keeps the schedule from being paused for inactivity.

1. Free GitHub account, public repository with these files.
2. Repository → Settings → Secrets and variables → Actions → New secret: `NTFY_TOPIC` = the value from `.env`.
3. Actions tab → trade-alerts → Run workflow, to test it once.

Results: open `trades.csv` in the repo, or run `python bot.py report alerts` locally after `git pull`.

## Alerts mode on your laptop (₹0, no VM)
`"mode": "alerts"` places no orders. It scans, then alerts you what to do in Groww: buy or short-sell with stop loss and target, move the stop, sell now. It tracks the result in `trades.csv` as if you followed every alert.

Alerts arrive two ways, both free with no account:
- Windows pop-up on the laptop (`DESKTOP_ALERTS=1`).
- Phone push via ntfy: install the ntfy app (Play Store or App Store), tap +, and subscribe to the `NTFY_TOPIC` value from `.env`. Keep that name private: anyone who knows it can read the alerts.

1. Fill in the Kotak keys in `.env` (used only for login and live prices).
2. Test during market hours: `venv\Scripts\python bot.py check`
3. Start it automatically at 09:00 on weekdays:

```
schtasks /Create /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 09:00 /TN TradingAlerts /TR "C:\Users\verma\OneDrive\Documents\codes\venv\Scripts\python.exe C:\Users\verma\OneDrive\Documents\codes\bot.py run"
```

Keep the laptop on, plugged in and awake until 15:30. Results: `venv\Scripts\python bot.py report alerts`

## 1. Kotak Neo Trade API
1. Open a Kotak Neo account on the Trade Free plan.
2. In the Neo app or web: Invest → Trade API → API Dashboard. Create an application and copy the consumer key.
3. Register TOTP: Invest → Trade API → TOTP Registration. When the QR code appears, choose the option that shows the text setup key and copy it. This is `KOTAK_TOTP_SECRET`.
4. Note your UCC (client code) and your MPIN.
5. Under the API Dashboard, whitelist the static IP of your server (step 2 below).

## 2. Oracle Cloud Always Free VM
1. Create an Always Free account and pick the Mumbai or Hyderabad home region.
2. Create an Ubuntu VM (Always Free shape) and download the SSH key.
3. Networking → Reserved Public IPs: create one and attach it to the VM's primary VNIC, so the IP never changes.
4. Whitelist that IP in Kotak (step 1.5).
5. On the VM:

```bash
sudo timedatectl set-timezone Asia/Kolkata
sudo apt update && sudo apt install -y python3-venv
mkdir -p ~/trader
curl ifconfig.me
```

The `curl` output must equal the IP you whitelisted.

## 3. Telegram (optional, instead of or alongside ntfy)
1. Message @BotFather, send `/newbot`, copy the token.
2. Send any message to your new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`.

## 4. Install on the VM
Copy `bot.py strategy.py broker.py notify.py config.json requirements.txt .env.example` to `~/trader`, then:

```bash
cd ~/trader
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env
nano .env
chmod 600 .env
mkdir -p logs state
```

## 5. Verify against the real API (market hours, 09:15 to 15:30 IST)
```bash
./venv/bin/python bot.py check
```
This logs in and prints raw responses. Confirm:
- `quotes parsed` shows sensible `ltp`, `volume` (cumulative day volume), `vwap` (day VWAP) and `prev_close`.
- `index parsed` shows the Nifty quote. If it prints `None`, the regime filter stays "flat".
- `symbol not found` warnings in `logs/bot.log` for any watchlist symbol: fix the name in `config.json`.
- After a paper day, look in `logs/bot.log` for order or status oddities.

If any field differs, correct `parse_quote` and `classify` in `broker.py`.

## 6. Cron
```bash
crontab -e
```
```
0 9 * * 1-5 cd /home/ubuntu/trader && ./venv/bin/python bot.py run >> logs/cron.log 2>&1
```
The bot logs in, waits for 09:15, trades, squares off at 15:10 and exits. On holidays it detects zero volume and exits.

## 7. Paper first
`config.json` ships with `"mode": "paper"`: live prices, simulated fills, same risk rules.

```bash
./venv/bin/python bot.py report
./venv/bin/python bot.py report paper
```

Go live only when `report` shows positive net P&L after charges over 50+ trades. Then set `"mode": "live"`.

## Go-live checklist
- `curl ifconfig.me` on the VM equals the whitelisted IP.
- `check` output looked right on a trading day.
- 50+ paper trades with positive net.
- Telegram alerts arrive.
- You know how to stop it: `touch ~/trader/STOP` squares off and ends the day. Delete the file afterwards.
- Check the Kotak app for open positions after the first live days.

## Offline tests (any machine)
```bash
python -m unittest discover -s tests
```
