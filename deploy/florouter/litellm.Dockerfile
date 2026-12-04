# LiteLLM proxy, pinned (NFR-6). This is the version FloRouter was tested against.
# Never use 1.82.7 or 1.82.8.
FROM python:3.12-slim

ARG LITELLM_VERSION=1.108.8

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir "litellm[proxy]==${LITELLM_VERSION}"

RUN useradd --create-home --uid 10002 litellm
USER litellm
WORKDIR /app

EXPOSE 4000

ENTRYPOINT ["litellm"]
