import io
import os
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image
from telegram import Bot, Update
from telegram.error import BadRequest, NetworkError
from test_converter import tone

import app
import bot
from converter import PROGRAMS, convert

USER = {"id": 22, "first_name": "Дима", "is_bot": False}
CHAT = {"id": 22, "type": "private"}
BASE = {
    "date": int(datetime.now(UTC).timestamp()),
    "chat": CHAT,
    "from": USER,
    "message_id": 1,
}
FILE = {"file_id": "abc", "file_unique_id": "file", "file_size": 123}
PHOTO = {**BASE, "photo": [{**FILE, "width": 120, "height": 120}]}


class ChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tg = AsyncMock(spec=Bot)
        self.tg.send_message.return_value.message_id = 10
        patcher = patch.dict(os.environ, {"ALLOWED_USER_IDS": "22"})
        patcher.start()
        self.addCleanup(patcher.stop)
        bot.menus.clear()
        app.recent.clear()

    async def send(self, **kwargs):
        update = Update.de_json({"update_id": 100, **kwargs}, self.tg)
        await bot.handle(update)

    async def test_buttons_and_cold_start(self):
        await self.send(message=PHOTO)
        keyboard = self.tg.send_message.call_args.kwargs["reply_markup"]
        self.assertIn("to:webp", str(keyboard))
        self.tg.get_file.assert_not_called()
        bot.menus.clear()
        data = io.BytesIO()
        Image.new("RGB", (120, 120)).save(data, "JPEG")
        remote = self.tg.get_file.return_value
        remote.file_size = 1024
        remote.download_as_bytearray.return_value = bytearray(data.getvalue())
        menu = {**BASE, "message_id": 10, "reply_to_message": PHOTO}
        await self.send(
            callback_query={
                "id": "click",
                "chat_instance": "abc",
                "from": USER,
                "data": "to:webp",
                "message": menu,
            }
        )
        self.tg.answer_callback_query.assert_called_once()
        self.tg.send_document.assert_called_once()
        self.assertEqual(
            self.tg.send_document.call_args.kwargs["document"][8:12], b"WEBP"
        )

    async def test_expired_button_still_converts(self):
        self.tg.answer_callback_query.side_effect = BadRequest("Query is too old")
        with self.assertLogs("bot", "WARNING"):
            await self.test_buttons_and_cold_start()

    async def test_expired_menu_replies_in_chat(self):
        self.tg.answer_callback_query.side_effect = BadRequest("Query is too old")
        with self.assertLogs("bot", "WARNING"):
            await self.send(
                callback_query={
                    "id": "old",
                    "chat_instance": "abc",
                    "from": USER,
                    "data": "to:webp",
                    "message": BASE,
                }
            )
        self.assertIn("оригинал", self.tg.send_message.call_args.kwargs["text"])

    @unittest.skipUnless(PROGRAMS["media"], "FFmpeg absent")
    async def test_voice(self):
        file = {**FILE, "file_name": "hello.wav", "mime_type": "audio/wav"}
        remote = self.tg.get_file.return_value
        remote.file_size = 1024
        remote.download_as_bytearray.return_value = bytearray(tone())
        await self.send(message={**BASE, "document": file, "caption": "голосовое"})
        self.tg.send_voice.assert_called_once()
        self.assertIn(b"OpusHead", self.tg.send_voice.call_args.kwargs["voice"])
        self.tg.send_document.assert_not_called()

    @unittest.skipUnless(PROGRAMS["media"], "FFmpeg absent")
    async def test_mp3_m4a_delivery_modes(self):
        remote = self.tg.get_file.return_value
        remote.file_size = 16044
        remote.download_as_bytearray.return_value = bytearray(tone())
        file = {**FILE, "file_name": "test.wav"}
        source = {**BASE, "document": file}
        await self.send(message=source)
        menu = self.tg.send_message.call_args.kwargs["reply_markup"]
        buttons = {
            button.callback_data for row in menu.inline_keyboard for button in row
        }
        self.assertIn("🎵 MP3", str(menu))
        for ext in ("mp3", "m4a"):
            for kind in ("to", "file"):
                with self.subTest(ext=ext, kind=kind):
                    self.tg.send_audio.reset_mock()
                    self.tg.send_voice.reset_mock()
                    self.tg.send_document.reset_mock()
                    data = f"{kind}:{ext}"
                    self.assertIn(data, buttons)
                    await self.send(
                        callback_query={
                            "id": "click",
                            "chat_instance": "abc",
                            "from": USER,
                            "data": data,
                            "message": {
                                **BASE,
                                "message_id": 10,
                                "reply_to_message": source,
                            },
                        }
                    )
                    field = "audio" if ext == "mp3" else "voice"
                    if kind == "file":
                        field = "document"
                    delivery = getattr(self.tg, "send_" + field)
                    delivery.assert_awaited_once()
                    self.assertEqual(
                        self.tg.send_audio.await_count
                        + self.tg.send_voice.await_count
                        + self.tg.send_document.await_count,
                        1,
                    )
                    params = delivery.call_args.kwargs
                    self.assertEqual(params["filename"], "test." + ext)
                    if field == "audio":
                        self.assertEqual(params["title"], "test")
                    audio = params[field]
                    self.assertIn(b"ID3" if ext == "mp3" else b"ftyp", audio[:16])

    @unittest.skipUnless(PROGRAMS["media"], "FFmpeg absent")
    async def test_reply_mp3_to_voice(self):
        ogg = convert(tone(), "wav", "voice")[1]
        remote = self.tg.get_file.return_value
        remote.file_size = len(ogg)
        remote.download_as_bytearray.return_value = bytearray(ogg)
        original = {**BASE, "voice": {**FILE, "duration": 1, "mime_type": "audio/ogg"}}
        await self.send(
            message={
                **BASE,
                "message_id": 2,
                "text": "mp3",
                "reply_to_message": original,
            }
        )
        self.tg.send_audio.assert_awaited_once()
        params = self.tg.send_audio.call_args.kwargs
        self.assertEqual(params["filename"], "voice.mp3")
        self.assertTrue(params["audio"].startswith(b"ID3"))
        self.tg.send_voice.assert_not_called()
        self.tg.send_document.assert_not_called()

    async def test_private(self):
        with patch.dict(os.environ, {"ALLOWED_USER_IDS": ""}):
            await self.send(message=PHOTO)
            self.assertIn("22", self.tg.send_message.call_args.kwargs["text"])
            self.tg.get_file.assert_not_called()
        await self.send(
            message={
                **BASE,
                "document": {**FILE, "file_name": "1.mp3", "file_size": 30000000},
            }
        )
        self.assertIn("20", self.tg.send_message.call_args.kwargs["text"])

    async def test_render_registration(self):
        url = "https://example.onrender.com"
        env = {
            "BOT_TOKEN": "100:fixture",
            "WEBHOOK_URL": "",
            "RENDER_EXTERNAL_URL": url,
            "WEBHOOK_SECRET": "a" * 40 + "+/=",
        }
        with (
            patch.dict(os.environ, env),
            patch.object(app, "Bot") as cls,
            patch.object(app, "load_dotenv"),
        ):
            cls.return_value.__aenter__.return_value = self.tg
            self.tg.get_webhook_info.return_value.url = url + "/telegram"
            await app.register()
            self.tg.set_webhook.assert_awaited_once_with(
                url + "/telegram",
                secret_token="a" * 40 + "-_",
                max_connections=1,
                allowed_updates=["message", "callback_query"],
            )

    async def test_render_recovers_and_reuses_connection(self):
        env = {
            "WEBHOOK_URL": "https://relay.example",
            "WEBHOOK_SECRET": "a" * 40,
            "BOT_TOKEN": "100:fixture",
        }

        async def serve():
            self.assertIs(app.app.state.telegram_bot, self.tg)
            await app.dispatch(
                {"update_id": 125, "message": {**BASE, "text": "/start"}}
            )

        with (
            patch.dict(os.environ, env),
            patch.object(app, "Bot") as cls,
            patch.object(app.asyncio, "sleep", new_callable=AsyncMock) as sleep,
            patch("uvicorn.Server.serve", side_effect=serve),
        ):
            cls.return_value.__aenter__.return_value = self.tg
            self.tg.get_webhook_info.return_value.url = "https://relay.example/telegram"
            self.tg.set_webhook.side_effect = [NetworkError("temporary"), True]
            await app.register(serve=True)
            sleep.assert_awaited_once_with(1)
            self.assertEqual(cls.call_count, 2)
            self.assertEqual(cls.return_value.__aexit__.await_count, 2)
            self.tg.send_message.assert_awaited_once()
            self.assertFalse(hasattr(app.app.state, "telegram_bot"))

    async def test_render_webhook(self):
        with patch.dict(
            os.environ, {"RENDER_EXTERNAL_URL": "https://example.onrender.com"}
        ):
            await self.test_webhook()

    async def test_webhook(self):
        secret = "x" * 40
        data = {"update_id": 123, "message": {**BASE, "text": "/start"}}
        with (
            patch.dict(
                os.environ, {"BOT_TOKEN": "100:fixture", "WEBHOOK_SECRET": secret}
            ),
            patch.object(app, "Bot") as cls,
        ):
            cls.return_value.__aenter__.return_value = self.tg
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app.app), base_url="https://test"
            ) as http:
                forbidden = await http.post("/telegram", json=data)
                self.assertEqual(forbidden.status_code, 403)
                for _ in range(2):
                    result = await http.post(
                        "/telegram",
                        json=data,
                        headers={"X-Telegram-Bot-Api-Secret-Token": secret},
                    )
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json(), {"ok": True, "update_id": 123})
            self.tg.send_message.assert_called_once()
