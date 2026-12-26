FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Kolkata \
    INDIA_DATA_DIR=/data/india

RUN useradd --create-home --uid 1000 --shell /bin/bash trader \
    && mkdir -p /app/trader/common /app/trader/india /data/india/state \
    && chown -R trader:trader /app /data

WORKDIR /app

COPY trader/common/*.py /app/trader/common/
COPY trader/india/*.py /app/trader/india/
COPY trader/india/*.example.json /app/trader/india/

RUN chown -R trader:trader /app

USER trader

VOLUME ["/data/india"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
  CMD python3 -c "import json, pathlib; d=json.loads(pathlib.Path('/data/india/state/scanner.status.json').read_text()); assert d.get('paper') is True and d.get('live_enabled') is False and d.get('running') is True" || exit 1

CMD ["python3", "-m", "trader.india", "--cloud"]
