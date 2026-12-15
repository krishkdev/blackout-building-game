# Debian release pinned with the Python minor version. The game uses only
# the standard library, so there are no pip dependencies to pin.
FROM python:3.11-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --gid nogroup --groups audio,dialout \
       --no-create-home --shell /usr/sbin/nologin blackout

WORKDIR /app
COPY blackout_game.py controller.html ./
COPY audio/ audio/
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BLACKOUT_PORT=8765
EXPOSE 8765
USER blackout

# /health answers from the HTTP server without touching the display or the
# remote game, so it checks this process only.
HEALTHCHECK --interval=30s --timeout=4s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request as u; u.urlopen('http://127.0.0.1:'+os.getenv('PORT',os.getenv('BLACKOUT_PORT','8765'))+'/health',timeout=2)"]

CMD ["python", "blackout_game.py"]
