FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8000

WORKDIR /app

COPY trader/render/requirements.txt /app/trader/render/requirements.txt
RUN pip install --no-cache-dir -r /app/trader/render/requirements.txt

RUN mkdir -p /app/trader/common /app/trader/india /app/trader/us /app/trader/web /app/trader/render
COPY trader/*.example.json /app/trader/
COPY trader/common/*.py /app/trader/common/
COPY trader/india/*.py trader/india/*.example.json /app/trader/india/
COPY trader/us/*.py trader/us/*.example.json /app/trader/us/
COPY trader/web/*.py /app/trader/web/
COPY trader/render/Dockerfile trader/render/requirements.txt /app/trader/render/

RUN useradd --create-home --uid 1000 --shell /bin/bash trader \
    && chown -R trader:trader /app

USER trader

EXPOSE 8000

CMD ["sh", "-c", "python3 -m trader.web --host 0.0.0.0 --port ${PORT:-8000}"]
