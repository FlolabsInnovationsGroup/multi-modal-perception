# Multi-Modal Perception

Python/FastAPI multimodal service with text/audio processing and separate MiniCPM evaluation scripts.

## Provider-integration feature

The consolidated V2 documentation incorporates Indra Araujo's review. The feature will read and validate backend-managed provider credentials and use them for model interaction. FloBrain owns user authentication/authorization, protected storage, and credential lifecycle persistence; this repository does not build that platform.

Start with [AGENTS](AGENTS.md), [CODEX](CODEX.md), the [docs index](docs/provider-integration/README.md), [feature PRD](docs/provider-integration/requirements.md), and [plan](docs/provider-integration/delivery-plan.md). The [Codex kickoff prompt](docs/provider-integration/codex-start-prompt.md) begins with task discovery and approval.

Status 2026-12-08: the provider routes moved under `/provider/` (T5.7), because the speech feature merged on main uses `POST /transcribe` for its own route.

Status 2026-11-18: the live connection (T5) is implemented and tested locally: `/provider/invoke`, `/provider/transcribe` and `/provider/validate` (named `/invoke`, `/transcribe` and `/validate` until T5.7) accept only the FloBrain backend's signed ES256 token, fetch exactly the named key version from the backend, and answer 503 until the settings `FLOBRAIN_BACKEND_URL`, `MULTIMODAL_SERVICE_SECRET`, `CREDENTIAL_JWT_ISSUER`, `CREDENTIAL_JWT_AUDIENCE` and `PROVIDER_APPROVED_TARGETS` are provided (see the technical design). Nothing is deployed; staging needs HTTPS and private networking.

Earlier status 2026-10-23: the local provider-integration module (`services/provider_integration/`, tasks T2.1-T4.2) is implemented and tested offline with fakes and a mocked provider transport. It is **not connected to any route**, and M1 sign-off is pending. The actual [backend integration contract](docs/provider-integration/technical-design.md) (B1-B7) is unresolved, so live credential integration cannot start. Offline tests: `.venv\Scripts\python -m unittest discover -s tests/provider_integration -p "test_*.py" -v`.

Local revision 2.1 now specifies the module architecture, internal types, OpenAI slice, limits, fixtures and acceptance checks. Review L1-L8, then start plan card T2.1 after approval. The earlier Notion mirror has not yet been updated to this revision. This change does not claim the existing routes are safe for BYOK.

## Current implementation — not the target design

| Component | Current behavior |
| --- | --- |
| `main.py` | FastAPI setup; mounts health/process/OpenAI/speech/provider routers |
| `api/health.py` | Health route |
| `api/process.py`, `api/openAI.py` | Multipart text/audio processing, and pictures on `/process`; protected only by the short-term `MULTIMODAL_API_KEY` check below |
| `api/speech.py` | Speech routes `POST /transcribe` (raw audio to text) and `POST /synthesize` (text to WAV); use the process-global `OPENAI_API_KEY`; protected by the short-term key check |
| `api/service_auth.py` | Short-term service key check for every route except `/health` and the provider routes |
| `api/provider_routes.py` | Provider-integration routes `/provider/invoke`, `/provider/transcribe`, `/provider/validate`, verified by the backend's signed token |
| `services/openai_service.py` | Process-global AsyncOpenAI client/key, transcription and text generation, prompt-only response cache, echo on generation failure |
| `schemas.py` | Response requires `result`, `model`, `file_type`, `total_tokens`, `prompt_tokens`, and `completion_tokens` |
| `minicpm_test_case/` | Evaluation/test scripts, including image/audio/GPU-related work; not BYOK acceptance coverage |
| `docs/` | Current feature requirements, contracts, plan, tests, review record, and historical references |

Both processing routes accept optional `text_input` and `audio_file`; at least one non-empty input is required. Since 2026-12-31 `/process` also accepts up to 20 pictures, each sent as an `image_files` part (PNG, JPEG, WEBP or GIF, recognised by content; at most 10 MB each and 20 MB together; 415 or 413 otherwise), and then returns `file_type` `image`. One refused picture refuses the request. Pictures without text are described. Answers about pictures are never cached. Audio is transcribed before generation. Without a picture, `file_type` is text or audio; the schema also lists video, which no route implements.

