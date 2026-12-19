"""Conversion registry and engines. All paths are internal to one job."""

import os
import shutil
import signal
import subprocess
import tempfile
import zipfile
from pathlib import Path

import pillow_heif
import pypdfium2 as pdfium
from PIL import Image, ImageOps

pillow_heif.register_heif_opener()
MIB = 1024**2
MAX_INPUT = 20 * MIB
MAX_OUTPUT = 50 * MIB
MAX_PIXELS = 32_000_000
Image.MAX_IMAGE_PIXELS = MAX_PIXELS
LITE = os.getenv("BOT_MODE", "lite" if os.getenv("VERCEL") == "1" else "full") == "lite"
TIMEOUT = 45 if LITE else 240

AUDIO = ["mp3", "ogg", "m4a", "wav", "flac", "aac", "opus", "wma", "aiff"]
VIDEO = ["mp4", "webm", "mkv", "mov", "avi", "gif"]
IMAGES = ["jpg", "png", "webp", "avif", "heic", "bmp", "tiff", "gif", "ico", "pdf"]
BOOKS = ["azw3", "epub", "mobi", "fb2", "pdf", "txt", "docx", "rtf"]
SUBS = ["srt", "vtt", "ass"]
ALIASES = {
    "jpeg": "jpg",
    "jpe": "jpg",
    "heif": "heic",
    "tif": "tiff",
    "oga": "ogg",
    "aif": "aiff",
    "m4v": "mp4",
    "weba": "webm",
}
OFFICE = (
    ["docx", "doc", "odt", "rtf", "txt", "pdf"],
    ["xlsx", "xls", "ods", "csv", "pdf"],
    ["pptx", "ppt", "odp", "pdf"],
)
PROGRAMS = {
    "media": shutil.which("ffmpeg"),
    "book": shutil.which("ebook-convert"),
    "office": shutil.which("soffice.com") or shutil.which("soffice"),
}
if LITE:
    import imageio_ffmpeg

    PROGRAMS = {"media": imageio_ffmpeg.get_ffmpeg_exe(), "book": None, "office": None}
elif os.name == "nt":
    for key, relative in {
        "book": r"Calibre2\ebook-convert.exe",
        "office": r"LibreOffice\program\soffice.com",
    }.items():
        candidate = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / relative
        if not PROGRAMS[key] and candidate.is_file():
            PROGRAMS[key] = str(candidate)


class ConversionError(Exception):
    """Safe to display in chat."""


def build_routes(programs):
    routes = {}

    def add(inputs, outputs, engine):
        if engine in programs and not programs[engine]:
            return
        for src in inputs:
            for dst in outputs:
                if src != dst:
                    routes.setdefault(src, {})[dst] = engine

    sound = ["voice", *AUDIO]
    add(
        AUDIO + ["amr", "ac3", "alac", "ape", "m4b", "mka", "mp2", "caf", "au", "dts"],
        sound,
        "media",
    )
    add(
        VIDEO[:-1] + ["3gp", "flv", "mpeg", "mpg", "ts", "mts", "m2ts", "wmv", "ogv"],
        VIDEO + sound,
        "media",
    )
    add(SUBS + ["ssa"], SUBS, "media")
    add(BOOKS + ["azw", "prc", "lit", "pdb", "odt", "cbz"], BOOKS, "book")
    for group in OFFICE:
        add(group[:-1], group, "office")
    add(IMAGES[:-1] + ["jfif"], IMAGES, "image")
    add(["gif"], ["mp4", "webm"], "media")
    add(["pdf"], ["txt", "jpg", "png"], "pdf")
    return routes


ROUTES = build_routes(PROGRAMS)
TOO_BIG = "Результат больше 50 МБ. Выберите более компактный формат или пришлите файл поменьше."
INVALID = (
    "Не удалось прочитать файл. Проверьте его формат, целостность и наличие защиты."
)


