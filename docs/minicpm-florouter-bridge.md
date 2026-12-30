# MiniCPM-V 4.6, Multi-modal Perception to FloRouter bridge

**Status (2026-12-30):** Implemented and switched off. Checked with the real LiteLLM 1.108.8 and a fake MiniCPM server, never with MiniCPM itself: the GPU server does not exist yet. **Do not merge until the GPU environment is chosen and the owner has approved the route** (see "Completion gates").

## The three switches

All are off, so deploying this code changes nothing.

| Switch | Where | Off means |
|---|---|---|
| `MINICPM_ENABLED=true` | environment of this service | the route `/minicpm/invoke` does not exist (404) |
| lines between the `minicpm` marks | `florouter/config/pool.yaml` | nobody can choose the model in FloRouter |
| lines between the `minicpm` marks | `deploy/florouter/litellm.config.yaml` | LiteLLM has no way to MiniCPM |

Switch the last two on together; a test fails when only one is on.

## Scope and architecture

`Multi-modal Perception POST /minicpm/invoke` → `FloRouter POST /v1/chat/completions` → `LiteLLM proxy` → `MiniCPM-V 4.6 vLLM server (pending)`.

FloRouter's `model: minicpm-v-4.6` is **explicit**, so it bypasses benchmark-based automatic selection and sends no fallback model list. Once switched on, the entry in `florouter/config/pool.yaml` lists the model, with `vision` but **not** `local`, because the hosting location has not been verified. FloBench scores must be measured before MiniCPM is eligible for *automatic* recommendations. The existing FloRouter policy and rules are unchanged.

**Separate flows:** This bridge uses a **FloRouter application key** and the current `MULTIMODAL_API_KEY` middleware on the new endpoint. It does not use a user's provider API key. It does not modify `/provider/invoke`, which has a separate signed-token, customer-key security and provider-selection contract; that route only accepts text generation and audio in this repository. Do not route customer-key MiniCPM requests through this new endpoint or change the signed-token interface without backend/lead approval.

## Request and response

`POST /minicpm/invoke` with `Authorization: Bearer <MULTIMODAL_API_KEY>` and `Content-Type: application/json`:

```json
{
  "text": "Describe this picture.",
  "image_data_url": "data:image/png;base64,<base64-encoded-image>",
  "private": false,
  "max_tokens": 256
}
```

Only `text` is mandatory. For text-only requests omit `image_data_url`. The image must be an embedded PNG, JPEG or WebP data URL. The endpoint **does not fetch arbitrary remote URLs** and does not accept audio/video. Limits: 16,384 text characters, 4 MiB decoded image, 6 MiB total request body, 1 MiB response, 1–1024 generated tokens. Extra request fields, e.g., alternate model, fallback list and direct provider URL, are rejected. Responses use the existing `PerceptionOutput` field names:

```json
{"result": "A bicycle on a road.", "model": "minicpm-v-4.6", "file_type": "image", "total_tokens": 212, "prompt_tokens": 201, "completion_tokens": 11}
```

The three token counts are the usage that MiniCPM reports, with the names of `/process`; a count it does not report is 0.

For text-only requests `file_type` is `text`. Errors are minimal allowlisted `{"error_code":"..."}` payloads; upstream bodies, keys, image contents, and exception details are not forwarded. No log or persistent cache is introduced by this bridge. The app's existing middleware rejects unauthorized callers **before reading** request bodies.

| Error | Status | When |
|---|---|---|
| `invalid_request`, `invalid_text`, `invalid_image`, `invalid_options` | 422 | the request breaks a rule above |
| `request_too_large` | 413 | more than 6 MiB |
| `minicpm_busy` | 429 | the limit below is reached, or the server says so |
| `minicpm_not_configured` | 503 | a setting is missing or wrong |
| `minicpm_unavailable`, `minicpm_timeout` | 503, 504 | FloRouter cannot be reached, or 45 seconds are over |
| `minicpm_upstream_rejected`, `minicpm_invalid_response`, `minicpm_model_mismatch` | 502 | an error, an unusable answer, or no proof that the MiniCPM entry answered |

**Limits:** at most 4 requests at once and 30 a minute, for each process of this service (`MINICPM_MAX_PARALLEL`, `MINICPM_MAX_PER_MINUTE`). This protects one small GPU. It is not a quota per user; that belongs to the backend.

**Time:** LiteLLM stops after 40 seconds and does not retry, the bridge stops after 45. So the GPU does not keep working for a caller who has left.

**What the model check proves:** that LiteLLM's MiniCPM entry answered and no fallback was used. LiteLLM writes its own model name into every answer, so nobody behind it can see which checkpoint the GPU server really runs. Check that once on the server.

The bridge forwards `stop_token_ids: [248044, 248046]`, documented for MiniCPM-V 4.6. LiteLLM 1.108.8 passes them and the image on unchanged.

## Configuration

### FloRouter and LiteLLM (separate deployment environment)

