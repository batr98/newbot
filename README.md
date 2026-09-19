# Gemini-Powered Telegram Bot

A Telegram bot that uses Google's **Gemini API** to translate text, summarize
long passages, answer questions, and hold a normal chat conversation (with
short-term memory per chat).

## Features

| Command | What it does |
|---|---|
| `/start` | Welcome message |
| `/help` | Lists all commands |
| `/translate <language> <text>` | Translates text; also accepts `/translate <German><Hello>` or `/translate Hello to German`. Can be used by replying to a message with `/translate <language>` |
| `/summarize <text>` | Summarizes text. Can also be used by replying to a message with `/summarize` |
| `/ask <question>` | One-off question to Gemini, no memory |
| `/reset` | Clears the chat's conversation memory |
| `/settings` | Select reply language and concise/detailed answers |
| `/language <language>` | Set the reply language without opening the menu |
| *(any plain message)* | Sent to Gemini as a chat message, remembering the last few turns |

## 1. Get your credentials

1. **Telegram bot token** — message [@BotFather](https://t.me/BotFather) on
   Telegram, run `/newbot`, and follow the prompts. You'll get a token like
   `123456789:ABCdefGhIJKlmNoPQRstuVwxyZ`.
2. **Gemini API key** — go to
   [Google AI Studio](https://aistudio.google.com/apikey) and create a free
   API key.

## 2. Install dependencies

Requires Python 3.10+.

```bash
pip install -r requirements.txt
```

## 3. Configure environment variables

Copy the example file and fill in your keys:

```bash
cp .env.example .env
```

Edit `.env`:

```
TELEGRAM_BOT_TOKEN=123456789:ABCdefGhIJKlmNoPQRstuVwxyZ
GEMINI_API_KEY=AIzaSy...
GEMINI_MODEL=gemini-2.5-flash
```

You can swap `GEMINI_MODEL` for another Gemini model available to your API key.

## 4. Run the bot

```bash
python bot.py
```

The bot runs in polling mode — no public server or webhook needed. Open
Telegram, find your bot, and send `/start`.

## Deploy on Railway

1. Create a new Railway project and select **Deploy from GitHub repo**.
2. Choose this repository. Railway will build it with the included `Dockerfile`.
3. In Railway **Variables**, add `TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, and
   optionally `GEMINI_MODEL=gemini-2.5-flash`.
4. Deploy. This is a background worker using Telegram polling, so it does not
   require a public domain or a `PORT` variable.

## Notes & possible extensions

- **Memory**: conversation history is kept in memory per chat (last 10
  turns) and resets if the process restarts, or on `/reset`. For persistence
  across restarts, swap `chat_histories` for a small database (SQLite/Redis).
- **Preferences**: `/settings` and `/language` apply to the current process;
  persist `chat_preferences` in a database if they must survive restarts.
- **Rate limits**: the bot permits up to 8 Gemini requests per chat each
  minute, protecting the API and avoiding accidental request bursts.
- **Group chats**: by default Telegram only sends bots messages that mention
  them or reply to them in groups, unless privacy mode is disabled via
  BotFather (`/setprivacy`).
- **Deployment**: for 24/7 uptime, run this on a small VPS, Docker container,
  or serverless platform, or switch `run_polling()` to a webhook setup for
  platforms that require it.
- **Extra ideas**: add `/image` (Gemini can describe images sent to the bot),
  voice message transcription, or a `/language` command to set a default
  translation target per user.
