# Visual QA suite, company mode, one small server.
#
# Honest limits: this image has NO Edge/Chrome, so website SCREENSHOT
# capture does not work inside the container (the app says so plainly).
# Screenshot comparison, batch, website HTML checks, history, accounts,
# jobs and schedules all work. Adding a browser to the image is a later,
# bigger, separately tested step. Nothing here is deployed by itself.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VISUAL_QA_MODE=company \
    VISUAL_QA_HOST=0.0.0.0 \
    VISUAL_QA_PORT=8765 \
    VISUAL_QA_DATA_DIR=/data \
    VISUAL_QA_NO_BROWSER=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# Non-root user; /data is the only place real data lives (a volume).
RUN useradd --create-home --uid 10001 visualqa \
    && mkdir -p /data/runs /data/website-baselines /data/logs \
                /app/runs /app/website-baselines /app/watch-folder \
    && chown -R visualqa:visualqa /app /data
USER visualqa

VOLUME ["/data"]
EXPOSE 8765

# /health is public on purpose (everything else in company mode needs a
# login). Plain "is the app answering" check; not an uptime promise.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=4)" || exit 1

CMD ["python", "app.py"]
