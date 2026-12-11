FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LMD_DATA_DIR=/data \
    LMD_DOWNLOAD_DIR=/downloads \
    LMD_PORT=18765 \
    LMD_HOST=0.0.0.0

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        ffmpeg \
        gosu \
        openssl \
        tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 lightmedia \
    && useradd --system --uid 10001 --gid lightmedia \
        --home-dir /app --shell /usr/sbin/nologin lightmedia

RUN python -m pip install --no-cache-dir \
        "yt-dlp[default,deno]==2026.12.6"

WORKDIR /app

COPY . /app
RUN chmod +x /app/docker-entrypoint.sh \
    && mkdir -p /data/work /data/thumbnails /downloads \
    && chown -R lightmedia:lightmedia /app /data /downloads

VOLUME ["/data", "/downloads"]
EXPOSE 18765

HEALTHCHECK --interval=20s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18765/api/health', timeout=3).read()"]

ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker-entrypoint.sh"]
CMD ["python", "app.py"]

