"""Optional HTTPS entry point for hosts that scale to zero."""

import asyncio
import logging
import os
import re
import secrets
import sys
from collections import OrderedDict

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from telegram import Bot, Update
from telegram.error import TelegramError

from bot import COMMANDS, handle, token

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
recent = OrderedDict()
log = logging.getLogger(__name__)


def webhook_secret():
    # Render generates Base64. Telegram accepts only the URL-safe alphabet.
    return (
        os.getenv("WEBHOOK_SECRET", "").rstrip("=").replace("/", "_").replace("+", "-")
    )


@app.get("/")
async def health():
    return {"service": "AnyConverter", "status": "ok"}


@app.post("/telegram")
async def telegram(request: Request, background: BackgroundTasks):
    secret = webhook_secret()
    incoming = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", secret) or not secrets.compare_digest(
        secret.encode(), incoming.encode()
    ):
        raise HTTPException(403)
    data = await request.json()
    update_id = data["update_id"]
    if update_id in recent:
        return {"ok": True}
    recent[update_id] = None
    if len(recent) > 512:
        recent.popitem(last=False)
    if os.getenv("RENDER_EXTERNAL_URL"):
        # Render stays up between requests. Acknowledge before slow conversions.
        background.add_task(dispatch, data)
    elif not await dispatch(data):
        raise HTTPException(503)
    return {"ok": True}


async def dispatch(data):
    try:
        async with Bot(token()) as bot:
            await handle(Update.de_json(data, bot))
    except TelegramError as exc:
        recent.pop(data["update_id"], None)
        log.warning("Webhook failed (%s)", type(exc).__name__)
        return False
    return True


async def register():
    load_dotenv()
    url = (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL", "")).rstrip("/")
    secret = webhook_secret()
    if not url.startswith("https://") or not re.fullmatch(
        r"[A-Za-z0-9_-]{32,256}", secret
    ):
        raise SystemExit("Проверьте WEBHOOK_URL и WEBHOOK_SECRET.")
    async with Bot(token()) as bot:
        await bot.set_my_commands(COMMANDS)
        await bot.set_webhook(
            url + "/telegram",
            secret_token=secret,
            max_connections=1,
            allowed_updates=["message", "callback_query"],
        )
        info = await bot.get_webhook_info()
        if info.url != url + "/telegram":
            raise SystemExit("Telegram не подтвердил адрес.")
        print("Адрес зарегистрирован. Отправьте боту /id.")


if __name__ == "__main__":
    try:
        asyncio.run(register())
    except TelegramError as exc:
        raise SystemExit(
            f"Ошибка регистрации в Telegram ({type(exc).__name__}). Проверьте BOT_TOKEN и адрес."
        ) from None
    if "--serve" in sys.argv:
        import uvicorn

        uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
