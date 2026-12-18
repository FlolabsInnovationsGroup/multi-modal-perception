# FloRouter

The FloLabs AI router. Apps send an OpenAI-style chat request with `model: "auto"`.
FloRouter picks the cheapest model that FloBrain's scores say is good enough for
that task, forwards the request through a LiteLLM proxy, and writes one decision
record.

Built to "SRS: FloRouter, the FloLabs AI router" (14 Nov 2026). Requirement IDs
(FR-n, NFR-n) in the code and tests refer to that document.

```
Apps ──> FloRouter ───────────────────────────────> LiteLLM proxy ──> model pool
         hard rules -> task label -> policy lookup   keys, fallbacks    local + cloud
                           ^                │
                    FloBrain score table    └──> decision log
```

FloBrain's scores pick the model. The classifier only labels the task: it returns
a task type, a difficulty and a confidence, and never a model name.

## Run it locally

Python 3.12. From the repository root:

```bash
py -3.12 -m venv .venv-florouter
```

```bash
.venv-florouter/Scripts/python -m pip install -r florouter/requirements.txt
```

FloRouter needs a LiteLLM proxy to call models. LiteLLM holds the provider keys;
FloRouter never sees them. Run LiteLLM from a pinned version in its own
environment (never 1.82.7 or 1.82.8):

```bash
py -3.12 -m venv .venv-litellm
```

```bash
.venv-litellm/Scripts/python -m pip install "litellm[proxy]==1.108.8"
```

Copy `deploy/florouter/.env.example` to `.env` in the repository root and fill in
the provider key, `LITELLM_MASTER_KEY`, `LITELLM_API_KEY` (same value) and
`FLOROUTER_APP_KEYS`. LiteLLM refuses to start with a missing or weak master key;
generate one with:

```bash
.venv-florouter/Scripts/python -c "import secrets; print('sk-' + secrets.token_hex(32))"
```

Then start the two services, each in its own terminal. LiteLLM does not read
`.env` by itself, so start it through the launcher, which loads `.env` and
checks the installed version against the banned list:

```bash
.venv-litellm/Scripts/python deploy/florouter/run_litellm.py
```

```bash
.venv-florouter/Scripts/python -m uvicorn florouter.main:app --port 8080
```

Or run both in containers: `docker compose up --build` in `deploy/florouter/`.

Send a request:

```bash
curl http://localhost:8080/v1/chat/completions -H "Authorization: Bearer <app key>" -H "Content-Type: application/json" -d "{\"model\": \"auto\", \"messages\": [{\"role\": \"user\", \"content\": \"Summarise: the meeting moved to Thursday.\"}], \"metadata\": {\"app\": \"flobrain\"}}"
```

The response is the model's response, unchanged, plus two headers:
`x-florouter-model` (the model that answered) and `x-florouter-cause` (why).

## The client API

`POST /v1/chat/completions`, OpenAI Chat Completions format, streaming included.

| Field | Required | Meaning |
|---|---|---|
| `model` | Yes | `auto` to route, or a model name to skip routing |
| `metadata.app` | Yes | Calling app, for spend and logs. Must match the key's app |
| `metadata.conversation_id` | No | Pins the conversation to its first routed model |
| `metadata.task_type` | No | Skips the classifier |
| `metadata.difficulty` | No | Used with `task_type`. Without it, `app_label_difficulty` applies |
| `metadata.private` | No | Anything but an explicit false (`false`, `0`, `"no"`, `"off"`, empty) limits the request to models tagged `local` |
| `metadata.mode` | No | Routing mode: `eco`, `balanced` (alias `normal`) or `max` (see below). Unknown names get a 400 listing the valid ones |

Other endpoints: `GET /v1/models` (lists `auto` and the pool), `GET /health`,
`GET /ready` (config versions, score-table state, LiteLLM version check, the routing modes, the effective classifier),
`POST /v1/route/suggest` (every pool model in the order the router would pick it in the requested
mode, with the reason; body `task_type`, optional `difficulty`, `mode` or `metadata.mode`, `limit`,
and optionally the request's `messages` and `metadata.private` so hard rules apply. With `messages`
and no `task_type` the classifier labels the prompt as chat would; otherwise it calls no model),
`GET /ui` (a test page: prompt, Eco/Normal/Max slider, auto-pilot on or off).

### Routing modes

