# Multi-Modal Perception

Python microservice that will serve as the foundation for a **multimodal perception system** (vision, language, dialogue). The service is built as a single, loosely coupled application suitable for later deployment as part of a larger suite of services.

The service accepts text and audio for OpenAI-generated perception responses and exposes standalone speech-to-text and text-to-speech endpoints.

### Project Architecture

        .
        ├── api/
        │   ├── __init__.py      # Marks the directory as a Python package
        │   ├── health.py        # Contains system health check routes
        │   ├── openAI.py        # Contains POST /openAI (OpenAI-backed responses)
        │   ├── process.py       # Contains the main perception trigger routes
        │   └── speech.py        # Contains POST /transcribe and POST /synthesize
        ├── main.py              # The central application orchestrator
        ├── schemas.py           # The single source of truth for data structures
        ├── services/            # Service layer (e.g., OpenAI integration)
        │   └── openai_service.py
        └── requirements.txt     # Project dependencies

### How the Code Works
The system is broken down into specific functional areas:

* **The Orchestrator (``main.py``)**: The entry point of the application. It initializes the FastAPI framework and "mounts" the individual routers from the ``api/`` folder. It does not handle business logic directly.

* **Data Models (``schemas.py``)**: Uses Pydantic to define typed response data (e.g. ``PerceptionOutput``) and maintain reusable schema definitions as the API evolves.

* **The Routers (``api/`` folder)**:

    * ``health.py``: Handles the ``GET /health`` route used by deployment managers (like Docker or Kubernetes) to check if the server is alive.

    * ``process.py``: Handles the ``POST /process`` route. This is the main trigger that accepts a multipart payload (text + audio file), transcribes the audio with OpenAI, and returns a concise perception response.

    * ``openAI.py``: Handles the ``POST /openAI`` route. Same multipart contract as ``/process`` (optional ``text_input`` and ``audio_file``; at least one required): uses OpenAI to generate a text response and returns ``PerceptionOutput``.

---

### OpenAI Integration

This microservice integrates directly with the OpenAI Chat Completions API using an async, cached client optimized for low latency.

- **Async client**: Uses `AsyncOpenAI` for non-blocking calls under FastAPI.
- **Ultra-fast cache**: In-memory cache keyed by normalized user input to avoid redundant calls.
- **Safe defaults**: Conservative `max_tokens`, temperature, and model selection to keep responses fast and predictable.

#### Required Environment Variables

Before starting the server, set at least:

- **`OPENAI_API_KEY`**: Your OpenAI API key.
- **`MULTIMODAL_API_KEY`**: Service key the FloBrain backend sends as `Authorization: Bearer <key>`. At least 32 ASCII characters, with no surrounding spaces. Without a valid value, every route except `/health` returns 503 (see Service authentication below).

Optional tuning (all have sensible defaults):

- **`OPENAI_MODEL`**: Defaults to `gpt-4o-mini`.
- **`OPENAI_TRANSCRIBE_MODEL`**: Defaults to `gpt-4o-mini-transcribe`.
- **`OPENAI_TTS_MODEL`**: Defaults to `gpt-4o-mini-tts`.
- **`OPENAI_TTS_VOICE`**: Defaults to `alloy`.
- **`OPENAI_MAX_TOKENS`**: Defaults to `256`.
- **`OPENAI_TEMPERATURE`**: Defaults to `0.4`.
- **`OPENAI_SYSTEM_PROMPT`**: Custom system prompt for the multimodal perception assistant.

Example (Unix/macOS):

```bash
export OPENAI_API_KEY="sk-..."
export MULTIMODAL_API_KEY="<same random value the backend sends>"
export OPENAI_MODEL="gpt-4o-mini"
```

---

## How It's Built

### Architecture

- **Framework:** FastAPI for HTTP API, request/response validation, and async handling.
- **Validation:** Pydantic models for typed input and output so the API contract stays clear as the system grows (e.g. adding images or multimodal payloads).
- **Server:** Uvicorn runs the app; it can be started from the command line or by another process (e.g. Docker/Kubernetes).

### Main components