Known risks: shared credential-bearing client, cross-request content cache, raw exception logging, unbounded audio read, and successful-looking input echo on provider failure. These must not become the new credential path. No production-ready BYOK or backend-auth integration is claimed.

## Service authentication (short-term guard)

Every route except `GET /health` and the provider routes `/provider/invoke`, `/provider/transcribe` and `/provider/validate` requires `Authorization: Bearer <MULTIMODAL_API_KEY>`, including `/process`, `/openAI`, the speech routes `/transcribe` and `/synthesize`, and the `/docs`, `/redoc` and `/openapi.json` pages. The check runs before the request body is read, compares the key in constant time and never logs it. A missing or wrong key returns 401; if `MULTIMODAL_API_KEY` is not set or is shorter than 32 characters, the protected routes return 503 and nothing is let through. The provider routes verify the backend's own signed token instead. Only those three exact paths are skipped; tests check that no other route can share them and that no two routes share a method and path.

This is a stopgap until the service runs on HTTPS in a private network: over plain HTTP the key can still be observed. Before deploying, the same value must be stored as a secret for this service and set as the backend's `MULTIMODAL_API_KEY`, or the backend's requests will be refused.

Tests (offline, synthetic keys): `python -m unittest discover -s tests -p "test_service_auth.py"`

All offline suites run on every pull request and on every push to `main` ([tests workflow](.github/workflows/tests.yml)). The deploy does not wait for them, so merge only when they are green.

## Speech routes

Merged on main in #24, separate from the provider-integration feature (whose text-to-speech design is deferred). FloBrain can proxy these routes to CAIPO; both need the service key above.

- **`POST /transcribe`** accepts raw audio bytes up to 25 MB and returns JSON such as `{"text": "..."}`. Set the matching media type for WAV, FLAC, MP3/MPEG, MP4/M4A, Ogg or WebM; an omitted type or `application/octet-stream` is treated as WAV. Empty or unreadable audio returns 422, oversized audio 413, unsupported media types 415.
- **`POST /synthesize`** accepts JSON with a nonblank `text` field of up to 4,096 characters after trimming and returns 16 kHz mono 16-bit PCM `audio/wav`. Label playback in CAIPO as AI-generated speech.

```text
curl --fail-with-body http://localhost:8000/transcribe -H "Authorization: Bearer $MULTIMODAL_API_KEY" -H "Content-Type: audio/wav" --data-binary @sample.wav
curl --fail-with-body http://localhost:8000/synthesize -H "Authorization: Bearer $MULTIMODAL_API_KEY" -H "Content-Type: application/json" --data '{"text":"Hello"}' --output speech.wav
```

`/synthesize` uses OpenAI's Realtime API (`gpt-realtime-2.1-mini`), because OpenAI retires every Speech API model on 2027-01-06. It still returns 16 kHz mono WAV; text over 900 characters is spoken in parts split at sentence ends and joined (see the [speech synthesis design](docs/provider-integration/speech-synthesis-design.md)).

## Local environment

Use Python 3.11 or 3.12 with the existing requirements. Some dependencies are pinned and others use ranges; do not change them implicitly. Creating environments or installing dependencies requires approval under AGENTS.

After explicit installation approval, normal setup is:

```text
python -m venv .venv
python -m pip install -r requirements.txt
```

Activate the intended environment first; verify the Python executable before installing. The project includes FastAPI, Uvicorn, Pydantic, OpenAI SDK, python-dotenv, python-multipart, and requests. Existing MiniCPM scripts have separate requirements and resource needs; do not install/run them for routine feature tests.

For local inspection in an already approved environment:

