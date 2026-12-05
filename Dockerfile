FROM python:3.13-slim

LABEL org.opencontainers.image.title="Kaiju" \
      org.opencontainers.image.description="One-click quality upgrades for Radarr"

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 KAIJU_DATA=/config KAIJU_PORT=7887
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && mkdir -p /config && chown 1000:1000 /config
COPY app.py .
COPY static ./static

# Runs as 1000:1000 by default; override with `user:` in compose (the /config volume must be writable by it).
USER 1000:1000
VOLUME /config
EXPOSE 7887
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"KAIJU_PORT\"]}{os.environ.get(\"KAIJU_URL_BASE\",\"\").rstrip(\"/\")}/healthz')"
CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port ${KAIJU_PORT} --proxy-headers --forwarded-allow-ips='*'"]
