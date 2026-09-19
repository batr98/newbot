"""
Gemini-powered Telegram bot
============================

Features:
  /start        - welcome message
  /help         - list of commands
  /translate    - translate text to a target language
                  usage: /translate <language> <text>
                  or reply to a message with: /translate <language>
  /summarize    - summarize a long text
                  usage: /summarize <text>  (or reply to a message)
  /ask          - ask Gemini a one-off question (no memory used/kept)
  /reset        - clear this chat's conversation memory
  Plain text    - any normal message (not a command) is sent to Gemini
                  as an ongoing chat, remembering the last few turns per chat.

Requirements:
  pip install -r requirements.txt

Environment variables (put them in a .env file, see .env.example):
  TELEGRAM_BOT_TOKEN  - token from @BotFather
  GEMINI_API_KEY      - API key from https://aistudio.google.com/apikey
  GEMINI_MODEL        - optional, defaults to "gemini-3.8-flash"
"""

import asyncio
import logging
import os
import re
import time
from collections import defaultdict, deque

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from google import genai

# --------------------------------------------------------------------------
# Setup
# --------------------------------------------------------------------------

load_dotenv()

TELEGRAM_BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip() or None
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip() or None
GEMINI_MODEL = (os.getenv("GEMINI_MODEL", "gemini-3.8-flash") or "").strip()

# Defensively handle misconfigured environments where the platform (or a copy/paste
# mistake) sets the variable's value to the literal string "GEMINI_MODEL=<value>"
# instead of just "<value>". Without this, the model name sent to the Gemini API
# becomes malformed (e.g. "GEMINI_MODEL=gemini-3.8-flash"), producing a broken
# request URL and a 401 UNAUTHENTICATED error.
if "=" in GEMINI_MODEL and GEMINI_MODEL.split("=", 1)[0].strip().upper() == "GEMINI_MODEL":
    GEMINI_MODEL = GEMINI_MODEL.split("=", 1)[1].strip()

if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN is not set. Check your .env file.")
if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY is not set. Check your .env file.")

# The Gemini API expects the model resource name in the form "models/<model-id>".
GEMINI_MODEL_ID = GEMINI_MODEL if GEMINI_MODEL.startswith("models/") else f"models/{GEMINI_MODEL}"

client = genai.Client(api_key=GEMINI_API_KEY)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

MAX_TELEGRAM_MESSAGE = 4000  # Telegram's real limit is 4096; leave a margin
MAX_HISTORY_TURNS = 10  # how many past user/model turn-pairs to keep per chat
RATE_LIMIT_REQUESTS = 8
RATE_LIMIT_WINDOW_SECONDS = 60

# chat_id -> deque of {"role": "user"|"model", "parts": [text]}
chat_histories: dict[int, deque] = defaultdict(lambda: deque(maxlen=MAX_HISTORY_TURNS * 2))
request_times: dict[int, deque] = defaultdict(deque)
chat_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
chat_preferences: dict[int, dict[str, str | bool]] = defaultdict(
    lambda: {"language": "the language used by the user", "concise": False}
)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def assistant_instruction(chat_id: int) -> str:
    """Build a small, user-controlled instruction for ordinary chat replies."""
    preference = chat_preferences[chat_id]
    brevity = "Keep answers concise unless the user asks for detail." if preference["concise"] else ""
    return (
        "You are a helpful Telegram assistant. Reply in "
        f"{preference['language']}. {brevity} Do not claim to have performed actions you did not perform."
    )


def request_allowed(chat_id: int) -> bool:
    """Allow a bounded number of Gemini calls per chat in a rolling window."""
    now = time.monotonic()
    timestamps = request_times[chat_id]
    while timestamps and now - timestamps[0] >= RATE_LIMIT_WINDOW_SECONDS:
        timestamps.popleft()
    if len(timestamps) >= RATE_LIMIT_REQUESTS:
        return False
    timestamps.append(now)
    return True


