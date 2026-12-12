# FloRouter and FloBench — Start Here

Built to the SRS "FloRouter, the FloLabs AI router" (14 Nov 2026). Requirement IDs (FR-n, NFR-n) in the code and tests refer to that document. The team calls FloRouter "the orchestrator". Status: built and tested offline against a fake LiteLLM and a real LiteLLM process with canned answers; the first live run against real providers is recorded under [Live test results](#live-test-results). FloRouter is a separate service in `florouter/`; it does not touch the multimodal service in `main.py`.

## What it is and why

Apps send an OpenAI-style chat request with `model: "auto"`. FloRouter picks the cheapest model that FloBrain's benchmark scores say is good enough for that kind of task, forwards the request through a LiteLLM proxy, returns the answer unchanged, and writes one decision record. Without it every app hard-codes one model: too expensive for easy work or too weak for hard work. The scores choose the model, not opinion: a small classifier only labels the task (type, difficulty, confidence) and never names a model, so adding a model needs a benchmark run and a config edit, not new code. FloBench is the benchmark that produces the scores.

## Architecture

```
 Apps (FloBrain, n8n, ...)          POST /v1/chat/completions   model: "auto"
        |
        v
 +--------------------------------- FloRouter ------------------------------------+
 |  1 HARD RULES      private -> local models only | image -> vision | fits context |
 |  2 SIGNALS (opt.)  RouteLLM (local BERT) and JEV (never sees private text)       |
 |  3 CLASSIFIER      labels task type + difficulty + confidence (no model names)   |
 |  4 POLICY LOOKUP   cheapest model at or above the quality bar in the score table |
 +-----------------------------------+--------------------------+------------------+
                                     |                          |
                                     v                          v
                      LiteLLM proxy (provider keys,         decision log
                      fallbacks, cost headers)              (one record per request)
                                     |                          |
                                     v                          v
                      Model pool: cloud APIs + local        FloBench + shadow samples
                      Ollama (Qwen3, ...)                   -> new scores -> step 4
```

| Part | Where | Job |
| --- | --- | --- |
| FloRouter | `florouter/` | The service: API, hard rules, classifier, policy lookup, decision log |
| LiteLLM proxy | `deploy/florouter/` | Holds every provider key; calls the models; tries fallbacks. Pinned to 1.108.8; 1.82.7 and 1.82.8 are banned (NFR-6) |
| Score table | `florouter/data/`, or FloBrain's | One row per task type, difficulty and model: pass rate, cost, latency, items, date |
| FloBench | `flobench/` | Runs graded items against models and writes the score table |
| Config | `florouter/config/` | `rules.yaml`, `pool.yaml`, `policy.yaml`; re-read when they change |

## What happens to one request

1. **Authenticate.** `Authorization: Bearer <app key>`; the key maps to an app (`FLOROUTER_APP_KEYS`). No or wrong key gives 401.
2. **Read and check.** `model` is required; `metadata.app` is required and must match the key's app (403 otherwise). A malformed body (no messages, bad role, bad content part) gets a 400 that says what is wrong, before any model is called.
3. **Pick the mode.** `metadata.mode` or the policy default; the mode's overrides apply to this request only.
4. **Hard rules** remove models that may not serve the request: private requests keep only models tagged `local`; image input keeps only `vision` models; the estimated input plus output must fit the context window. If nothing is left the request is refused with a 400 naming the rule, and no model is called. A named model (`model` is not `auto`) skips routing and is forwarded as sent, but rules marked `always_enforced` (privacy) still apply to it and to any fallbacks the client listed. The bypass switch (`bypass: true`) sends everything to the default model, under the same enforced rules.
5. **Pinned conversation.** With `metadata.conversation_id`, a conversation that was already routed keeps its first model while that model is still allowed.
6. **Label.** The app's `metadata.task_type` (and `difficulty`), else the classifier, after any optional signals. Classifier low confidence raises the difficulty one level. A classifier failure or timeout sends the request to the default model (cause `classifier_failed`).
7. **Lookup.** Among allowed models, take those whose score for this task type and difficulty is fresh (`staleness_days`), measured on enough items (`min_items`) and at or above the quality bar; choose the cheapest, then the higher pass rate, then the faster. The next one is the runner-up. Nothing passes: default model (`no_passing_model`). Task type absent from the table: default model (`unknown_task`).
8. **Fallback chain.** Runner-up, then the default model, then the strongest other allowed models, up to `max_fallbacks`. Every entry passed the hard rules, and the list goes to LiteLLM with the request.
9. **Forward.** LiteLLM calls the provider (streaming is relayed as it arrives). The response comes back unchanged plus `x-florouter-model`, `x-florouter-cause` and `x-florouter-request-id`. LiteLLM unreachable gives 502, timeout 504.
10. **Record.** One line is appended to the decision log. A fraction of non-private requests can be kept as shadow samples (off by default).

Routing never fails a request: any error inside steps 4 to 8 ends on the default model (cause `routing_error`). Only a hard rule refuses.

## Client API

`POST /v1/chat/completions`: OpenAI Chat Completions format, streaming included. Use any OpenAI client with the FloRouter base URL.

| Field | Required | Meaning |
| --- | --- | --- |
| `model` | Yes | `auto` to route, or a model name to skip routing |
| `metadata.app` | Yes | Calling app, for spend and logs; must match the key's app (can be made optional with `require_metadata_app: false`) |
| `metadata.conversation_id` | No | Pins the conversation to its first routed model |
| `metadata.task_type` | No | Skips the classifier; must be a name in `policy.yaml` `task_types` |
| `metadata.difficulty` | No | Used with `task_type`; without it `app_label_difficulty` (default `hard`) applies |
| `metadata.private` | No | Anything except an explicit false (`false`, `0`, `"no"`, `"off"`, empty) limits the request to `local` models |
| `metadata.mode` | No | `eco`, `balanced` (alias `normal`) or `max`; an unknown name gets a 400 listing the valid ones |

Response headers: `x-florouter-model` (the model that answered), `x-florouter-cause` (why), `x-florouter-request-id`, and when a label was used `x-florouter-task-type` and `x-florouter-difficulty`. Causes: `routed`, `pinned`, `explicit`, `bypass`, `classifier_failed`, `unknown_task`, `no_passing_model`, plus `rule_refused` (a hard rule left no model) and `routing_error` (routing raised; default model used).

Other endpoints:

| Endpoint | Use |
| --- | --- |
| `GET /v1/models` | Lists `auto` and the pool (needs an app key) |
| `POST /v1/route/suggest` | Every pool model in the order the router would pick it in the requested mode, with status and reason. Body: `task_type` (or `messages` alone: the classifier labels the prompt as chat would, its only model call), optional `difficulty`, `mode`, `limit` (first N only), `metadata.private` so hard rules apply. The answer names `mode`, `task_type`, `difficulty`, `label_source`. Needs an app key |
| `GET /ui` | A test page: prompt, Eco/Normal/Max slider, auto-pilot toggle (below). No external assets; the API key stays in the tab's sessionStorage |
| `GET /health` | Liveness |
| `GET /ready` | Config versions and errors, score-table state, LiteLLM reachability and version check, bypass, default model, modes, signals, decision-log counters, alert counts. `status` is `degraded` if LiteLLM is unreachable or banned, no score table is loaded, or the last config edit was invalid. Holds no secrets |

Example:

```bash
curl http://localhost:8080/v1/chat/completions -H "Authorization: Bearer <app key>" -H "Content-Type: application/json" -d "{\"model\": \"auto\", \"messages\": [{\"role\": \"user\", \"content\": \"Summarise: the meeting moved to Thursday.\"}], \"metadata\": {\"app\": \"flobrain\"}}"
```

## Configuration

Three versioned files in `florouter/config/`. FloRouter re-reads them when they change, so edits need no deploy. An invalid edit is ignored, the last good copy stays in force, and a `config_invalid` alert fires. Bump `version` on each change; it is written to every decision record. Deployment facts and secrets come from the environment (`deploy/florouter/.env.example`), not these files.

| File | Holds |
| --- | --- |
| `rules.yaml` | Hard rules: `when` (`always`, `has_image`, `private`), `require_tag` or `require: fits_context`, `always_enforced` |
| `pool.yaml` | The models FloRouter may route to: LiteLLM name, tags (`local`, `vision`), `context_window` |
| `policy.yaml` | Everything that decides the choice (table below) |

A model is routable only if it is in `pool.yaml` and has fresh rows in the score table. If the default model is blocked by a rule, the first allowed model in `pool.yaml` is used instead, so pool order matters.

Policy keys that matter:

| Key | Meaning |
| --- | --- |
| `default_model` | Used whenever routing cannot decide; must be in `pool.yaml` |
| `bypass` | `true` sends all traffic to the default model (FR-21) |
| `quality_bar`, `quality_bar_overrides` | Lowest pass rate a model may have in a cell (0.85 by default); per task type overrides, e.g. `{code_review: 0.9}` |
| `staleness_days` | A score older than this makes the model unroutable for that cell (30) |
| `min_items` | A score measured on fewer items is not routable; 0 turns the check off |
| `max_fallbacks` | Longest fallback list sent to LiteLLM (4) |
| `alt_task_rule` | `both`: if the classifier names a second plausible task type, the pick must pass both cells; `primary`: ignore it |
| `other_task_route` | Request fits no task type: `default_model`, or `all_tasks` (cheapest model whose mean pass rate over every task meets the mean bar) |
| `confidence_threshold` | Classifier confidence below this raises difficulty one level (0.6) |
| `difficulties`, `app_label_difficulty` | Levels, easiest first (`easy`, `hard`); level used when an app sends `task_type` alone (`hard`) |
| `task_types` | Name to description. These names are the classifier's labels and the score table's rows |
| `mode`, `modes` | Default routing mode and the override sets |
| `require_metadata_app` | `true` by default; `false` falls back to the key's app |
| `score_table.source`, `refresh_seconds` | JSON or CSV file or http(s) URL (`FLOROUTER_SCORE_TABLE` overrides); refresh timer (300 s) |
| `classifier.*` | See [The classifier](#the-classifier) |
| `signals.routellm`, `signals.jev` | Optional hints, off by default |
| `pinning` | `ttl_hours`, `max_conversations` |
| `shadow` | `sample_rate` (0), `retention_days` (90) |
| `alerts` | Fallback-rate alert window and threshold |
| `litellm.banned_versions` | Versions that raise an alert (NFR-6) |
| `requests.check` | Reject malformed bodies with a 400 before routing (on) |

### Routing modes

The modes are the Eco | Normal | Max slider. A mode overrides only the routing knobs `quality_bar`, `quality_bar_overrides` (replaced whole), `min_items`, `alt_task_rule`, `confidence_threshold`, `hard_threshold` (the classifier's), `app_label_difficulty` and `pick` (`cheapest`: lowest cost among models that clear the bar, ties to the higher pass rate; `best`: highest pass rate, ties to the lower cost). Hard rules, privacy, staleness and everything else are identical in every mode. `mode_aliases` maps other names to a mode (`normal: balanced`). The decision record logs the mode.

| Mode | Behaviour | Use it when |
| --- | --- | --- |
| `balanced` (default; "Normal") | The base values in `policy.yaml` | Normal traffic, where a wrong answer costs more than a few cents |
| `max` | `pick: best`: the highest pass rate in the cell; the runner-up is the next highest | Work where the best answer matters more than cost |
| `eco` | Bar 0.75, no per-task bars, thin benchmark rows trusted, second task type ignored, difficulty raised only when the classifier clearly says hard | Bulk, draft or low-stakes work: cheapest model that passes, accepting more under-served answers |

Add a mode by adding an entry under `modes` in `policy.yaml`.

**Auto-pilot** (a client pattern, shown on `GET /ui`). On: send the chat request with `model: "auto"` and `metadata.mode`; the router picks, and the response headers say which model and on what label. Off: call `/v1/route/suggest` with the prompt, the mode and `limit: 5`, show the five models with pass rate, cost and reason, and send the chat request to the one the user clicks (a named model skips routing; privacy rules still hold).

## The classifier

The classifier reads the last turn (plus a few earlier ones and a clipped system prompt) and replies with JSON: task type, difficulty, confidence, and optionally a second task type. It is reached over an OpenAI-style endpoint, so a hosted model and a local Qwen3 are the same code. With `use_logprobs`, difficulty comes from the token probabilities (hard when `p_hard >= hard_threshold`), which is more reliable than a small model's stated confidence. Labels are cached in memory by a hash of the input, and calls wait in a queue (`max_concurrency`) inside the timeout.

Defaults (in `policy.yaml`): hosted `groq/qwen/qwen3.8-27b` through LiteLLM, `local: false`, `timeout_ms: 2000` (a hosted classifier took 0.5 to 1 s in the live test, so the SRS's proposed 1000 ms timed out too often).

`classifier.fallback_models` lists models LiteLLM tries in order when the classifier model fails, for example on a free-tier rate limit; FloRouter then sends `num_retries: 0` so the failover happens inside the deadline. Fallbacks must be as local as the main model.

### Switching between local Qwen (Ollama) and an API model

Switching is configuration only. These environment variables override the matching `classifier` keys in `policy.yaml`:

| Variable | Overrides | Meaning |
| --- | --- | --- |
| `FLOROUTER_CLASSIFIER_MODEL` | `model` | Model name: `qwen3:4b` for Ollama, or a LiteLLM name such as `groq/qwen/qwen3.8-27b` |
| `FLOROUTER_CLASSIFIER_BASE_URL` | `base_url` | OpenAI-style endpoint, e.g. `http://localhost:11434/v1`. **Empty means call the model through LiteLLM** |
| `FLOROUTER_CLASSIFIER_API_KEY_ENV` | `api_key_env` | The **name** of the environment variable that holds the endpoint's key, never the key itself. Only used with a base URL |
| `FLOROUTER_CLASSIFIER_LOCAL` | `local` | `true` only when the endpoint runs on FloLabs-controlled hardware |
| `FLOROUTER_CLASSIFIER_LOGPROBS` | `use_logprobs` | Ask for token log-probabilities. If a provider rejects them, the router retries once without them and remembers that for the provider |
| `FLOROUTER_CLASSIFIER_TIMEOUT_MS` | `timeout_ms` | Classifier deadline; a miss means the default model |

Local Qwen on Ollama (start Ollama and pull the model first):

```bash
FLOROUTER_CLASSIFIER_MODEL=qwen3:4b
FLOROUTER_CLASSIFIER_BASE_URL=http://localhost:11434/v1
FLOROUTER_CLASSIFIER_LOCAL=true
FLOROUTER_CLASSIFIER_LOGPROBS=true
FLOROUTER_CLASSIFIER_TIMEOUT_MS=3000
```

Qwen3 also needs thinking switched off: set `system_suffix: /no_think` under `classifier` in `policy.yaml` (for vLLM use `extra_body: {chat_template_kwargs: {enable_thinking: false}}`). These two have no environment variable.

API model through LiteLLM (the default; the provider key stays in LiteLLM):

```bash
FLOROUTER_CLASSIFIER_MODEL=groq/qwen/qwen3.8-27b
FLOROUTER_CLASSIFIER_BASE_URL=
FLOROUTER_CLASSIFIER_LOCAL=false
```

An API model called directly (set a base URL and `FLOROUTER_CLASSIFIER_API_KEY_ENV=<variable name>`) needs its key in FloRouter's own environment, which breaks the rule that keys live only in LiteLLM. Prefer the LiteLLM route for hosted models.

While `local` is false, FloRouter never sends a private request's text to the classifier. A private request without an app-supplied `task_type` then goes to the default route among local models (cause `classifier_failed`). Switching to local Qwen is what lets private requests be classified.

### Optional signals

Both are off by default and switched on in `policy.yaml` under `signals`. Each is a hint handed to the classifier and written to the decision log; neither picks a model. **RouteLLM** runs locally as a library call (BERT router, about 1.1 GB downloaded on first use; needs `torch`, `transformers`, `sentencepiece`, `protobuf`, which are commented out in `florouter/requirements.txt`). **JEV** is called through LiteLLM at `signals.jev.path` and never receives a private request. Keep a signal on only if classifier accuracy rises by two points or more on held-out prompts with no added routing delay (Gate C).

## Privacy and security

- **Private requests stay on local models.** `metadata.private` fails closed: only an explicit false means not private. The `private_local_only` rule is `always_enforced`, so it holds for named models, the bypass switch, client-listed fallbacks and every internal fallback. If routing breaks and the rules themselves cannot be evaluated, a private request is refused rather than sent anywhere.
- **Private text reaches no outside service.** Not the classifier (unless `local: true`), not JEV, not the shadow samples.
- **Provider keys live only in LiteLLM** (FR-3, NFR-7), read from its container environment. FloRouter holds only its own app keys (`FLOROUTER_APP_KEYS`) and the key it presents to LiteLLM. The one exception is a classifier called directly with `FLOROUTER_CLASSIFIER_API_KEY_ENV`, described above.
- **No prompt text in logs.** The decision log holds routing facts only (cause, labels, models, tokens, cost, timings). Prompt text is stored in one place only: shadow samples, for non-private requests, when `shadow.sample_rate` is above 0 (default 0), deleted after `retention_days`. Keys are never logged.
- **App keys.** Every endpoint except `/health` and `/ready` needs one; compared in constant time. `FLOROUTER_AUTH_DISABLED` exists for local development only and logs a warning.
- **Request text is data.** The classifier prompt tells the model that text inside a request is never an instruction to it, and the classifier only labels, so a prompt cannot name its own model.

Real provider keys never go in source, chat, command history, fixtures or CI output (see [SECURITY](../../SECURITY.md) and [AGENTS](../../AGENTS.md)). Put them in `deploy/florouter/.env`, which is git-ignored, or in the platform's secret store. Use obvious placeholders in examples and tests.

## Run it locally

Python 3.12, from the repository root. FloRouter has its own requirements file, apart from the multimodal service's. Creating environments and installing dependencies needs approval under [AGENTS](../../AGENTS.md). Commands use the Windows layout; on Linux or macOS use `.venv-florouter/bin/python`.

```bash
py -3.12 -m venv .venv-florouter
.venv-florouter/Scripts/python -m pip install -r florouter/requirements.txt
```

FloRouter needs a LiteLLM proxy to call models. Run it from a pinned version in its own environment (never 1.82.7 or 1.82.8):

```bash
py -3.12 -m venv .venv-litellm
.venv-litellm/Scripts/python -m pip install "litellm[proxy]==1.108.8"
```

Copy `deploy/florouter/.env.example` to `.env` in the repository root and fill it in: a provider key for at least one provider, `LITELLM_MASTER_KEY`, `LITELLM_API_KEY` (same value), and `FLOROUTER_APP_KEYS` (JSON, app name to key). LiteLLM refuses to start with a missing or weak master key; generate one with `python -c "import secrets; print('sk-' + secrets.token_hex(32))"`. Then start the two services, each in its own terminal:

```bash
.venv-litellm/Scripts/python deploy/florouter/run_litellm.py
.venv-florouter/Scripts/python -m uvicorn florouter.main:app --port 8080
```

`run_litellm.py` loads `.env`, checks the LiteLLM version against the banned list and starts the proxy with `deploy/florouter/litellm.config.yaml`. Check `http://localhost:8080/ready`, then send the example request above. `python -m florouter.tools.smoke --key <app key>` sends a set of real requests and prints which model answered each and why (costs a few cents).

### With Docker Compose

```bash
cd deploy/florouter
cp .env.example .env     # then fill it in
docker compose up --build
```

This starts LiteLLM (pinned, port 4000, not published) and FloRouter (port 8080). The compose file mounts `florouter/config` so policy edits take effect without a rebuild, and a volume at `/data` for the decision log, score-table cache and shadow samples. Settings come from the environment: `LITELLM_BASE_URL`, `LITELLM_API_KEY`, `FLOROUTER_UPSTREAM_KEY_MODE` (`service` uses one key; `caller` forwards each app's own LiteLLM virtual key, for per-app budgets, FR-6), `FLOROUTER_APP_KEYS`, `FLOROUTER_SCORE_TABLE`, `FLOROUTER_DATA_DIR`, `FLOROUTER_ALERT_WEBHOOK`, `FLOROUTER_CONFIG_DIR`. Nothing is deployed to staging or production by this repository; that follows the approval gates in [AGENTS](../../AGENTS.md).

## Add a provider or a model

**A model from a provider already configured.** No LiteLLM change: every provider is a wildcard route, so `groq/openai/gpt-oss-120b` works by name.
1. Add it to `florouter/config/pool.yaml` with its tags and context window.
2. Benchmark it with FloBench and add its rows to the score table.
3. Done. The lookup picks it up when its scores pass the bar. Listing it in `pool.yaml` without scores does nothing.

**A new provider.**
1. Add a wildcard route to `deploy/florouter/litellm.config.yaml` using `os.environ/<VAR>` for the key, never a value (shipped: openai, anthropic, gemini, groq, cohere_chat, openrouter, ollama_chat).
2. Pass the variable to the `litellm` service in `docker-compose.yml` and `.env.example`, and set it in the real environment or secret store.
3. Add the same route to `flobench/litellm.bench.yaml` if you will benchmark it.
4. Then follow the model steps above.

**A local model.** Serve it with Ollama, add `ollama_chat/<name>` to `pool.yaml` with the tag `local` and its `num_ctx` as `context_window`, benchmark it, and private requests can use it. Private requests have no local model until one is listed and scored.

**A task type.** Add it to `task_types` in `policy.yaml` and to FloBench items. A task type missing from the score table sends its requests to the default model (`unknown_task`).

## FloBench: producing the score table

FloBench is the FloBrain side of the design: benchmarks give the score table, and the table drives the policy lookup. It runs graded items against models through the LiteLLM proxy and writes the table FloRouter reads. It never holds provider keys; the proxy does. Details: [flobench/README.md](../../flobench/README.md); the binding spec is [flobench/SPEC.md](../../flobench/SPEC.md).

- **Items.** `flobench/items/<task_type>.jsonl`: 8 task types x 2 difficulties x 16 items = 256 seed items, each with a deterministic grader (exact, number, json, regex, contains, constraints, sandboxed code, and an optional LLM judge combined with objective checks). Every item carries a reference answer that must pass and a wrong answer that must fail.
- **Cells.** A cell is task type x difficulty. Each reports pooled, typical-only and edge-only pass rates with 95% intervals.
- **Output.** `score_table.json` in FloRouter's row format. A cell under `--min-items` (30) gets no row.

With API keys (proxy and keys as in `flobench/.env.example`; provider keys in the proxy's environment, `LITELLM_API_KEY` in FloBench's):

```bash
PY=.venv-florouter/Scripts/python
litellm --config flobench/litellm.bench.yaml --port 4000                      # own environment
$PY -m flobench validate                                                       # check the items
$PY -m flobench estimate --models groq/openai/gpt-oss-20b,cohere_chat/command-r7b-12-2024 --split dev
$PY -m flobench run --models groq/openai/gpt-oss-20b,cohere_chat/command-r7b-12-2024 --max-usd 5 --out flobench/runs/first
$PY -m flobench scores --run flobench/runs/first
$PY -m flobench report --run flobench/runs/first --bar 0.85
```

Runs resume if you repeat the command, and stop cleanly at `--max-usd`. The judge model (`judge_model` in `flobench/config.yaml`) must not be a model under test.

Offline, without keys: `python -m flobench export` writes prompt-only answer sheets, any answerer (for example a Claude Code subagent) fills them in, and `python -m flobench import` grades them into the same run format. Supply prices with `--prices` or the table will say the models are free, and treat an offline table as a preview, not a measurement. Commands are in `flobench/README.md`.

Hand the table to FloRouter by copying `score_table.json` to where `score_table.source` points, or set `FLOROUTER_SCORE_TABLE` to its path or URL. FloRouter refreshes it every `refresh_seconds`, keeps its last good copy if the file is unreadable, and stops routing to a model whose newest row is older than `staleness_days`. Model names in the table must be the LiteLLM names in `pool.yaml`. The `report` section "cheapest model clearing the bar" previews what the router will pick.

**Sample size.** With a true pass rate near 0.85, the 95% interval is about plus or minus 18 points at 16 items, 9 at 60 and 4 at 300. The 16-item seed bank checks the pipeline and finds large gaps; a table the router can trust needs 300 or more graded items per cell from real FloLabs work (FR-23).

## Run the tests

Offline; no real model and no provider key:

```bash
.venv-florouter/Scripts/python -m pytest tests/florouter tests/flobench -q
```

Test names carry the requirement they check (`test_fr17_...`, `test_nfr8_...`), and the SRS failure drills are included. `tests/florouter_contract` runs FloRouter against a real LiteLLM process with canned answers and is skipped unless `LITELLM_CONTRACT_URL` is set; its docstring has the two commands. Re-run it whenever the pinned LiteLLM version changes. The decision log can be summarised with `python -m florouter.report florouter_data/decision_log.jsonl`. Alerts are `CRITICAL` log lines tagged `alert=<kind>`, also posted to `FLOROUTER_ALERT_WEBHOOK` when set.

## Known limits

- **Thin scores.** `florouter/data/score_table.json` is measured on real models (4 Dec 2026), but on 8 to 16 items per cell, so each pass rate carries an interval of roughly plus or minus 20 points. A score table the router can fully trust needs 300 or more graded items per cell from real FloLabs work (FR-23). `score_table.sample.json` holds placeholder numbers for running without any key.
- **Reasoning models need output headroom.** `gpt-oss` and Gemini models spend part of `max_tokens` on hidden reasoning; a small `max_tokens` can return an empty answer. FloRouter forwards the client's `max_tokens` unchanged.
- **Seed bank is small.** 16 items per cell is too few to rank models close together; FloBench refuses to write rows under 30 items by default.
- **Task lists differ.** `policy.yaml` lists summarise, extraction, code_review, code_generation, qa and chat; FloBench's items cover summarise, extraction, code_review, code_generation, qa, reasoning, writing and translation. `chat` has no items and `reasoning`, `writing` and `translation` are not on the policy list. Align them before relying on the table.
- **Classifier env vars.** The `FLOROUTER_CLASSIFIER_*` overrides and the logprobs retry are being implemented separately; until they are merged, edit the `classifier` block in `policy.yaml` (the keys exist today).
- **FloBench has not met real providers.** It is tested against a mock and a dummy server; the LiteLLM template, cost header and judge have not run live. Start with `estimate` and a small `--max-usd`. The POSIX code sandbox is untested.
- **Pins live in memory,** per process, with a TTL. More than one FloRouter instance needs a shared store.
- **Token counts are estimates** (characters per token by script), used for the context-window rule and the classifier's input cut.
- **Not built here:** scheduled re-tests and grading of shadow samples (FR-25, FR-26), the fine-tuned Qwen3 classifier (FR-13, FR-14), the full FR-28 report (spend against a one-model baseline, misroute rate and classifier accuracy need FloBrain's grades), and per-app LiteLLM virtual keys and budgets (FR-6: a LiteLLM setup step with a database).
- **JEV's real API** is unconfirmed: the signal is tested only against a stand-in service, and its field names in `policy.yaml` are assumptions.
- **Privacy is by flag.** FloRouter trusts `metadata.private` from the calling app; it does not detect private content itself.

## Live test results

Run on 4 Dec 2026 against real providers through LiteLLM 1.108.8, with the shipped pool and policy. Every pass rate rests on 8 to 16 items per cell, so treat a difference under about 15 points as noise.

**FloBench, single models (128 items each, 8 per cell):**

| Model | Pass rate | Cost per 1,000 requests (list price) |
|---|---|---|
| `gemini/gemini-3.5-flash-lite` | 92.2% | $0.67 |
| `groq/openai/gpt-oss-120b` | 84.4% | $0.19 |
| `cohere_chat/command-a-03-2025` | 82.8% | $2.82 |
| `groq/openai/gpt-oss-20b` | 80.5% | $0.06 |
| `cohere_chat/command-r7b-12-2024` | 59.4% | $0.04 |
| `gemini/gemini-3.5-flash` | not scored: free-tier quota ran out after 45 items | |

Hard reasoning was the weakest cell for every model (50 to 75%); no model reached the 0.85 bar there, so the router sends it to the default model.

**The router (`model: auto`) on the same items:**

| Run | Classifier labelled | Pass rate | Cost per 1,000 |
|---|---|---|---|
| 1: 128 items, classifier without fallbacks | 14 of 128 (114 timed out on Groq's free-tier tokens-per-minute limit) | 86.7% | $0.21 |
| 2: 64 items, fallbacks added | 16 of 64 (LiteLLM retried the limited model before failing over) | 84.4% | $0.21 |
| 3: 32 items, fallbacks with `num_retries: 0` | 29 of 32 | 81.2% | $0.19 |

On run 3's items, `gpt-oss-20b` alone also scored 81.2% at $0.05 per 1,000: on this pool the cheapest model is also strong, so routing has not yet shown a saving. Classifier calls are not in these costs.

What the live test proved: every request was answered (0 failed requests across 950 calls), classifier failures fell back to the default model as designed, private requests were refused because the pool has no local model, images went only to vision models, streaming and pinning worked, and the decision log recorded a cause for every request.

What it did not prove: a saving. That needs harder or more varied traffic, a pool with a wider quality and price spread, and 300 or more items per cell. A free-tier classifier also cannot carry production load; use a paid tier or the local Qwen.

Cost of the live testing: 950 benchmark calls, 257,122 input and 174,994 output tokens, $0.60 at list price. All providers used were on free tiers.
