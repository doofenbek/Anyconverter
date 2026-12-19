"""Optional offline converter service. The socket is shared only by the two containers."""

import asyncio
import os

from converter import INVALID, MAX_INPUT, MAX_OUTPUT, TIMEOUT, ConversionError, convert

SOCKET = os.getenv("CONVERTER_SOCKET")
UNAVAILABLE = "Сервис конвертации временно недоступен. Повторите запрос чуть позже."


async def process(data, src, dst):
    if not SOCKET:
        return await asyncio.to_thread(convert, data, src, dst)
    try:
        async with asyncio.timeout(TIMEOUT + 30):
            reader, writer = await asyncio.open_unix_connection(SOCKET)
            try:
                writer.write(f"{src} {dst} {len(data)}\n".encode())
                writer.write(data)
                await writer.drain()
                header = (await reader.readline()).decode().strip()
                if header.startswith("error "):
                    raise ConversionError(header[6:])
                ext, size = header.split()
                if ext not in {dst, "ogg", "zip"} or not 0 < int(size) <= MAX_OUTPUT:
                    raise ConversionError(UNAVAILABLE)
                return ext, await reader.readexactly(int(size))
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, asyncio.IncompleteReadError, ValueError) as exc:
        raise ConversionError(UNAVAILABLE) from exc


def serve():
    from pathlib import Path
    from socketserver import StreamRequestHandler, UnixStreamServer

    class Request(StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(30)
            try:
                src, dst, size = self.rfile.readline(64).decode().split()
                if not 0 < int(size) <= MAX_INPUT:
                    raise ConversionError("Файл должен быть от 1 байта до 20 МБ.")
                data = self.rfile.read(int(size))
                if len(data) != int(size):
                    raise ConversionError(INVALID)
                ext, output = convert(data, src, dst)
            except ConversionError as exc:
                self.wfile.write(f"error {exc}\n".encode())
            except Exception as exc:  # noqa: BLE001 - protect the worker from invalid inputs
                print("Conversion failed", type(exc).__name__)
                self.wfile.write(f"error {INVALID}\n".encode())
            else:
                self.wfile.write(f"{ext} {len(output)}\n".encode())
                self.wfile.write(output)

    Path(SOCKET).unlink(missing_ok=True)
    with UnixStreamServer(SOCKET, Request) as server:
        server.serve_forever()


if __name__ == "__main__":
    serve()