| File / concept        | Role |
|-----------------------|------|
| `main.py`             | Application entry: FastAPI app, router registration, logging, and `uvicorn.run` when executed directly. |
| `api/`                | API module: `health.py` (GET /health), `process.py` (POST /process), `openAI.py` (POST /openAI), `service_auth.py` (service key check for every route except /health). Keeps routes modular and testable. |
| `schemas.py`          | Pydantic models for typed API structures (currently used for response validation via `PerceptionOutput`). |
| `requirements.txt`    | Pinned dependencies (FastAPI, Uvicorn, Pydantic) for reproducible installs. |
| `POST /process`       | Main trigger: accepts `multipart/form-data` with `text_input` and `audio_file`, returns JSON with `result` (OpenAI response or stub). |
| `POST /openAI`        | OpenAI route: same multipart fields as `/process`; returns `{"result": "<OpenAI response>"}`. |
| `GET /health`         | Health check for load balancers and orchestrators (e.g. Docker/Kubernetes). |

### API behavior (current)

1. **Health:** `GET /health` → `{"status": "healthy"}`.
2. **Process:** `POST /process` with `multipart/form-data` fields `text_input` and `audio_file` → audio is transcribed first, then `{"result": "<OpenAI response>"}`.  
   Any unhandled exception in the handler returns HTTP 500 with a generic error message; logs contain the real error for debugging.
3. **OpenAI:** `POST /openAI` with the same `multipart/form-data` shape (`text_input` and/or `audio_file`; at least one required) → `{"result": "<OpenAI response>"}`. Missing both fields returns HTTP 422.

### Service authentication (short-term guard)

