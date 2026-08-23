# Archivia — Anna's Archive Telegram Bot — Project Context

Read this before working on the repo.

## What it is

Telegram bot to search books by title/author/ISBN and get download links
from Anna's Archive. Runs 24/7 as systemd unit `archivia`.

## Stack

- Python 3.8+ (`bot.py`), python-telegram-bot style long polling
- venv at ./venv; deps in requirements.txt
- Token in `.env` (BOT_TOKEN=..., from @BotFather) — SECRET

## Folder structure

```
bot.py           Entry point: handlers, inline buttons UI
data_fetcher.py  Anna's Archive search + download-link queries
config.py        Reads .env
requirements.txt / venv/
```

## Gotchas

- Restarting the bot mid-poll is safe but may drop an in-flight update.
- Educational-purpose project: respect copyright / ToS.

## Running

    sudo systemctl restart archivia
    journalctl -u archivia -f
