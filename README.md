# AquaLog Telegram Bot

AquaLog is a Telegram bot for tracking daily water intake. It stores one JSON
file per Telegram chat, supports multiple users, sends hydration reminders, and
lets users log water in millilitres or US fluid ounces.

## Features

- Daily water goal of `2000 ml / 67.6 oz`.
- Per-user persistent data files named `water_data_<chat_id>.json`.
- Per-user timezone, language, reminder window, reminder enabled state, and
  custom glass size.
- Water entries in both metric and US fluid ounce units.
- Quick message logging:
  - `1` adds one configured glass.
  - `2` adds two configured glasses.
  - `320ml` adds 320 ml.
  - `6oz` adds 6 fl oz.
- Editable current-day entries with timestamps.
- Historical date lookup and historical total edits.
- JSON download and upload for per-user backup/restore.

## Commands

| Command | Description |
| --- | --- |
| `/start` | Start or reset the bot and enable reminders. |
| `/help` | Show all commands and input examples. |
| `/enable` | Enable reminders. |
| `/disable` | Disable reminders. |
| `/next` | Show the next scheduled reminder. |
| `/status` | Show today's total in ml and oz. |
| `/add [amount]` | Add one glass, or an amount like `320ml`, `8oz`, or `0.5l`. |
| `/set_glass <amount>` | Set the user's glass size, for example `250ml` or `8oz`. |
| `/records` | Show today's individual entries with the recorded time and editable index. |
| `/edit_record <number> <amount>` | Edit one of today's entries, for example `/edit_record 2 320ml`. |
| `/day <date>` | Show the total for a date, for example `/day 2026-04-28` or `/day 28/04/2026`. |
| `/set_day <date> <amount>` | Set the total for a past date, for example `/set_day 2026-04-27 1800ml`. |
| `/week` | Show the last 7 days. |
| `/month` | Show the last 30 days. |
| `/set_hours <start> <end>` | Set the reminder window in 24-hour format. |
| `/set_timezone <zone>` | Set an IANA timezone or numeric UTC offset. |
| `/set_language <code>` | Set language: `en`, `es`, or `zh`. |
| `/download` | Download the chat's JSON data file. |
| `/upload` | Replace the chat's data from an uploaded JSON backup. |
| `/info` | Show bot information and command help. |

## Data Format

Each chat gets a file in the project directory:

```json
{
  "timezone": "America/Mexico_City",
  "language": "es",
  "wake_start": 8,
  "wake_end": 20,
  "reminders_active": true,
  "glass_size_ml": 233,
  "dates": {
    "2026-04-28": {
      "total_ml": 466,
      "records": [
        {
          "timestamp": "2026-04-28T08:15:00-06:00",
          "ml": 233
        },
        {
          "timestamp": "2026-04-28T10:30:00-06:00",
          "ml": 233
        }
      ]
    }
  }
}
```

`total_ml` is the authoritative daily total. Current-day entry edits update the
selected record and adjust `total_ml` by the difference. Historical total edits
update `total_ml` and add a `manual_total_edit` audit object to that day.

## Requirements

- Python 3.9+
- A Telegram bot token from BotFather
- Dependencies in `requirements.txt`

Install dependencies:

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

Create a `.env` file:

```env
TELEGRAM_BOT_TOKEN=123456:your-token-here
```

Run locally:

```bash
python script.py
```

## Deployment Notes

The bot is designed to run as a long-lived process, commonly under `systemd`.
Make sure the service runs from this project directory so `.env`, translation
files, and per-user `water_data_*.json` files are available.

Example service shape:

```ini
[Service]
WorkingDirectory=/telegram-bots/aqualog-tg
ExecStart=/telegram-bots/aqualog-tg/.venv/bin/python /telegram-bots/aqualog-tg/script.py
Restart=always
```

After updating code on a server:

```bash
systemctl restart <service-name>
systemctl status <service-name>
```

## Safety

- Do not commit `.env` or `water_data_*.json`.
- Back up the deployment directory before replacing code if production data is
  stored alongside the script.
- This bot stores all water amounts internally as millilitres and converts to
  ounces for display.
