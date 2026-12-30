"""
Multimodal Perception Microservice — main orchestration and API.

Perception routes accept text and audio as form data.
Standalone speech routes accept raw recordings or JSON text.
"""
from fastapi import FastAPI
import logging
import os

from dotenv import load_dotenv

# Before the routes are imported: services/openai_service.py reads its settings
# (OPENAI_MODEL, OPENAI_MAX_TOKENS, ...) when it is imported.
load_dotenv()

from api import health, minicpm_route, openAI, process, provider_routes, speech  # noqa: E402
from api.service_auth import ServiceKeyMiddleware  # noqa: E402
from services.minicpm_florouter import is_enabled as minicpm_enabled  # noqa: E402

logging.basicConfig(level=logging.INFO)

app = FastAPI(
    title="Multimodal Perception Microservice",
    description="Foundation for multimodal perception system",
    version="0.1.0"
)

# Short-term guard: every route except /health and the token-verified provider routes
# (/provider/invoke, /provider/transcribe, /provider/validate) needs the backend's
# MULTIMODAL_API_KEY. The speech routes use the company OpenAI key, so they need it too.
app.add_middleware(ServiceKeyMiddleware)

app.include_router(health.router, tags=["System"])
app.include_router(process.router, tags=["Perception"])
app.include_router(openAI.router, tags=["OpenAI"])
app.include_router(speech.router, tags=["Speech"])
# Credentialed routes (T5, T5.7): /provider/invoke, /provider/transcribe, /provider/validate.
# Each request needs the backend's signed token; without live settings they answer 503 and
# never use a key.
app.include_router(provider_routes.router, tags=["Provider integration"])
# MiniCPM through FloRouter: company key, protected by the service-key middleware. Off by
# default (MINICPM_ENABLED), so deploying this code does not open the route.
if minicpm_enabled(os.environ):
    app.include_router(minicpm_route.router, tags=["MiniCPM (FloRouter)"])

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
