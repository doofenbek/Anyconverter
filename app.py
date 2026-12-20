"""Optional HTTPS entry point for hosts that scale to zero."""

import asyncio
import logging
import os
import re
import secrets
import sys
import time
from collections import OrderedDict
from contextlib import AsyncExitStack, nullcontext

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from telegram import Bot, Update
from telegram.error import BadRequest, NetworkError, TelegramError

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
    receipt = {"ok": True, "update_id": update_id}
    if update_id in recent:
        return receipt
    sent = data.get("message", {}).get("date")
    if isinstance(sent, int) and time.time() - sent >= 10:
        log.warning("Delayed Telegram message: %d seconds", time.time() - sent)
    recent[update_id] = None
    if len(recent) > 512:
        recent.popitem(last=False)
    if os.getenv("RENDER_EXTERNAL_URL"):
        # Confirm quick operations after handling. Long conversions continue on Render.
        task = asyncio.create_task(dispatch(data))
        done, _ = await asyncio.wait({task}, timeout=1)
        if not done:
            background.add_task(finish, task)
        elif not task.result():
            raise HTTPException(503)
    elif not await dispatch(data):
        raise HTTPException(503)
    return receipt


async def finish(task):
    await task


async def dispatch(data):
    try:
        # The standalone server keeps one Telegram connection pool until shutdown.
        shared = getattr(app.state, "telegram_bot", None)
        async with nullcontext(shared) if shared else Bot(token()) as bot:
            await handle(Update.de_json(data, bot))
    except TelegramError as exc:
        recent.pop(data["update_id"], None)
        log.warning("Webhook failed (%s)", type(exc).__name__)
        return False
    except Exception:
        recent.pop(data["update_id"], None)
        raise
    return True


async def register(*, serve=False):
    load_dotenv()
    url = (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL", "")).rstrip("/")
    secret = webhook_secret()
    if not url.startswith("https://") or not re.fullmatch(
        r"[A-Za-z0-9_-]{32,256}", secret
    ):
        raise SystemExit("Проверьте WEBHOOK_URL и WEBHOOK_SECRET.")
    async with AsyncExitStack() as stack:
        for attempt in range(4):
            try:
                bot = await stack.enter_async_context(Bot(token()))
                await configure(bot, url, secret)
                break
            except BadRequest:
                raise
            except NetworkError:
                await stack.aclose()
                if attempt == 3:
                    raise
                log.warning("Telegram network error during startup, retrying")
                await asyncio.sleep(2**attempt)

        if serve:
            import uvicorn

            config = uvicorn.Config(
                app, host="0.0.0.0", port=int(os.getenv("PORT", "8080"))
            )
            app.state.telegram_bot = bot
            try:
                await uvicorn.Server(config).serve()
            finally:
                del app.state.telegram_bot


async def configure(bot, url, secret):
    previous = await bot.get_webhook_info()
    print(
        "Telegram backlog:",
        previous.pending_update_count,
        "last delivery error at:",
        previous.last_error_date,
    )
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
    print(
        "Адрес зарегистрирован. Режим:",
        "relay" if os.getenv("WEBHOOK_URL") else "direct",
    )


if __name__ == "__main__":
    try:
        asyncio.run(register(serve="--serve" in sys.argv))
    except TelegramError as exc:
        raise SystemExit(
            f"Ошибка регистрации в Telegram ({type(exc).__name__}). Проверьте BOT_TOKEN и адрес."
        ) from None
