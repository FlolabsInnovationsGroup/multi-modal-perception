# FloRouter image. Build from the repository root:
#   docker build -f florouter/Dockerfile -t florouter .
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLOROUTER_DATA_DIR=/data

COPY florouter/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /tmp/requirements.txt

COPY florouter /app/florouter

RUN useradd --create-home --uid 10001 florouter \
    && mkdir -p /data && chown florouter /data
USER florouter
VOLUME /data

EXPOSE 8080

CMD ["uvicorn", "florouter.main:app", "--host", "0.0.0.0", "--port", "8080"]
