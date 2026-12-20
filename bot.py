"""Telegram UI shared by long polling and HTTPS webhooks."""

import asyncio
import logging
import mimetypes
import os
import re
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import TelegramError
from telegram.ext import Application, TypeHandler

from converter import (
    ALIASES,
    INVALID,
    MAX_INPUT,
    MIB,
    PROGRAMS,
    ROUTES,
    ConversionError,
)
from worker import process

log = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
COMMANDS = [
    ("start", "Как конвертировать файл"),
    ("formats", "Доступные форматы"),
    ("id", "Узнать свой Telegram ID"),
    ("privacy", "Что происходит с файлами"),
]
HELP = (
    "Пришлите файл, фото, видео или голосовое и выберите формат кнопкой.\n\n"
    "Можно сразу написать нужный формат в подписи или в ответ на файл. "
    "Например, mp3, png или «голосовое». MP3 придёт как музыка, M4A — как голосовое. "
    "Для скачивания выберите «MP3 файлом» или «M4A файлом».\n\n"
    "Чтобы сохранить исходное качество, отправляйте фото как файл. "
    "Лимиты — 20 МБ на входе и 50 МБ на выходе.\n/formats — что доступно."
)
PRIVACY = (
    "Бот получает файл из Telegram для выбранной конвертации и удаляет временную "
    "папку после обработки. В памяти могут временно оставаться идентификаторы файлов "
    "и их названия для работы кнопок. При включённой очереди Cloudflare через неё "
    "проходят данные сообщения и идентификатор файла. Сам файл скачивает сервер "
    "конвертации. Сообщения и результаты остаются в чате Telegram."
)
MIME = {
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "application/ogg": "ogg",
    "audio/x-wav": "wav",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "application/x-mobipocket-ebook": "mobi",
    "application/epub+zip": "epub",
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
}


def formats():
    rows = ["Форматы приёма"]
    for code, label in [
        ("book", "Книги"),
        ("office", "Документы"),
        ("image", "Изображения"),
        ("pdf", "PDF"),
        ("media", "Звук, видео и субтитры"),
    ]:
        inputs = [
            s.upper() for s, targets in ROUTES.items() if code in targets.values()
        ]
        if inputs:
            rows.append(label + "\n" + ", ".join(sorted(inputs)))
    rows.append(
        "Варианты результата зависят от файла. Пришлите его, чтобы увидеть список."
    )
    if PROGRAMS["media"]:
        rows.append(
            "🎵 MP3 открывается в музыкальном плеере. 🎙 M4A приходит голосовым. "
            "Оба формата можно получить и файлом. «Голосовое» отправляет запись "
            "в Opus, а OGG — файл Opus. Из видео можно извлечь звук."
        )
    if PROGRAMS["book"]:
        rows.append("EPUB, MOBI и AZW3 конвертируются друг в друга без DRM.")
    rows.append(
        "PDF → текст без OCR или страницы в JPG/PNG. Несколько страниц придут в ZIP."
    )
    return "\n\n".join(rows)


@dataclass(frozen=True)
class Upload:
    file_id: str
    size: int
    name: str
    src: str
    message_id: int


def upload(message):
    if not isinstance(message, Message):
        return None
    for obj, default in (
        (message.voice, "ogg"),
        (message.video_note, "mp4"),
        (message.animation, "mp4"),
        (message.audio, "mp3"),
        (message.video, "mp4"),
        (message.document, ""),
        (message.photo[-1] if message.photo else None, "jpg"),
    ):
        if obj:
            break
    else:
        return None
    name = getattr(obj, "file_name", None) or ""
    mime = (getattr(obj, "mime_type", None) or "").split(";")[0].lower()
    suffix = Path(name).suffix.lower().lstrip(".")
    ext = (
        suffix
        or MIME.get(mime)
        or default
        or (mimetypes.guess_extension(mime) or "").lstrip(".")
    )
    if message.voice:
        ext = MIME.get(mime, "ogg")
    clean = re.sub(r"[^\w .()-]", "_", Path(name).stem).strip(" .")[:80]
    return Upload(
        obj.file_id,
        obj.file_size or 0,
        clean or ("voice" if message.voice else "file"),
        ALIASES.get(ext, ext),
        message.message_id,
    )