def run(engine, args, folder):
    # Keep converter profiles, caches and intermediary files inside the job.
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "LANG",
            "SYSTEMDRIVE",
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "PROGRAMDATA",
            "NUMBER_OF_PROCESSORS",
        }
    }
    for key in (
        "TMP",
        "TEMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "CALIBRE_TEMP_DIR",
    ):
        env[key] = str(folder)
    env.update(
        QT_QPA_PLATFORM="offscreen",
        CALIBRE_CONFIG_DIRECTORY=str(folder / "config"),
        OMP_NUM_THREADS="2",
        OPENBLAS_NUM_THREADS="1",
    )
    with subprocess.Popen(
        [PROGRAMS[engine], *args],
        cwd=folder,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
    ) as process:
        try:
            status = process.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    capture_output=True,
                    check=False,
                )
                if process.poll() is None:
                    process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
            raise ConversionError(
                f"Обработка заняла больше {TIMEOUT} секунд. Попробуйте файл поменьше."
            ) from None
    if status:
        raise ConversionError(
            {
                "media": "Проверьте формат и нужную дорожку. Например, для MP3 в видео должен быть звук.",
                "book": "Не удалось преобразовать книгу. Проверьте, открывается ли она и нет ли DRM.",
                "office": INVALID,
            }[engine]
        )


def media(source, out, dst):
    sound = {
        "voice": "-ac 1 -ar 48000 -c:a libopus -b:a 48k -application voip",
        "ogg": "-c:a libopus -b:a 128k",
        "opus": "-c:a libopus -b:a 128k",
        "mp3": "-c:a libmp3lame -q:a 2",
        "wav": "-c:a pcm_s16le",
        "flac": "-c:a flac",
        "m4a": "-c:a aac -b:a 192k",
        "aac": "-c:a aac -b:a 192k",
        "wma": "-c:a wmav2 -b:a 160k -ar 44100",
        "aiff": "-c:a pcm_s16be",
    }
    args = [
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        (
            "mp3,ogg,wav,flac,aac,aiff,asf,ac3,dts,amr,ape,caf,au,"
            "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,flv,gif,srt,webvtt,ass"
        ),
        "-threads",
        "2",
        "-i",
        str(source),
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
    ]
    if dst in sound:
        args += ["-map", "0:a:0", "-vn"]
        if dst not in {"voice", "wav", "flac", "aiff"}:
            args += ["-ac", "2"]
        args += sound[dst].split()
    elif dst in SUBS:
        args += [
            "-map",
            "0:s:0",
            "-c:s",
            {"vtt": "webvtt", "srt": "srt", "ass": "ass"}[dst],
        ]
    elif dst == "gif":
        args += [
            "-map",
            "0:V:0",
            "-an",
            "-vf",
            r"fps=12,scale=min(640\,iw):-1:flags=lanczos",
            "-loop",
            "0",
        ]
    else:
        args += [
            "-map",
            "0:V:0",
            "-map",
            "0:a:0?",
            "-vf",
            "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-pix_fmt",
            "yuv420p",
        ]
        if dst == "webm":
            args += [
                "-c:v",
                "libvpx-vp9",
                "-crf",
                "33",
                "-b:v",
                "0",
                "-deadline",
                "realtime",
                "-cpu-used",
                "5",
                "-c:a",
                "libopus",
            ]
        elif dst == "avi":
            args += ["-c:v", "mpeg4", "-q:v", "4", "-c:a", "libmp3lame"]
        else:
            args += [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
            ]
            if dst in {"mp4", "mov"}:
                args += ["-movflags", "+faststart"]
    # FFmpeg can return success on -fs truncation. Leave headroom to detect it.
    run(
        "media",
        args + ["-threads", "2", "-fs", str(MAX_OUTPUT + MIB), str(out)],
        source.parent,
    )


def image(source, out, dst):
    with Image.open(
        source,
        formats=["JPEG", "PNG", "WEBP", "HEIF", "AVIF", "BMP", "TIFF", "GIF", "ICO"],
    ) as opened:
        if opened.width * opened.height > MAX_PIXELS:
            raise ConversionError("Изображение больше 32 мегапикселей.")
        if getattr(opened, "is_animated", False) and dst in {"gif", "webp"}:
            if opened.width * opened.height * opened.n_frames > MAX_PIXELS:
                raise ConversionError("Для такой длинной анимации выберите видео.")
            opened.save(out, save_all=True, quality=90)
            return
        frame = ImageOps.exif_transpose(opened).convert("RGBA")
        if dst in {"jpg", "bmp", "pdf"}:
            bg = Image.new("RGB", frame.size, "white")
            bg.paste(frame, mask=frame.getchannel("A"))
            frame = bg
        if dst == "ico":
            frame.thumbnail((256, 256))
            if max(frame.size) < 16:
                raise ConversionError(
                    "Для ICO нужно изображение размером от 16 пикселей."
                )
            frame.save(out, sizes=[frame.size])
        else:
            frame.save(out, quality=90, resolution=150)


