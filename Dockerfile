FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY blackout_game.py controller.html ./
COPY audio/ audio/
ENV PYTHONUNBUFFERED=1
HEALTHCHECK --interval=30s --timeout=4s CMD python -c "import os,urllib.request as u; u.urlopen('http://127.0.0.1:'+os.getenv('PORT',os.getenv('BLACKOUT_PORT','8765'))+'/controller',timeout=2)"

CMD ["python", "blackout_game.py"]
