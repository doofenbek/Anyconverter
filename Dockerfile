FROM debian:trixie-slim AS base

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    python3-venv ca-certificates ffmpeg calibre libreoffice-writer libreoffice-calc \
    libreoffice-impress fonts-liberation fonts-dejavu-core fonts-noto-core \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv \
    && useradd -M -u 10001 converter
ENV PATH="/opt/venv/bin:$PATH" HOME=/tmp/home QT_QPA_PLATFORM=offscreen \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 LANG=C.UTF-8
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
FROM base
RUN mkdir /ipc && chown converter:converter /ipc
COPY converter.py bot.py worker.py app.py ./
COPY tests/ tests/
USER converter
CMD ["python", "bot.py"]