async def call_gemini(chat_id: int, prompt: str, *, use_preferences: bool = True) -> str:
    """Send a single one-off prompt to Gemini and return the text response."""
    try:
        if not request_allowed(chat_id):
            return "Too many requests. Please wait a minute and try again."
        kwargs = {
            "model": GEMINI_MODEL_ID,
            "contents": prompt,
        }
        if use_preferences:
            kwargs["config"] = {"system_instruction": assistant_instruction(chat_id)}
        response = await client.aio.models.generate_content(**kwargs)
        text = (response.text or "").strip()
        return text if text else "I didn't get a response from Gemini for that."
    except Exception as exc:  # noqa: BLE001
        logger.exception("Gemini API error")
        return "Sorry, I couldn't reach the AI service. Please try again shortly."


async def call_gemini_with_history(chat_id: int, message: str) -> str:
    """Send a message to Gemini using this chat's rolling history for context."""
    async with chat_locks[chat_id]:
        if not request_allowed(chat_id):
            return "Too many requests. Please wait a minute and try again."
        try:
            chat = client.aio.chats.create(
                model=GEMINI_MODEL_ID,
                history=list(chat_histories[chat_id]),
                config={"system_instruction": assistant_instruction(chat_id)},
            )
            response = await chat.send_message(message)
            text = (response.text or "").strip()
            if not text:
                text = "I didn't get a response from Gemini for that."

            chat_histories[chat_id].append({"role": "user", "parts": [{"text": message}]})
            chat_histories[chat_id].append({"role": "model", "parts": [{"text": text}]})
            return text
        except Exception as exc:  # noqa: BLE001
            logger.exception("Gemini API error")
            return "Sorry, I couldn't reach the AI service. Please try again shortly."


def chunk_text(text: str, limit: int = MAX_TELEGRAM_MESSAGE):
    """Split long text into Telegram-safe chunks."""
    for i in range(0, len(text), limit):
        yield text[i : i + limit]


async def send_long_message(update: Update, text: str):
    for chunk in chunk_text(text):
        await update.message.reply_text(chunk)


def get_target_text(update: Update, args_text: str):
    """
    Resolve the text to operate on:
    - If the command has arguments, use those.
    - Otherwise, if the command is a reply to another message, use that message's text.
    """
    if args_text.strip():
        return args_text.strip()
    if update.message.reply_to_message and update.message.reply_to_message.text:
        return update.message.reply_to_message.text.strip()
    return None


def parse_translation_arguments(raw_args: str) -> tuple[str, str]:
    """Accept both standard and friendly `/translate` command formats."""
    raw_args = raw_args.strip()
    bracketed = re.fullmatch(r"<\s*([^<>]+?)\s*>\s*<\s*(.*?)\s*>", raw_args, re.DOTALL)
    if bracketed:
        language, text = bracketed.groups()
        return language.strip(), text.strip().strip('"“”')

    # Also accept: /translate Hello world to German
    natural_order = re.fullmatch(r"(.+?)\s+(?:to|into)\s+([\w -]+)", raw_args, re.IGNORECASE | re.DOTALL)
    if natural_order:
        text, language = natural_order.groups()
        return language.strip(), text.strip().rstrip("\\ ").strip('"“”')

    parts = raw_args.split(maxsplit=1)
    language = parts[0].strip("<>") if parts else ""
    text = parts[1].strip().strip('"“”') if len(parts) > 1 else ""
    return language, text


# --------------------------------------------------------------------------
# Command handlers
# --------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Hi! I'm a Gemini-powered assistant bot.\n\n"
        "I can translate text, summarize it, answer questions, or just chat.\n"
        "Send /help to see everything I can do."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Here's what I can do:\n\n"
        "/translate <language> <text> - translate text\n"
        "   e.g. /translate German Hello\n"
        "   or: /translate <German><Hello>\n"
        "   or: /translate Hello to German\n"
        "   (or reply to a message with /translate <language>)\n\n"
        "/summarize <text> - summarize a long text\n"
        "   (or reply to a message with /summarize)\n\n"
        "/ask <question> - one-off question, no memory used\n\n"
        "/reset - clear this chat's conversation memory\n\n"
        "/settings - choose reply language and length\n"
        "/language <language> - set the reply language\n\n"
        "You can also just send me a normal message and I'll reply "
        "using Gemini, remembering our recent conversation."
    )


def settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Русский", callback_data="lang:Russian"),
                InlineKeyboardButton("Қазақша", callback_data="lang:Kazakh"),
                InlineKeyboardButton("English", callback_data="lang:English"),
            ],
            [
                InlineKeyboardButton("Short replies", callback_data="length:short"),
                InlineKeyboardButton("Detailed replies", callback_data="length:full"),
            ],
        ]
    )


async def settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Choose how I should answer in this chat:", reply_markup=settings_keyboard()
    )


async def settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    kind, value = query.data.split(":", maxsplit=1)
    if kind == "lang":
        chat_preferences[chat_id]["language"] = value
        message = f"Reply language set to {value}."
    else:
        chat_preferences[chat_id]["concise"] = value == "short"
        message = "I will keep replies short." if value == "short" else "I can give detailed replies."
    await query.edit_message_text(message, reply_markup=settings_keyboard())


async def language(update: Update, context: ContextTypes.DEFAULT_TYPE):
    selected_language = " ".join(context.args).strip()
    if not selected_language:
        await update.message.reply_text("Usage: /language <language>")
        return
    chat_preferences[update.effective_chat.id]["language"] = selected_language
    await update.message.reply_text(f"Reply language set to {selected_language}.")


async def translate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw_args = " ".join(context.args) if context.args else ""

    if not raw_args.strip():
        await update.message.reply_text(
            "Usage: /translate <language> <text>\n"
            "Example: /translate French Where is the train station?\n\n"
            "You can also reply to a message with just: /translate <language>"
        )
        return

    target_language, remaining_text = parse_translation_arguments(raw_args)

    text_to_translate = get_target_text(update, remaining_text)
    if not text_to_translate:
        await update.message.reply_text(
            "I need some text to translate. Either include it after the "
            "language, or reply to a message with /translate <language>."
        )
        return

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)

    prompt = (
        f"Translate the following text into {target_language}. "
        "Reply with ONLY the translation, no explanations, no quotes:\n\n"
        f"{text_to_translate}"
    )
    result = await call_gemini(update.effective_chat.id, prompt, use_preferences=False)
    await send_long_message(update, result)


async def summarize(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw_args = " ".join(context.args) if context.args else ""
    text_to_summarize = get_target_text(update, raw_args)

    if not text_to_summarize:
        await update.message.reply_text(
            "Usage: /summarize <text>\n"
            "Or reply to a message with /summarize to summarize it."
        )
        return

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)

    prompt = (
        "Summarize the following text clearly and concisely, "
        "using a few bullet points if helpful:\n\n"
        f"{text_to_summarize}"
    )
    result = await call_gemini(update.effective_chat.id, prompt)
    await send_long_message(update, result)


async def ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    question = " ".join(context.args) if context.args else ""
    question = get_target_text(update, question)

    if not question:
        await update.message.reply_text("Usage: /ask <your question>")
        return

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
    result = await call_gemini(update.effective_chat.id, question)
    await send_long_message(update, result)


async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_histories.pop(update.effective_chat.id, None)
    await update.message.reply_text("Conversation memory cleared for this chat.")


async def handle_plain_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Treat any non-command message as part of an ongoing chat with Gemini."""
    text = update.message.text
    if not text:
        return

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
    result = await call_gemini_with_history(update.effective_chat.id, text)
    await send_long_message(update, result)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Update %s caused error %s", update, context.error)


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main():
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("translate", translate))
    app.add_handler(CommandHandler("summarize", summarize))
    app.add_handler(CommandHandler("ask", ask))
    app.add_handler(CommandHandler("reset", reset))
    app.add_handler(CommandHandler("settings", settings))
    app.add_handler(CommandHandler("language", language))
    app.add_handler(CallbackQueryHandler(settings_callback, pattern=r"^(lang|length):"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_plain_text))
    app.add_error_handler(error_handler)

    logger.info("Bot is starting (polling mode)...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