AUDIO_CHOICES = {"mp3": "🎵 MP3", "m4a": "🎙 M4A"}


def label(dst, as_file=False):
    if dst == "voice":
        return "🎙 Голосовое"
    if dst in AUDIO_CHOICES:
        return f"{dst.upper()} файлом" if as_file else AUDIO_CHOICES[dst]
    return dst.upper()


def keyboard(src):
    targets = list(ROUTES[src])
    rows = []
    if "voice" in targets:
        targets.remove("voice")
        rows.append([InlineKeyboardButton(label("voice"), callback_data="to:voice")])
        choices = [ext for ext in AUDIO_CHOICES if ext in targets]
        if choices:
            for as_file in (False, True):
                prefix = "file:" if as_file else "to:"
                rows.append(
                    [
                        InlineKeyboardButton(
                            label(ext, as_file), callback_data=prefix + ext
                        )
                        for ext in choices
                    ]
                )
            targets = [ext for ext in targets if ext not in choices]
    for i in range(0, len(targets), 3):
        rows.append(
            [
                InlineKeyboardButton(label(t), callback_data="to:" + t)
                for t in targets[i : i + 3]
            ]
        )
    rows.append([InlineKeyboardButton("Закрыть", callback_data="close")])
    return InlineKeyboardMarkup(rows)


def authorized(user_id):
    access = os.getenv("ALLOWED_USER_IDS", "").strip()
    return access == "*" or str(user_id) in {x.strip() for x in access.split(",")}


# One conversion at a time avoids overlapping PDFium calls and limits peak RAM.
slot = asyncio.Lock()
active = set()
menus = OrderedDict()


async def change(message, text, markup=None):
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramError:
        await message.reply_text(text, reply_markup=markup)


async def acknowledge(query, text=None, *, alert=False):
    """A delayed callback may still request a valid conversion after its toast expires."""
    try:
        await query.answer(
            text=text, show_alert=alert, read_timeout=3, connect_timeout=3
        )
    except TelegramError as exc:
        log.warning("Callback acknowledgement unavailable (%s)", type(exc).__name__)
        if (
            text
            and isinstance(query.message, Message)
            and query.message.chat.type == "private"
        ):
            await query.message.reply_text(text)


async def deliver(message, file, dst, as_file=False):
    remote = await message.get_bot().get_file(file.file_id, read_timeout=45)
    if (remote.file_size or 0) > MAX_INPUT:
        raise ConversionError("Входной файл больше 20 МБ.")
    data = await remote.download_as_bytearray(read_timeout=80)
    ext, result = await process(data, file.src, dst)
    options = {
        "filename": f"{file.name}.{ext}",
        "reply_to_message_id": file.message_id,
        "allow_sending_without_reply": True,
        "write_timeout": 90,
        "read_timeout": 90,
    }
    if dst == "mp3" and not as_file:
        await message.reply_audio(result, title=file.name, **options)
    elif dst == "voice" or (dst == "m4a" and not as_file):
        await message.reply_voice(result, **options)
    else:
        await message.reply_document(
            result, disable_content_type_detection=True, **options
        )


