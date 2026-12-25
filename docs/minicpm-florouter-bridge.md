# MiniCPM-V 4.6, Multi-modal Perception to FloRouter bridge

**Status:** Local, opt-in implementation with mocked upstream tests. **Do not merge or deploy until GPU/inference environment and the application-key configuration are reviewed.** This is not evidence of successful MiniCPM inference on a GPU.

## Scope and architecture

`Multi-modal Perception POST /minicpm/invoke` → `FloRouter POST /v1/chat/completions` → `LiteLLM proxy` → `MiniCPM-V 4.6 vLLM server (pending)`.

FloRouter's `model: minicpm-v-4.6` is **explicit**, so it bypasses benchmark-based automatic selection and sends no fallback model list. `florouter/config/pool.yaml` provides discoverability, with `vision` but **not** `local`, because the hosting location has not been verified. FloBench scores must be measured before MiniCPM is eligible for *automatic* recommendations. The existing FloRouter policy and rules are unchanged.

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
{"result": "A bicycle on a road.", "model": "minicpm-v-4.6", "file_type": "image"}
```

For text-only requests `file_type` is `text`. Errors are minimal allowlisted `{"error_code":"..."}` payloads; upstream bodies, keys, image contents, and exception details are not forwarded. No log or persistent cache is introduced by this bridge. The app's existing middleware rejects unauthorized callers **before reading** request bodies.

The bridge forwards `stop_token_ids: [248044, 248046]`, documented for MiniCPM-V 4.6. LiteLLM 1.108.8 keeps these fields (checked in the PR #38 review with fake keys and no internet).

## Configuration

### FloRouter and LiteLLM (separate deployment environment)

- `deploy/florouter/litellm.config.yaml`: the `minicpm-v-4.6` entry (upstream `openai/openbmb/MiniCPM-V-4.6`) is **commented out** until the server exists. With `MINICPM_BASE_URL` and `MINICPM_API_KEY` empty, LiteLLM 1.108.8 sends the text and image to api.openai.com with `OPENAI_API_KEY`; with only the key empty, it sends `OPENAI_API_KEY` to the MiniCPM server. Uncomment it only when both values are set. Until then FloRouter requests for `minicpm-v-4.6` fail at LiteLLM instead of reaching anyone.
- `MINICPM_BASE_URL`: MiniCPM inference server base URL, **including `/v1`**, e.g., `https://internal-model.example/v1`. This is unknown until hosting is decided.
- `MINICPM_API_KEY`: key for the hosted MiniCPM API, in LiteLLM's secret store or environment.
- `deploy/florouter/docker-compose.yml`: passes those two values to the LiteLLM container, with defaults that reach no one (`http://minicpm-not-configured.invalid/v1`, `not-configured`). These defaults only protect the Compose deployment; `run_litellm.py` reads the environment directly, so keep the entry commented out until both values are set.
- `FLOROUTER_APP_KEYS`: include a new `multimodal` application and distinct secure app key (configured out-of-band). Do not put keys in source.

### Multi-modal Perception service environment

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

The tests run the real Multi-modal Perception bridge and the real FloRouter app, substituting a mocked LiteLLM HTTP transport. They prove text/image JSON forwarding, explicit-model selection without fallbacks, service-key denial, private-model refusal, input limits, sanitized errors and response validation. The fake LiteLLM is **not** real LiteLLM or MiniCPM.

The full `/provider/invoke` regression suite needs the repository's pinned requirements (Python 3.11/3.12, including the OpenAI SDK). Run it before merging: `python -m unittest discover -s tests/provider_integration -p "test_*.py"`.

## Completion gates

1. Review new endpoint and company-key authorization with the relevant backend/lead owners. This is **not** an approved replacement of T8.2 customer-key flow.
2. Confirm LiteLLM config startup with the selected inference endpoint, served model name, authentication and context limit.
3. Uncomment the LiteLLM entry only with both MiniCPM values set, then confirm vLLM receives the image input after **both** FloRouter and LiteLLM and does not redirect or fall back silently. (Stop token IDs are confirmed kept by LiteLLM 1.108.8.)
4. Run the repository's complete pinned tests and security suite in a supported Python 3.11/3.12 environment.
5. Draft PR #38, **DO NOT MERGE UNTIL GPU ENVIRONMENT IS CHOSEN**. Deploying or modifying secrets requires explicit authorization under `AGENTS.md`.
6. Once hosted, make one real request through Multi-modal Perception → FloRouter → LiteLLM → MiniCPM and record the model ID, answer and errors without exposing private data or secrets.

### Primary references

- [MiniCPM-V 4.6 official vLLM guide](https://github.com/OpenSQZ/MiniCPM-V-CookBook/blob/main/deployment/vllm/minicpm-v4_6_vllm.md), OpenAI-compatible image `image_url` and stop IDs.
- [vLLM OpenAI-compatible server](https://docs.vllm.ai/en/stable/serving/openai_compatible_server.html).
- [LiteLLM configuration](https://docs.litellm.ai/docs/proxy/configs).
- Existing repo: `florouter/api/chat.py`, `florouter/engine.py`, `florouter/config/pool.yaml`, `deploy/florouter/litellm.config.yaml`, `api/service_auth.py`, `docs/provider-integration/technical-design.md` T8.2 contract.
