import io
import itertools
import math
import struct
import unittest
import wave
import zipfile

from PIL import Image

from converter import AUDIO, IMAGES, PROGRAMS, VIDEO, ConversionError, convert


def tone():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        file.writeframes(
            b"".join(
                struct.pack("<h", round(math.sin(i * 0.17) * 16000))
                for i in range(8000)
            )
        )
    return buffer.getvalue()


def picture(fmt="PNG", **options):
    data = io.BytesIO()
    Image.new("RGB", (120, 120), "orange").save(data, format=fmt, **options)
    return data.getvalue()


class ConversionTests(unittest.TestCase):
    @unittest.skipUnless(PROGRAMS["media"], "FFmpeg absent")
    def test_audio(self):
        ogg = convert(tone(), "wav", "voice")[1]
        self.assertTrue(ogg.startswith(b"OggS"))
        self.assertIn(b"OpusHead", ogg)
        mp3 = convert(ogg, "ogg", "mp3")[1]
        self.assertTrue(mp3.startswith(b"ID3"))
        self.assertIn(b"OpusHead", convert(mp3, "mp3", "voice")[1])
        for dest in AUDIO:
            with self.subTest(dest=dest):
                original, src = (ogg, "ogg") if dest == "mp3" else (mp3, "mp3")
                converted = convert(original, src, dest)[1]
                self.assertIn(b"OpusHead", convert(converted, dest, "voice")[1])

    @unittest.skipUnless(PROGRAMS["media"], "FFmpeg absent")
    def test_video(self):
        gif = picture(
            "GIF",
            save_all=True,
            append_images=[Image.new("RGB", (120, 120), "blue")],
            duration=300,
        )
        mp4 = convert(gif, "gif", "mp4")[1]
        self.assertIn(b"ftyp", mp4)
        for target in VIDEO[1:]:
            with self.subTest(target=target):
                self.assertGreater(len(convert(mp4, "mp4", target)[1]), 100)

    @unittest.skipUnless(PROGRAMS["media"], "FFmpeg absent")
    def test_subtitles(self):
        srt = "1\n00:00:01,000 --> 00:00:03,000\nСалют!\n".encode()
        vtt = convert(srt, "srt", "vtt")[1]
        self.assertIn(b"WEBVTT", vtt)
        self.assertIn("Салют!", convert(vtt, "vtt", "ass")[1].decode())

    @unittest.skipUnless(PROGRAMS["book"], "Calibre absent")
    def test_books_all_six_directions(self):
        text = ("Проверка текста. Conversion test. " * 60).encode()
        epub = convert(text, "txt", "epub")[1]
        files = {"epub": epub}
        for dest in ("azw3", "mobi"):
            files[dest] = convert(epub, "epub", dest)[1]
        for src, dst in itertools.permutations(files, 2):
            with self.subTest(src=src, dst=dst):
                result = (
                    files[dst] if src == "epub" else convert(files[src], src, dst)[1]
                )
                if dst == "epub":
                    self.assertTrue(zipfile.is_zipfile(io.BytesIO(result)))
                else:
                    self.assertEqual(result[60:68], b"BOOKMOBI")
                self.assertIn(
                    "Проверка", convert(result, dst, "txt")[1].decode("utf-8")
                )

    @unittest.skipUnless(PROGRAMS["office"], "LibreOffice absent")
    def test_office(self):
        txt = "Привет! Sample document".encode("utf-8-sig")
        docx = convert(txt, "txt", "docx")[1]
        pdf = convert(docx, "docx", "pdf")[1]
        self.assertIn("Привет", convert(pdf, "pdf", "txt")[1].decode())
        xlsx = convert(b"item,quantity\nTea,15\n", "csv", "xlsx")[1]
        self.assertIn(b"Tea", convert(xlsx, "xlsx", "csv")[1])

    def test_images(self):
        for dst in IMAGES:
            if dst == "png":
                continue
            with self.subTest(dst=dst):
                blob = convert(picture(), "png", dst)[1]
                png = convert(blob, dst, "png")[1]
                self.assertTrue(png.startswith(b"\x89PNG"))

    def test_pdf_pages(self):
        pdf = picture(
            "PDF", save_all=True, append_images=[Image.new("RGB", (100, 100), "white")]
        )
        ext, data = convert(pdf, "pdf", "jpg")
        self.assertEqual(ext, "zip")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(z.namelist(), ["page-001.jpg", "page-002.jpg"])
        with self.assertRaises(ConversionError):
            convert(pdf, "pdf", "txt")

    def test_invalid(self):
        with self.assertRaises(ConversionError):
            convert(b"abc", "mp3", "../ogg")
        with self.assertRaises(ConversionError):
            convert(b"", "jpg", "png")
