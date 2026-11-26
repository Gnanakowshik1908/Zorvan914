import hmac
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import pyotp
from fastapi import FastAPI, Header, HTTPException, Request, Response
from pymongo import AsyncMongoClient
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    TypeHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
WEBHOOK_URL = os.environ["RENDER_EXTERNAL_URL"].strip()
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"].strip()
TOTP_SECRET = os.environ["TOTP_SECRET"].strip()
MONGODB_URI = os.environ["MONGODB_URI"].strip()

SESSION_DURATION = 3600
EXTEND_COOLDOWN = 300
totp = pyotp.TOTP(TOTP_SECRET)

mongo_client = AsyncMongoClient(MONGODB_URI)
sessions_col = mongo_client["zorvan_bot"]["sessions"]

ptb = Application.builder().token(BOT_TOKEN).updater(None).build()

async def auth_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return

    now = datetime.now(timezone.utc)
    session = await sessions_col.find_one({"_id": user.id})
    is_authenticated = (
        session is not None
        and session["expires_at"].replace(tzinfo=timezone.utc) > now
    )

    if is_authenticated:
        if session.get("awaiting_extend") and update.message and update.message.text:
            text = update.message.text.strip()
            if text == "/cancel":
                await sessions_col.update_one(
                    {"_id": user.id},
                    {"$set": {"awaiting_extend": False}},
                )
                await update.message.reply_text("Session extension cancelled.")
                raise ApplicationHandlerStop

            if text.isdigit() and len(text) == 6 and totp.verify(text, valid_window=1):
                current_expiry = session["expires_at"].replace(tzinfo=timezone.utc)
                new_expiry = current_expiry + timedelta(seconds=SESSION_DURATION)
                await sessions_col.update_one(
                    {"_id": user.id},
                    {
                        "$set": {
                            "expires_at": new_expiry,
                            "last_auth_at": now,
                            "awaiting_extend": False,
                        }
                    },
                )
                remaining_mins = int((new_expiry - now).total_seconds() // 60)
                await update.message.reply_text(
                    f"Session extended by 1 hour. Total time remaining: {remaining_mins} minutes."
                )
                raise ApplicationHandlerStop

            await update.message.reply_text(
                "Invalid code. Please enter a valid 6-digit Google Authenticator code or send /cancel."
            )
            raise ApplicationHandlerStop
        return

    if update.message and update.message.text:
        code = update.message.text.strip()
        if code.isdigit() and len(code) == 6 and totp.verify(code, valid_window=1):
            expires_at = now + timedelta(seconds=SESSION_DURATION)
            await sessions_col.update_one(
                {"_id": user.id},
                {
                    "$set": {
                        "expires_at": expires_at,
                        "last_auth_at": now,
                        "awaiting_extend": False,
                    }
                },
                upsert=True,
            )
            await update.message.reply_text("Authenticated! You have access for 60 minutes.")
            raise ApplicationHandlerStop

    if update.callback_query:
        await update.callback_query.answer(
            "Session expired. Send the 6-digit Google Authenticator code.",
            show_alert=True,
        )
        raise ApplicationHandlerStop

    if update.effective_message:
        await update.effective_message.reply_text(
            "Access restricted. Please enter the 6-digit code from Google Authenticator."
        )

    raise ApplicationHandlerStop

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [
            InlineKeyboardButton("Option 1", callback_data="opt_1"),
            InlineKeyboardButton("Option 2", callback_data="opt_2"),
        ],
        [InlineKeyboardButton("Extend Session (+1 hr)", callback_data="extend_session")],
        [InlineKeyboardButton("Help", callback_data="help")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text("Choose an option:", reply_markup=reply_markup)

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Available commands:\n/start - Show menu\n/help - Show this message")

async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.data == "extend_session":
        user = update.effective_user
        now = datetime.now(timezone.utc)
        session = await sessions_col.find_one({"_id": user.id})
        last_auth = session.get("last_auth_at") if session else None
        elapsed = (
            (now - last_auth.replace(tzinfo=timezone.utc)).total_seconds()
            if last_auth
            else EXTEND_COOLDOWN
        )

        if elapsed < EXTEND_COOLDOWN:
            wait_secs = int(EXTEND_COOLDOWN - elapsed)
            mins, secs = divmod(wait_secs, 60)
            await query.edit_message_text(
                f"You can extend your session again in {mins}m {secs}s."
            )
        else:
            await sessions_col.update_one(
                {"_id": user.id},
                {"$set": {"awaiting_extend": True}},
            )
            await query.edit_message_text(
                "Please enter the 6-digit Google Authenticator code to add 1 hour (or send /cancel)."
            )
    elif query.data == "opt_1":
        await query.edit_message_text("You clicked Option 1.")
    elif query.data == "opt_2":
        await query.edit_message_text("You clicked Option 2.")
    elif query.data == "help":
        await query.edit_message_text("Send any text message and I will echo it back.")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_text = update.message.text
    await update.message.reply_text(f"You said: {user_text}")

ptb.add_handler(TypeHandler(Update, auth_gate), group=-1)
ptb.add_handler(CommandHandler("start", start))
ptb.add_handler(CommandHandler("help", help_command))
ptb.add_handler(CallbackQueryHandler(handle_button))
ptb.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

@asynccontextmanager
async def lifespan(_: FastAPI):
    await sessions_col.create_index("expires_at", expireAfterSeconds=0)
    await ptb.bot.set_webhook(
        url=f"{WEBHOOK_URL}/webhook",
        secret_token=WEBHOOK_SECRET,
    )
    async with ptb:
        await ptb.start()
        yield
        await ptb.stop()
    await mongo_client.close()

app = FastAPI(lifespan=lifespan)

@app.post("/webhook")
async def process_update(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        x_telegram_bot_api_secret_token, WEBHOOK_SECRET
    ):
        raise HTTPException(status_code=403, detail="Forbidden")

    req = await request.json()
    update = Update.de_json(req, ptb.bot)
    await ptb.process_update(update)
    return Response(status_code=200)

@app.get("/")
async def health():
    return {"status": "ok"}
                   