Every route except `GET /health` and the provider-integration routes `/invoke`, `/transcribe` and `/validate` (which verify the backend's own signed token) requires `Authorization: Bearer <MULTIMODAL_API_KEY>`, including `/process`, `/openAI` and the `/docs`, `/redoc` and `/openapi.json` pages. The check runs before the request body is read, compares the key in constant time and never logs it.

- Missing, wrong or malformed key: HTTP 401 `{"detail": "Unauthorized"}`.
- Service key not configured or weaker than 32 characters: HTTP 503, and nothing is let through.

This is a stopgap until the service runs on HTTPS in a private network. Over plain HTTP the key can still be observed on the network. Before deploying, the same value must be stored as a secret for this service and set as the backend's `MULTIMODAL_API_KEY`, or the backend's requests will be refused.

Tests (offline, synthetic keys): `python -m unittest discover -s tests -p "test_service_auth.py"`

### Logging

- Standard library `logging` is configured at INFO in `main.py`.

### Speech API

FloBrain can proxy these endpoints to CAIPO. Keep Bearer-token authentication in FloBrain.

**`POST /transcribe`** accepts raw audio file bytes up to 25 MB and returns JSON such as `{"text":"Hello from CAIPO."}`. Set the matching media type for WAV, FLAC, MP3/MPEG, MP4/M4A, Ogg, or WebM. The service treats an omitted content type or `application/octet-stream` as WAV. Empty or unreadable audio returns HTTP 422, oversized audio returns 413, and unsupported media types return 415.

```bash
curl --fail-with-body http://localhost:8000/transcribe \
  -H 'Content-Type: audio/wav' \
  --data-binary @sample.wav
```

**`POST /synthesize`** accepts JSON with a nonblank `text` field of up to 4,096 characters after trimming. It returns `audio/wav` with 16 kHz mono 16-bit PCM audio. Label playback in CAIPO as AI-generated speech.

```bash
curl --fail-with-body http://localhost:8000/synthesize \
  -H 'Content-Type: application/json' \
  --data '{"text":"Hello from CAIPO."}' \
  --output speech.wav
```

### Dataset (separate)

- The **Caipo Multimodal Dataset** lives under `caipo_multimodal_dataset/` and is used for training/evaluation of future models (e.g. vLLM).  
- See [`caipo_multimodal_dataset/README.md`](caipo_multimodal_dataset/README.md) for structure, tasks, and usage.  
- The microservice does not depend on the dataset at runtime; the dataset is for offline training and evaluation.

---

## How to Run

### 1. Install dependencies

The project uses **one `requirements.txt`** and **one `.venv`** at the **repository root** (where `main.py` is).

```bash
# From repo root
pip install -r requirements.txt
```

Using a virtual environment is recommended:

```bash
python -m venv .venv
source .venv/bin/activate   # On Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Start the service

**Option A — Run `main.py` directly (development, with auto-reload):**

```bash
python main.py
```

This runs Uvicorn with `reload=True` on `http://0.0.0.0:8000`.

**Option B — Run Uvicorn from the command line:**

```bash
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### 3. Call the API

- **Health check:**
  ```bash
  curl http://localhost:8000/health
  ```
  Expected: `{"status":"healthy"}`

- **Process (main trigger):**
  ```bash
  curl -X POST http://localhost:8000/process \
    -F "text_input=from curl" \
    -F "audio_file=@/absolute/path/to/sample.wav"
  ```
  Expected: `{"result":"Hello world from curl"}` (stub) or with OpenAI: `{"result":"<model response>"}`.

  Example with a question:
  ```bash
  curl -X POST http://localhost:8000/process \
       -F "text_input=What is OpenAI?" \
       -F "audio_file=@/absolute/path/to/sample.wav"
  ```
  Expected output: OpenAI chat response.

- **OpenAI (`POST /openAI`):**  
  Text only:
  ```bash
  curl -X POST http://localhost:8000/openAI \
    -F "text_input=what is the best destination to travel to in the winter?"
  ```
  With audio (same pattern as `/process`):
  ```bash
  curl -X POST http://localhost:8000/openAI \
    -F "text_input=from curl" \
    -F "audio_file=@/absolute/path/to/sample.wav"
  ```
  Expected: `{"result":"<model response>"}` (same `PerceptionOutput` shape as `/process`).

- **Interactive API docs:**  
  Open in a browser: [http://localhost:8000/docs](http://localhost:8000/docs) (Swagger UI).

---

## FloRouter and FloBench (the AI router)

FloRouter, called "the orchestrator" by the team, is a separate service in `florouter/`. Apps send an OpenAI-style chat request with `model: "auto"`. FloRouter applies hard rules, labels the task with a small classifier, picks the cheapest model whose benchmark score clears the quality bar, forwards the request through a LiteLLM proxy and returns the answer unchanged with `x-florouter-model` and `x-florouter-cause` headers. FloBench (`flobench/`) runs graded items against models and produces the score table the router reads. Built to the SRS "FloRouter, the FloLabs AI router" (14 Nov 2026); FR-n and NFR-n in the code refer to it.

Start with the [FloRouter and FloBench guide](docs/florouter/README.md): architecture, the client API, config files and policy keys, routing modes (`balanced`, `eco`), switching the classifier between local Qwen on Ollama and an API model by environment variable, adding a provider or model, running FloBench with API keys or offline, and known limits.

- Private requests (`metadata.private`) stay on models tagged `local`; provider keys live only in the LiteLLM proxy; the decision log holds no prompt text.
- FloRouter has its own `florouter/requirements.txt`; the `requirements.txt` above is for the perception service only.
- Offline tests use a fake LiteLLM and no key: `.venv-florouter\Scripts\python -m pytest tests/florouter tests/flobench -q`.
- Run locally: fill in `deploy/florouter/.env` from `.env.example`, then `docker compose up --build` in `deploy/florouter/`, or start LiteLLM and `python -m uvicorn florouter.main:app --port 8080` as the guide describes. Creating the environment needs approval under AGENTS.

Status: tested end to end on real providers (Groq, Cohere, Gemini) on 4 Dec 2026; nothing is deployed. The score table in `florouter/data/score_table.json` is measured by FloBench on 8 to 16 items per cell, so its pass rates are rough; see "Live test results" in the guide.

## Repository layout (relevant to the microservice)

```
multi-modal-perception/
├── README.md                 # This file — project overview and run instructions
├── main.py                   # FastAPI app entry, router registration
├── schemas.py                # Pydantic models (PerceptionInput, PerceptionOutput)
├── requirements.txt          # fastapi, uvicorn, pydantic (pinned versions)
├── api/                      # API routes (health, process, openAI)
│   ├── __init__.py
│   ├── health.py             # GET /health
│   ├── openAI.py             # POST /openAI
│   └── process.py            # POST /process
├── services/                 # Service layer (e.g., OpenAI)
│   └── openai_service.py
└── caipo_multimodal_dataset/ # Training/eval dataset (see its README)
```

---

## Future work (placeholders in code)

- **vLLM / model integration:** The main processing logic can be extended in `api/process.py` (e.g. swap or complement the OpenAI client with vLLM).
- **Multimodal input/output:** When adding images or other modalities, extend the Pydantic models in `schemas.py` (e.g. optional `image_url` or `image_b64`) and the `/process` handler in `api/process.py` accordingly; the same endpoint can be extended or new endpoints can be added.

---

## Dependencies (from requirements.txt)

- **fastapi** — Web framework and API definitions.
- **uvicorn** — ASGI server that runs the FastAPI app.
- **pydantic** — Data validation and serialization for request/response bodies.
- **openai** — OpenAI API client for chat completions.
- **python-dotenv** — Load environment variables from `.env`.

All versions are pinned in `requirements.txt` for reproducible builds.