`policy.yaml` names a default `mode` and a `modes` map. Each mode overrides only routing knobs:
`quality_bar`, `quality_bar_overrides` (replaced whole), `min_items`, `alt_task_rule`,
`confidence_threshold`, `hard_threshold` (the classifier's), `app_label_difficulty` and `pick`
(`cheapest`, or `best`: highest pass rate among models that clear the bar, ties to the cheaper). A request
picks a mode with `metadata.mode`; the effective policy is the base policy with that mode's
overrides, for that request only. Hard rules, privacy and everything else are the same in every
mode. The decision record logs `mode`. Shipped modes: `balanced` (the base values) and `eco`
(bar 0.75, no per-task bars, thin benchmark rows trusted, second task type ignored, difficulty
raised only when the classifier clearly says hard): the cheapest model that passes, accepting
more under-served answers; and `max` (`pick: best`: the best model for the cell, whatever it
costs). `mode_aliases` maps `normal` to `balanced`, so the UI slider reads Eco | Normal | Max.

Auto-pilot on `GET /ui`: on, the page sends `model: "auto"` with the mode and shows the routed
answer and decision (model, task type, difficulty, why). Off, it shows the top 5 from
`/v1/route/suggest` for the prompt and mode; clicking one sends the request to that model.

Other routing settings added in round 1 and 2: `min_items` (rows measured on fewer items are not
routable), `max_fallbacks`, `alt_task_rule` (`both`: a second plausible task type means the pick
must pass both cells; `primary`: ignore it), `other_task_route` (`default_model`, or `all_tasks`:
a request that fits no task type goes to the cheapest model whose mean pass rate over every task
at its difficulty meets the mean bar), and under `classifier`: `use_logprobs`, `hard_threshold`,
`max_concurrency`, `cache_size`.

## Config

Three versioned files in `florouter/config/`. FloRouter re-reads them when they
change, so nothing here needs a deploy. An invalid edit is ignored, the last good
copy stays in force, and a `config_invalid` alert fires.

| File | Holds |
|---|---|
| `rules.yaml` | Hard rules: vision, context window, private |
| `policy.yaml` | Quality bar, staleness limit, confidence threshold, default model, bypass switch, task list, classifier and signal settings |
| `pool.yaml` | Pool tags: which models are `local` or `vision`, and their context windows |

Deployment settings and secrets come from the environment; see
`deploy/florouter/.env.example`.

### The score table

FloBrain owns the score table and FloRouter only reads it: a JSON or CSV file, or
an http(s) URL, set by `score_table.source` in `policy.yaml` or
`FLOROUTER_SCORE_TABLE`. Columns are the SRS field list (`task_type`,
`difficulty`, `model`, `model_version`, `pass_rate`, `n_items`,
`cost_per_request_usd`, `latency_p50_ms`, `latency_p95_ms`, `grader`,
`tested_at`).

`florouter/data/score_table.json` is the default source. It was measured by
FloBench on the six pool models on 4 Dec 2026, with 8 to 16 items per cell, so
treat the pass rates as rough (about plus or minus 20 points). Its rows go
stale after `staleness_days` (30): re-run FloBench before then, or every model
becomes unroutable and all traffic goes to the default model.

`florouter/data/score_table.sample.json` holds **placeholder numbers, not
measurements**, for running without any API key (point `score_table.source` at
it). Regenerate it with:

```bash
.venv-florouter/Scripts/python -m florouter.tools.sample_scores
```

### Switching the classifier to a local Qwen3

The classifier is reached over an OpenAI-style endpoint, so moving from a hosted
model to a local Qwen3 is an edit to `classifier` in `policy.yaml`:

```yaml
classifier:
  base_url: http://localhost:11434/v1   # Ollama's OpenAI-style endpoint
  model: qwen3:4b                       # whichever size passes Gate B
  local: true                           # it now runs on FloLabs hardware
  system_suffix: /no_think              # thinking off (FR-13)
```

For vLLM, use its base URL and `extra_body: {chat_template_kwargs: {enable_thinking: false}}`.
`policy.yaml` has two commented presets under `classifier`: local Qwen3 through
Ollama, and an API model through LiteLLM.

While `local` is `false`, FloRouter never sends a private request's text to the
classifier. A private request without an app-supplied `task_type` then goes to
the default route among local models, with cause `classifier_failed`.

#### Choosing the classifier per deployment

These environment variables override the matching `classifier` field on every
config load, so a hot reload of `policy.yaml` keeps them. Unset or empty leaves
the file's value. An invalid value stops FloRouter at startup with a message
naming the variable.

| Variable | Overrides | Value |
|---|---|---|
| `FLOROUTER_CLASSIFIER_MODEL` | `model` | Model name, e.g. `qwen3:4b` or a LiteLLM model name |
| `FLOROUTER_CLASSIFIER_BASE_URL` | `base_url` | http(s) URL of an OpenAI-style endpoint; set but empty means "through the LiteLLM proxy" |
| `FLOROUTER_CLASSIFIER_API_KEY_ENV` | `api_key_env` | The *name* of the variable holding the endpoint's key, never the key |
| `FLOROUTER_CLASSIFIER_LOCAL` | `local` | `true`/`false`. `true` only on FloLabs hardware: private text is sent to it |
| `FLOROUTER_CLASSIFIER_LOGPROBS` | `use_logprobs` | `true`/`false` |
| `FLOROUTER_CLASSIFIER_TIMEOUT_MS` | `timeout_ms` | Whole milliseconds, above 0 |

Not every provider accepts the Qwen-oriented extras. When a classifier call
that carries log-probability fields or `extra_body` fields gets HTTP 400 or 422,
FloRouter retries it once without them, inside the same `timeout_ms`. If that
plain call succeeds, the endpoint and model are remembered (in memory, until
restart) and later calls skip the extras; the label then comes from the model's
stated difficulty. Timeouts and other errors are never retried: the request goes
to the default model as before. `system_suffix` is plain rubric text, so set it
to `""` for a non-Qwen model.

`GET /ready` shows the effective classifier under `classifier`: `model`, `via`
(`litellm`, or the base URL's host name only), `local`, `logprobs`,
`logprobs_unsupported`, `extra_body_unsupported` and `timeout_ms`. It never shows
a key, a key's variable name or the full URL.

## What gets logged

`florouter_data/decision_log.jsonl`: append-only, one JSON record per request,
with the SRS field list plus `detail`, `status`, `stream`, `private`,
`litellm_call_id` and `config_versions`. Prompt text is never written to it.

Causes: `routed`, `pinned`, `explicit`, `bypass`, `classifier_failed`,
`unknown_task`, `no_passing_model` (the SRS list), plus `rule_refused` (a hard
rule left no model) and `routing_error` (routing itself raised; the default model
was used).

Summarise the log:

```bash
.venv-florouter/Scripts/python -m florouter.report florouter_data/decision_log.jsonl
```

Alerts are `CRITICAL` log lines tagged `alert=<kind>`, also posted to
`FLOROUTER_ALERT_WEBHOOK` when set: `decision_log_write_failed`,
`fallback_rate_high`, `score_table_unreadable`, `config_invalid`,
`litellm_banned_version`.

## Tests

```bash
.venv-florouter/Scripts/python -m pytest tests/florouter
```

These use a fake LiteLLM and call no real model. Test names carry the
requirement they check (`test_fr17_...`, `test_nfr8_...`), and the Phase 2 and
Phase 3 failure drills from the SRS acceptance table are included.

`tests/florouter_contract` runs FloRouter against a real LiteLLM process with
canned answers, so it needs no provider key. Re-run it whenever the pinned
LiteLLM version changes; its docstring has the two commands.

`python -m florouter.tools.smoke --key <app key>` sends real requests through a
running FloRouter and prints which model answered each and why.

## Choices the SRS leaves open

These are decisions made here where the SRS is silent or two requirements pull
against each other. Each is one place in the code and easy to change.

- **Privacy holds on every path.** The SRS says a named model and the bypass
  switch skip hard rules, and that routing failures fall back to the default
  model. NFR-8 says private requests never leave local models. Where they
  conflict, NFR-8 wins: rules marked `always_enforced` in `rules.yaml` apply to
  named models, bypass and every fallback. If the default model is not allowed,
  the first allowed model in `pool.yaml` is used instead.
- **Fallbacks obey hard rules.** The runner-up and default model are sent to
  LiteLLM as fallbacks only if the hard rules allow them for that request.
- **Difficulty for an app-supplied task type.** The app may send
  `metadata.difficulty`. Without it, `app_label_difficulty` (default `hard`)
  applies.
- **Only routed turns pin a conversation.** A turn that fell back to the default
  model does not pin it.
- **Pins live in memory**, per process, with a TTL. More than one FloRouter
  instance needs a shared store.
- **Token counts are estimates** (characters / 4), used for the context-window
  rule and the classifier's input cut.

## Not built here

- **The FloBrain side**: benchmark runs that fill the score table (FR-22 to
  FR-24), scheduled re-tests (FR-25), and re-answering and grading shadow samples
  (FR-26). FloRouter stores the samples; FloBrain grades them.
- **The fine-tuned Qwen3 classifier** and the size comparison (FR-13, FR-14).
  Any OpenAI-style endpoint can serve as the classifier meanwhile.
- **The full FR-28 report.** `florouter.report` covers causes, fallback rate,
  spend and routing overhead. Spend against the one-model baseline, misroute
  rate and classifier accuracy need FloBrain's grades.
- **Per-app LiteLLM virtual keys and budgets** (FR-6) are a LiteLLM setup step:
  give LiteLLM a database, create one key per app, set
  `FLOROUTER_UPSTREAM_KEY_MODE=caller`, and use those keys in
  `FLOROUTER_APP_KEYS`.
- **JEV's real API.** The JEV signal is tested only against a stand-in service
  reached through LiteLLM's pass-through. Its request and response field names
  in `policy.yaml` are assumptions until the real API is confirmed.

## Optional signals

Both are off by default and switched in `policy.yaml` under `signals`. Each is a
hint handed to the classifier and written to the decision log. Neither picks a
model.

- **RouteLLM** runs locally as a library call: RouteLLM's published BERT router
  (`routellm/bert_gpt4_augmented`, about 1.1 GB, downloaded on first use). It
  needs `pip install torch transformers sentencepiece protobuf`, or the
  `routellm` package. It scores a prompt in about 50 ms on a laptop CPU.
- **JEV** is called through the LiteLLM proxy at `signals.jev.path`. It never
  receives a request marked private.

A signal should stay on only if it passes Gate C: classifier accuracy up by two
points or more on held-out prompts, with no added routing delay against NFR-1.