def pdf(source, out, dst):
    doc = pdfium.PdfDocument(source)
    try:
        if dst == "txt":
            with out.open("w", encoding="utf-8") as stream:
                for page in doc:
                    try:
                        content = page.get_textpage().get_text_bounded().strip()
                        if content:
                            stream.write(content + "\n\n")
                        if stream.tell() > MAX_OUTPUT:
                            raise ConversionError(TOO_BIG)
                    finally:
                        page.close()
            if not out.stat().st_size:
                raise ConversionError(
                    "В PDF нет текстового слоя. Для скана выберите JPG или PNG."
                )
            return out
        if len(doc) > 100:
            raise ConversionError(
                "В изображения можно преобразовать до 100 страниц за раз."
            )
        archive = out.with_suffix(".zip")
        with zipfile.ZipFile(archive, "w") as bundle:
            for index, page in enumerate(doc):
                try:
                    width, height = page.get_size()
                    scale = min(2.0, 3000 / max(width, height))
                    bitmap = page.render(scale=scale)
                    try:
                        bitmap.to_pil().save(out, quality=90)
                    finally:
                        bitmap.close()
                    if len(doc) == 1:
                        return out
                    bundle.write(out, f"page-{index + 1:03}.{dst}")
                    if archive.stat().st_size > MAX_OUTPUT:
                        raise ConversionError(TOO_BIG)
                finally:
                    page.close()
        return archive
    finally:
        doc.close()


def convert(data: bytes, src: str, dst: str) -> tuple[str, bytes]:
    engine = ROUTES.get(src, {}).get(dst)
    if not engine:
        raise ConversionError("Это направление конвертации недоступно.")
    if not data or len(data) > MAX_INPUT:
        raise ConversionError("Пришлите непустой файл размером до 20 МБ.")
    with tempfile.TemporaryDirectory(prefix="convert-") as name:
        folder = Path(name).resolve()
        source = folder / f"input.{src}"
        out = folder / ("output.ogg" if dst == "voice" else f"output.{dst}")
        source.write_bytes(data)
        if engine in {"office", "book"} and zipfile.is_zipfile(source):
            with zipfile.ZipFile(source) as z:
                if (
                    len(z.filelist) > 5000
                    or sum(i.file_size for i in z.filelist) > 200 * MIB
                ):
                    raise ConversionError("Слишком большой документ после распаковки.")
                if any(
                    ".." in i.filename.replace("\\", "/").split("/")
                    or i.filename.startswith(("/", "\\"))
                    or ":" in i.filename
                    for i in z.filelist
                ):
                    raise ConversionError(INVALID)
        if engine == "media":
            media(source, out, dst)
        elif engine == "image":
            image(source, out, dst)
        elif engine == "pdf":
            out = pdf(source, out, dst)
        elif engine == "book":
            run(engine, [str(source), str(out)], folder)
        elif engine == "office":
            target = {
                "txt": "txt:Text (encoded):UTF8",
                "csv": "csv:Text - txt - csv (StarCalc):44,34,76",
            }.get(dst, dst)
            args = [
                f"-env:UserInstallation={(folder / 'profile').as_uri()}",
                "--headless",
                "--norestore",
                "--convert-to",
                target,
                "--outdir",
                str(folder),
                str(source),
            ]
            run(engine, args, folder)
            out = source.with_suffix("." + dst)
        if not out.is_file() or out.is_symlink() or not out.stat().st_size:
            raise ConversionError(INVALID)
        if out.stat().st_size > MAX_OUTPUT:
            raise ConversionError(TOO_BIG)
        return out.suffix[1:], out.read_bytes()
