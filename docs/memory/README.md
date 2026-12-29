# Memory routes

For whoever connects these routes to the FloBrain backend. Code: `memory/` (logic) and `api/memory_routes.py` (routes).

**What this is.** Text goes in, checked memory candidates, rankings, summaries and chat context come out. Nothing is stored here. **The backend checks permission, asks the user for approval, and saves.**

**State, 2026-12-29.** Tested offline with a fake AI and invented data. Not tested with the real model, so quality is not known yet.

## Common rules

- Every route needs `Authorization: Bearer <MULTIMODAL_API_KEY>`.
- JSON in and out. Unknown fields and wrong types are refused: `"false"` is not `false`.
- Text goes to OpenAI with the service's own key (`OPENAI_API_KEY`, `OPENAI_MODEL`). `/memory/history` uses no AI.
- `total_tokens` in an answer is what the request cost. Failed requests do not report it; the service log does.
- **Secrets and health details:** `extract`, `import` and `capture` hold back messages with a password, key or card number. Health details go to the AI only with `health_consent: true`, the user's own yes. `summarise` leaves out messages with secrets. The check knows common English patterns, not everything, and it holds back some harmless messages.
- Calls run one after another. Use a background job with a timeout of 15 minutes or more for `extract` and `import`. When the caller hangs up, the work stops.
- Limits per request: 1 MB, 50 pieces of about 1,500 tokens (about 200,000 English characters, fewer in other scripts), 100 spaces, 200 turns for a summary. All numbers are in `memory/settings.py`; `MEMORY_MAX_REQUEST_KB` and so on change them.

Errors are `{"detail", "code", "retryable"}` and never repeat the request:

| Status | `code` | Try again? |
|---|---|---|
| 401 | none; answered by the key check as `{"detail"}` | no |
| 403 | `not_allowed`: the policy forbids sending this text. Nothing was sent | no |
| 413 | `too_large` | with less text |
| 422 | `invalid_request` | no |
| 502 | `invalid_output`: the AI gave no usable answer | no |
| 503 | `model_unavailable` | yes, later |
| 503 | `not_configured`: no OpenAI key, a wrong one, or a wrong setting | no, somebody must fix it |
| 499 | `caller_gone`: only in logs | |

## Shared parts of a request

```json
"policy": {"allow_external_extraction": true, "require_review": true,
           "default_sensitivity": "normal", "allow_new_spaces": true}
```

Only `allow_external_extraction` is required. `private_only` text is never sent.

```json
"spaces": [{"key": "work", "description": "projects, colleagues"}]
```

The user's **approved** spaces. Without the field, the seven starter spaces are used. Up to 100, each with its own name of 1 to 64 characters. A known space comes back exactly as you sent it. A space the AI proposes comes back with `space_is_new: true` and a simple name such as `drone_racing` (up to 32 characters); create it only after the user says yes.

Roles are `user`, `assistant`, `system`, `tool` or `unknown`. Ids must be unique within a request.

## Routes

### `POST /memory/extract`

Pasted text or notes. `health_consent` is optional.

```json
{"records": [{"record_id": "paste:1", "provider": "other",
              "messages": [{"message_id": "1", "role": "user", "text": "I prefer Python."}]}],
 "policy": {"allow_external_extraction": true}}
```

Answer: `drafts`, `chunks_total`, `chunks_failed`, `rejected_candidates`, `new_spaces`, `diagnostics`, `failed`, `withheld_by_category`, `total_tokens`.

`failed` lists each conversation that was not read completely, once: `{"conversation_id", "error", "retryable"}`. The drafts are still good. Sending such a conversation again can return the same drafts: join them by `dedup_key`.

A draft has `kind`, `subject`, `predicate`, `value`, `language`, `claim_type`, `confidence`, `evidence`, `tags`, `requires_review`, `recommended_action`, `dedup_key`, `space`, `space_is_new`. Each evidence item has a `quote` that is exactly `text[span_start:span_end]` of that message, counted in Unicode characters. Half an emoji, as cut-off exports contain, counts as one character and comes back as `?`.

### `POST /memory/import`

Exported conversations. Same as `extract`, plus `excluded`: conversation ids the user left out. System and tool messages are not sent.

Answer: `drafts`, `failed` as above, `summary` with all counts, `total_tokens`.

### `POST /memory/capture`

One new chat message.

```json
{"chat_id": "7", "message": {"message_id": "91", "role": "user", "text": "I moved to Lisbon in March."},
 "context": [], "switch": {"enabled": true, "paused": false, "health_consent": false}, "policy": {"allow_external_extraction": true}}
```

`context` holds a few earlier messages, oldest first. Answer: `candidates`, or `skipped` with the reason: `capture_off`, `chat_paused`, `not_the_user`, `too_short`, `secret`, `health_without_consent`. Every candidate needs review. `retryable: true` means part of a long message was not read.

### `POST /memory/rank`

```json
{"question": "Which language do I like?", "items": [{"key": "m1", "text": "Prefers Python", "may_leave": true}]}
```

Send results that are already permission-checked, in search order. `may_leave` must be `false` for private-only and regulated text: it is not sent and keeps its place. Answer: `keys` (best first), `scores`, `fallback`. When the AI fails, this is still a 200: the keys keep their order and `fallback` says why (`not_configured` when there is no key).

### `POST /memory/summarise`

`{"turns": [{"turn_id", "role", "text", "files"}], "may_leave": true}`, oldest first, about 20 older turns, at most 200. Answer: `turn_ids`, `text`. On an error keep the turns and try later. Delete the summary when one of its turns is deleted.

### `POST /memory/history`

What to send to the chat model with a question.

```json
{"question": "Where is the key?", "ceiling": 4000, "chat_kind": "brain",
 "turns": [{"turn_id": "88", "role": "user", "text": "..."}],
 "summaries": [{"turn_ids": ["1", "2"], "text": "..."}],
 "recalled": [{"turn_id": "12", "role": "user", "text": "..."}],
 "documents": [{"chunk_id": "a", "file_name": "plan.pdf", "text": "..."}]}
```

Send only the newest page of `turns` (50 is enough for most chats), oldest first and without the question itself; never the whole chat. `recalled` and `documents` are search results, best first; the first 10 of each are used. `chat_kind` is `brain`, `room` or `website`; the website gets recent turns only. Answer: `messages` for the chat model, never above `ceiling` tokens, then `recent_turn_ids`, `tokens`, `left_out`.

## Not available as a route

The Gemini export reader (`memory/imports/gemini.py`) and opening the originals behind a short memory (`memory/capture/originals.py`) need the uploaded files or the chat database, which this service does not have.