- `deploy/florouter/litellm.config.yaml`: the `minicpm-v-4.6` entry (`hosted_vllm/openbmb/MiniCPM-V-4.6`) is **commented out** until the server exists. Uncomment it only when both values below are set. LiteLLM 1.108.8 calls api.openai.com when `MINICPM_BASE_URL` is empty, whatever the provider prefix; `run_litellm.py` refuses to start like that. `hosted_vllm` is used and not `openai`, because `openai` also sends `OPENAI_API_KEY` to the MiniCPM server when `MINICPM_API_KEY` is empty.
- `MINICPM_BASE_URL`: MiniCPM inference server base URL, **including `/v1`**, e.g., `https://internal-model.example/v1`. This is unknown until hosting is decided.
- `MINICPM_API_KEY`: key for the hosted MiniCPM API, in LiteLLM's secret store or environment.
- `deploy/florouter/docker-compose.yml`: passes those two values to the LiteLLM container, with defaults that reach no one (`http://minicpm-not-configured.invalid/v1`, `not-configured`). Any other way of starting LiteLLM has neither protection, so check both values there.
- `FLOROUTER_APP_KEYS`: include a new `multimodal` application and distinct secure app key (configured out-of-band). Do not put keys in source.

### Multi-modal Perception service environment

- `MINICPM_ENABLED`: `true` opens the route after a restart. Anything else keeps it closed.
- `MULTIMODAL_API_KEY`: existing service-call authentication (not modified).
- `FLOROUTER_BASE_URL`: FloRouter's origin (no `/v1` suffix), e.g. `http://florouter:8080` in a private Compose network or an HTTPS origin for remote deployments.
- `FLOROUTER_APP_KEY`: its authorized FloRouter application key, distinct from the backend service key and the MiniCPM provider key.
- `FLOROUTER_APP_NAME`: application name corresponding to that key, default `multimodal`.

Plain HTTP is rejected for public hosts by the bridge. **Use HTTPS and private networking for deployment.** Do not use actual credentials or customer data in local tests. A request marked `private: true` is forwarded as such so FloRouter's existing `private_local_only` rule refuses it until the hosting location is verified and tags are approved. The bridge never silently downgrades a private request.

### Model facts and fallbacks

`context_window: 8192` in `florouter/config/pool.yaml` is a **provisional deployment example** (`--max-model-len 8192`), not the checkpoint's maximum. Reconcile with the chosen vLLM configuration before release. MiniCPM was moved below preexisting vision models in the pool to avoid accidental selection as the first image-capable default when FloRouter's current default model is ineligible.

## Local tests (synthetic, offline)

```bash
python -m pytest tests/florouter/test_minicpm_bridge.py -q
python -m pytest -q
```

The tests run the real Multi-modal Perception bridge and the real FloRouter app, substituting a mocked LiteLLM HTTP transport. They prove text/image JSON forwarding, explicit-model selection without fallbacks, service-key denial, private-model refusal, input limits, sanitized errors and response validation. The fake LiteLLM is **not** real LiteLLM or MiniCPM. `tests/test_minicpm_switch.py` starts the real service and checks the switch.

The full `/provider/invoke` regression suite needs the repository's pinned requirements (Python 3.11/3.12, including the OpenAI SDK). Run it before merging: `python -m unittest discover -s tests/provider_integration -p "test_*.py"`.

## Completion gates

1. **Open:** the owner approves the new company-key route and the limits, recorded in `docs/provider-integration/review-record.md`. This is **not** an approved replacement of T8.2 customer-key flow.
2. Confirm LiteLLM config startup with the selected inference endpoint, served model name, authentication and context limit.
3. Set `context_window` to the server's `--max-model-len`, switch the two entries on and restart LiteLLM and FloRouter.
4. Run the repository's complete pinned tests in a supported Python 3.11/3.12 environment.
5. **DO NOT MERGE UNTIL THE GPU ENVIRONMENT IS CHOSEN.** Deploying or modifying secrets requires explicit authorization under `AGENTS.md`.
6. Demo: `python scripts/minicpm_demo.py --base-url <this service>` sends one text and one image request (a made-up red square) through the whole chain. Record the answers, the model and the times.

### Primary references

- [MiniCPM-V 4.6 official vLLM guide](https://github.com/OpenSQZ/MiniCPM-V-CookBook/blob/main/deployment/vllm/minicpm-v4_6_vllm.md), OpenAI-compatible image `image_url` and stop IDs.
- [vLLM OpenAI-compatible server](https://docs.vllm.ai/en/stable/serving/openai_compatible_server.html).
- [LiteLLM configuration](https://docs.litellm.ai/docs/proxy/configs).
- Existing repo: `florouter/api/chat.py`, `florouter/engine.py`, `florouter/config/pool.yaml`, `deploy/florouter/litellm.config.yaml`, `api/service_auth.py`, `docs/provider-integration/technical-design.md` T8.2 contract.