```text
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Do not expose the unauthenticated prototype publicly. Processing routes may make external provider calls and incur cost; starting a server or reading this README is not approval to use real credentials.

The legacy service reads `OPENAI_API_KEY`, `OPENAI_MODEL`, `OPENAI_TRANSCRIBE_MODEL`, `OPENAI_TTS_MODEL`, `OPENAI_TTS_VOICE`, `OPENAI_MAX_TOKENS`, `OPENAI_TEMPERATURE`, `OPENAI_REASONING_EFFORT` and `OPENAI_SYSTEM_PROMPT`. Since T8.3 (2026-12-18) the defaults are `gpt-6-luna` with `reasoning_effort` `none` for chat and `gpt-transcribe` for transcription, replacing models OpenAI shuts down on 2027-01-14 and 2027-02-26. `/synthesize` uses the Realtime API (`gpt-realtime-2.1-mini`, voice `alloy`, package `websockets`) because OpenAI retires every speech model on 2027-01-06; `OPENAI_TTS_READBACK_MIN_OVERLAP` (default 0.5, 0 turns it off) sets how closely the spoken transcript must match the text. Set `OPENAI_REASONING_EFFORT` to an empty value only for a model that does not accept it. The `/provider/*` routes also read `OPENAI_MAX_TOKENS` for the answer length (default 1024 there, 256 on the old routes). The new feature must not fall back to the legacy environment key.

For new-feature local tests, use synthetic fakes and no real key. Do not paste keys into shell commands, files, CI variables, AI/chat, or fixtures. Staging key delivery awaits the approved backend contract.

## FloRouter and FloBench (the AI router)

FloRouter, called "the orchestrator" by the team, is a separate service in `florouter/`. Apps send an OpenAI-style chat request with `model: "auto"`. FloRouter applies hard rules, labels the task with a small classifier, picks the cheapest model whose benchmark score clears the quality bar, forwards the request through a LiteLLM proxy and returns the answer unchanged with `x-florouter-model` and `x-florouter-cause` headers. FloBench (`flobench/`) runs graded items against models and produces the score table the router reads. Built to the SRS "FloRouter, the FloLabs AI router" (14 Nov 2026); FR-n and NFR-n in the code refer to it.

Start with the [FloRouter and FloBench guide](docs/florouter/README.md): architecture, the client API, config files and policy keys, routing modes (`balanced`, `eco`), switching the classifier between local Qwen on Ollama and an API model by environment variable, adding a provider or model, running FloBench with API keys or offline, and known limits.

- Private requests (`metadata.private`) stay on models tagged `local`; provider keys live only in the LiteLLM proxy; the decision log holds no prompt text.
- FloRouter has its own `florouter/requirements.txt`; the `requirements.txt` above is for the perception service only.
- Offline tests use a fake LiteLLM and no key: `.venv-florouter\Scripts\python -m pytest tests/florouter tests/flobench -q`.
- Run locally: fill in `deploy/florouter/.env` from `.env.example`, then `docker compose up --build` in `deploy/florouter/`, or start LiteLLM and `python -m uvicorn florouter.main:app --port 8080` as the guide describes. Creating the environment needs approval under AGENTS.

Status: tested end to end on real providers (Groq, Cohere, Gemini) on 4 Dec 2026; nothing is deployed. The score table in `florouter/data/score_table.json` is measured by FloBench on 8 to 16 items per cell, so its pass rates are rough; see "Live test results" in the guide.

**MiniCPM-V 4.6 (draft only):** The opt-in `POST /minicpm/invoke` bridge uses the service key to send text or embedded images through FloRouter to its LiteLLM model alias. It is separate from the customer-key `/provider/invoke` flow. See [MiniCPM bridge design and test instructions](docs/minicpm-florouter-bridge.md). It is switched off: the route exists only with `MINICPM_ENABLED=true`, and the model entries stay commented out until the MiniCPM server exists. No GPU inference has been tested.

## Working with the team

See [CONTRIBUTING](CONTRIBUTING.md), [SECURITY](SECURITY.md), [test plan](docs/provider-integration/acceptance-tests.md), and [Discord announcement](docs/provider-integration/team-announcement.md).

Keep actual code separate from planned behavior. Preserve existing response fields until a compatibility change is agreed. Do not follow the archived full-platform plan or superseded AWS/identity ADRs. No automatic branch merge, commit, push, or deployment is authorized by the documents.