async def handle(update, context=None):
    user, message, query = (
        update.effective_user,
        update.effective_message,
        update.callback_query,
    )
    if not user or not isinstance(message, Message) or message.chat.type != "private":
        if query:
            await acknowledge(query, "Откройте личный чат с ботом.")
        return
    uid = user.id
    as_file = False
    text = (message.text or "").strip().lower()
    cmd = text.split("@")[0]
    if not query and cmd == "/privacy":
        await message.reply_text(PRIVACY)
        return
    if not query and (cmd == "/id" or not authorized(uid)):
        info = f"Ваш Telegram ID — {uid}."
        if not authorized(uid):
            info += "\nДля конвертации владелец бота должен добавить этот ID в ALLOWED_USER_IDS."
        await message.reply_text(info)
        return
    if query:
        if not authorized(uid):
            await acknowledge(query, "Нет доступа.", alert=True)
            return
        key = (uid, message.message_id)
        if query.data == "close":
            await acknowledge(query)
            menus.pop(key, None)
            await change(message, "Меню закрыто. Можно отправить новый файл.")
            return
        file = menus.get(key) or upload(message.reply_to_message)
        action, _, dst = (query.data or "").partition(":")
        as_file = action == "file"
        if action not in {"to", "file"} or (as_file and dst not in AUDIO_CHOICES):
            await acknowledge(query, "Выберите формат из меню.")
            return
        if not file or dst not in ROUTES.get(file.src, {}):
            await acknowledge(
                query,
                "Пришлите оригинал ещё раз или укажите формат в подписи.",
                alert=True,
            )
            return
    else:
        if cmd in {"/start", "/help", "/formats"}:
            await message.reply_text(formats() if cmd == "/formats" else HELP)
            return
        file = upload(message)
        dst = (message.caption or "").strip().lower()
        if not file and text:
            file = upload(message.reply_to_message)
            dst = text
        if not file:
            await message.reply_text(HELP)
            return
        if file.src not in ROUTES:
            await message.reply_text(
                "Этот тип файла сейчас не поддерживается. Проверьте расширение и /formats."
            )
            return
        if file.size > MAX_INPUT:
            await message.reply_text("Файл больше 20 МБ. Пришлите файл поменьше.")
            return
        dst = dst.lstrip("./")
        if dst in {"mp3 файлом", "m4a файлом"}:
            as_file = True
            dst = dst.split()[0]
        dst = "voice" if dst == "голосовое" else ALIASES.get(dst, dst)
        if dst not in ROUTES[file.src]:
            size = f" · {file.size / MIB:.2f} МБ" if file.size else ""
            panel = await message.reply_text(
                f"{file.name}.{file.src}{size}\nВо что конвертировать?",
                reply_markup=keyboard(file.src),
                do_quote=True,
            )
            menus[uid, panel.message_id] = file
            if len(menus) > 256:
                menus.popitem(last=False)
            return
    if uid in active or len(active) >= 4:
        busy = "Сейчас идёт обработка. Попробуйте чуть позже."
        if query:
            await acknowledge(query, busy)
        else:
            await message.reply_text(busy)
        return
    active.add(uid)
    try:
        progress = f"{file.src.upper()} → {label(dst, as_file)}"
        status = ("В очереди · " if slot.locked() else "Конвертирую · ") + progress
        if query:
            await acknowledge(query)
            panel = message
            await change(panel, status)
        else:
            panel = await message.reply_text(status, do_quote=True)
        try:
            async with slot:
                await deliver(message, file, dst, as_file)
            result = "Готово · " + progress
        except ConversionError as exc:
            result = str(exc)
        except TelegramError:
            result = (
                "Telegram не смог передать файл. Проверьте размер и попробуйте ещё раз."
            )
        except Exception as exc:  # noqa: BLE001 - never send raw decoder errors to users
            log.error("Conversion failed (%s)", type(exc).__name__)
            result = INVALID
        await change(panel, result, keyboard(file.src))
        menus[uid, panel.message_id] = file
        if len(menus) > 256:
            menus.popitem(last=False)
    finally:
        active.discard(uid)


async def on_error(update, context):
    log.error("Telegram request failed (%s)", type(context.error).__name__)


async def ready(application):
    await application.bot.set_my_commands(COMMANDS)
    print("Бот запущен. Остановка — Ctrl+C.")


def token():
    value = os.getenv("BOT_TOKEN", "").strip()
    if ":" not in value:
        raise RuntimeError("Задайте BOT_TOKEN через переменную окружения или .env.")
    return value


if __name__ == "__main__":
    load_dotenv()
    app = (
        Application.builder()
        .token(token())
        .concurrent_updates(12)
        .post_init(ready)
        .build()
    )
    app.add_handler(TypeHandler(Update, handle))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=["message", "callback_query"])
