# dejaTVer — imagen para Oracle Cloud Always Free (Ampere A1, ARM64)
# Python stdlib + yt-dlp + ffmpeg. Sin claves ni cuentas: todo va por
# variables de entorno (ver .env.example). Multi-arch: python:3.12-slim
# publica arm64 y amd64, así que sirve en el VPS Ampere A1 y en x86.

FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    DEJATVER_HOST=0.0.0.0 \
    PORT=8765

# ffmpeg para unir video+audio y sacar MP3; curl para el healthcheck;
# git para instalar yt-dlp desde su repo (requirements.txt).
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl git \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./backend/
COPY frontend/ ./frontend/

# Las descargas viven en /data (volumen): no se borran al reconstruir.
VOLUME ["/data"]
ENV DEJATVER_DOWNLOADS=/data/downloads
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:${PORT:-8765}/health || exit 1

CMD ["python3", "backend/server.py"]
