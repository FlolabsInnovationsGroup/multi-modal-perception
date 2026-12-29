# Memory routes

For whoever connects these routes to the FloBrain backend. Code: `memory/` (logic) and `api/memory_routes.py` (routes).

**What this is.** Text goes in, checked memory candidates, rankings, summaries and chat context come out. Nothing is stored here. **The backend checks permission, asks the user for approval, and saves.**

**State, 2026-12-29.** Tested offline with a fake AI and invented data. Not tested with the real model, so quality is not known yet.

## Common rules

- Every route needs `Authorization: Bearer <MULTIMODAL_API_KEY>`.
- JSON in and out. Unknown fields and wrong types are refused: `"false"` is not `false`.
- Text goes to OpenAI with the service's own key (`OPENAI_API_KEY`, `OPENAI_MODEL`). `/memory/history` uses no AI.
- `total_tokens` in an answer is what the request cost.
- Calls run one after another. Use a background job and a long timeout for `extract`, `import`, `capture` and `summarise`.
- Limits: 1 MB and 50 pieces of about 1,500 tokens per request. All numbers are in `memory/settings.py`; `MEMORY_MAX_REQUEST_KB` and so on change them.

Errors are `{"detail", "code", "retryable"}` and never repeat the request:

| Status | `code` | Try again? |
|---|---|---|
| 401 | none; answered by the key check as `{"detail"}` | no |
| 403 | `not_allowed`: the policy forbids sending this text. Nothing was sent | no |
| 413 | `too_large` | with less text |
| 422 | `invalid_request` | no |
| 502 | `invalid_output`: the AI gave no usable answer | no |
| 503 | `model_unavailable` | yes, later |
| 503 | `not_configured`: the service has no OpenAI key | no |

## Shared parts of a request

```json
"policy": {"allow_external_extraction": true, "require_review": true,
           "default_sensitivity": "normal", "allow_new_spaces": true}
```

Only `allow_external_extraction` is required. `private_only` text is never sent.

```json
"spaces": [{"key": "work", "description": "projects, colleagues"}]
```

The user's **approved** spaces. Without the field, the seven starter spaces are used. A space the AI proposes comes back with `space_is_new: true`; create it only after the user says yes.

Roles are `user`, `assistant`, `system`, `tool` or `unknown`. Ids must be unique within a request.

## Routes

### `POST /memory/extract`

Pasted text or notes.

```json
{"records": [{"record_id": "paste:1", "provider": "other",
              "messages": [{"message_id": "1", "role": "user", "text": "I prefer Python."}]}],
 "policy": {"allow_external_extraction": true}}
```

Answer: `drafts`, `chunks_total`, `chunks_failed`, `rejected_candidates`, `new_spaces`, `diagnostics`, `total_tokens`. With `chunks_failed` above 0, some text was not read; the drafts are still good.

A draft has `kind`, `subject`, `predicate`, `value`, `language`, `claim_type`, `confidence`, `evidence`, `tags`, `requires_review`, `recommended_action`, `dedup_key`, `space`, `space_is_new`. Each evidence item has a `quote` that is exactly `text[span_start:span_end]` of that message, counted in Unicode characters.

### `POST /memory/import`

Exported conversations. Same as `extract`, plus `excluded` (conversation ids the user left out) and `health_consent` (the user agreed to send health details).

Messages with passwords, keys or card numbers are always held back, and health details without consent. This catches common patterns, not everything.

Answer: `drafts`, `failed` (conversations to send again), `summary` with all counts, `total_tokens`.

### `POST /memory/capture`

One new chat message.

```json
{"chat_id": "7", "message": {"message_id": "91", "role": "user", "text": "I moved to Lisbon in March."},
 "context": [], "switch": {"enabled": true, "paused": false}, "policy": {"allow_external_extraction": true}}
```

`context` holds a few earlier messages, oldest first. Answer: `candidates`, or `skipped` with the reason: `capture_off`, `chat_paused`, `not_the_user`, `too_short`, `secret`. Every candidate needs review. `retryable: true` means part of a long message was not read.

### `POST /memory/rank`

```json
{"question": "Which language do I like?", "items": [{"key": "m1", "text": "Prefers Python", "may_leave": true}]}
```

Send results that are already permission-checked, in search order. `may_leave` must be `false` for private-only and regulated text: it is not sent and keeps its place. Answer: `keys` (best first), `scores`, `fallback`. When the AI fails, this is still a 200: the keys keep their order and `fallback` says why.

### `POST /memory/summarise`

`{"turns": [{"turn_id", "role", "text", "files"}], "may_leave": true}`, oldest first, about 20 older turns. Answer: `turn_ids`, `text`. On an error keep the turns and try later. Delete the summary when one of its turns is deleted.

### `POST /memory/history`

What to send to the chat model with a question.

```json
{"question": "Where is the key?", "ceiling": 4000, "chat_kind": "brain",
 "turns": [{"turn_id": "88", "role": "user", "text": "..."}],
 "summaries": [{"turn_ids": ["1", "2"], "text": "..."}],
 "recalled": [{"turn_id": "12", "role": "user", "text": "..."}],
 "documents": [{"chunk_id": "a", "file_name": "plan.pdf", "text": "..."}]}
```

Send only the newest page of `turns` (50 is enough for most chats), oldest first and without the question itself; never the whole chat. `recalled` and `documents` are search results, best first. `chat_kind` is `brain`, `room` or `website`; the website gets recent turns only. Answer: `messages` for the chat model, never above `ceiling` tokens, then `recent_turn_ids`, `tokens`, `left_out`.

## Not available as a route

The Gemini export reader (`memory/imports/gemini.py`) and opening the originals behind a short memory (`memory/capture/originals.py`) need the uploaded files or the chat database, which this service does not have.
