# Memory routes

For whoever connects these routes to the FloBrain backend. Code: `memory/` (logic) and `api/memory_routes.py` (routes).

**What this is.** Text goes in, checked memory candidates, rankings, summaries and chat context come out. Nothing is stored here. **The backend checks permission, asks the user for approval, and saves.**

**State, 2026-12-30.** Tested offline with a fake AI and invented data. Not tested with the real model, so quality is not known yet.

**Do not send real conversations before the connection is protected.** This service is reached over plain HTTP on a public address today. Passwords and health details are held back only *inside* this service, so everything in a request, and the service key, can be read on the way. HTTPS or a private network is a condition for connecting these routes.

Permissions, search, export, deletion and the ChatGPT and Claude readers are a library for the backend, not routes: see [access and search](access-and-search.md).

## Common rules

- Every route needs `Authorization: Bearer <MULTIMODAL_API_KEY>`.
- JSON in and out. Unknown fields and wrong types are refused: `"false"` is not `false`.
- Text goes to OpenAI with the service's own key (`OPENAI_API_KEY`, `OPENAI_MODEL`). `/memory/history` uses no AI.
- `total_tokens` in an answer is what the request cost. Failed requests do not report it; the service log does.
- **Secrets and health details:** `extract`, `import` and `capture` hold back messages with a password, key or card number. Health details go to the AI only with `health_consent: true`, the user's own yes. `summarise` leaves out messages with secrets but sends health details, because the chat already went to a model. `rank` does not send a question or an item with a secret, but does send health details. Use `may_leave: false` for text that must stay. The check knows common English patterns, not everything, looks at each message alone, and holds back some harmless messages.
- **Never set `OPENAI_LOG=debug` in production:** the OpenAI library then writes whole prompts to the log.
- Calls run one after another. Use a background job with a timeout of 15 minutes or more for `extract` and `import`: after 10 minutes no new piece is started, and what is finished comes back with the rest under `failed`. When the caller hangs up, the work stops. A deployment can cut a request off: send it again. **Before connecting these routes, start the server with `--timeout-graceful-shutdown 30`:** without a limit, a running import keeps chat, speech and `/health` offline during a deployment.
- Limits per request: 1 MB, 50 pieces of about 1,500 tokens (about 200,000 English characters, fewer in other scripts), 100 spaces, 50 file names per turn, 200 turns for a summary. The last three are fixed. All other numbers are in `memory/settings.py`; `MEMORY_MAX_REQUEST_KB` and so on change them.
- A piece never holds two conversations, so at most 50 conversations fit in one request. Chats with many short messages fit less, from about 70,000 characters. On a 413, send half.

Errors are `{"detail", "code", "retryable"}` and never repeat the request:

| Status | `code` | Try again? |
|---|---|---|
| 401 | none; answered by the key check as `{"detail"}` | no |
| 403 | `not_allowed`: the policy forbids sending this text. Nothing was sent | no |
| 413 | `too_large` | with less text |
| 422 | `invalid_request`, also for too many spaces, file names or turns | no |
| 502 | `invalid_output`: the AI gave no usable answer | no |
| 503 | `model_unavailable` | yes, later |
| 503 | `not_configured`: no OpenAI key, a wrong one, a wrong setting, or a model that refuses every request | no, somebody must fix it |
| 503 | none; the service key is missing or shorter than 32 characters | no, somebody must fix it |
| 499 | `caller_gone`: only in logs | |

## Shared parts of a request

```json
"policy": {"allow_external_extraction": true, "require_review": true,
           "default_sensitivity": "normal", "allow_new_spaces": true}
```

Only `allow_external_extraction` is required; the others show their defaults. `default_sensitivity` is `normal`, `sensitive` or `private_only`; `private_only` text is never sent.

`require_review` can only be `true` for now. Without a review, a wrong label by the AI could turn somebody else's words, such as a quoted friend, into a memory. It can be allowed once the real model was measured.

```json
"spaces": [{"key": "work", "description": "projects, colleagues"}]
```

The user's **approved** spaces. Without the field, the seven starter spaces are used: `about_me`, `academics`, `work`, `home`, `health`, `money`, `other`. An empty list means only `other`. Up to 100, each with its own name of 1 to 64 characters. Names and descriptions are part of every AI call, so keep private details out of them: a description with a secret is left out, and a name with one is refused (422). A known space comes back as you sent it, without spaces at the ends. `other` can always come back, with `space_is_new: false`, even if you did not send it: treat it as unsorted. At most 3 new spaces are proposed per request; the rest become `other`. A space the AI proposes comes back with `space_is_new: true` and a simple name such as `drone_racing` (up to 32 characters); create it only after the user says yes.

`provider` is `chatgpt`, `claude`, `gemini`, `flobrain` or `other`.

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

`failed` lists each conversation that was not read completely, once: `{"conversation_id", "error", "retryable"}`. `conversation_id` is your `record_id`; `error` is `unavailable`, `invalid_output` or `refused` (the AI does not accept this request); decide by `retryable`. The drafts are still good. Sending such a conversation again can return the same drafts: join them by `dedup_key`. The same key can also appear twice in one answer: keep one draft and join the evidence. The key does not contain the user, so use it only within one user.

A draft has `kind`, `subject`, `predicate`, `value`, `language`, `claim_type`, `confidence`, `evidence`, `tags`, `requires_review`, `recommended_action`, `dedup_key`, `space`, `space_is_new`. Each evidence item has a `quote` that is exactly `text[span_start:span_end]` of that message, counted in Unicode characters. Half an emoji, as cut-off exports contain, counts as one character and comes back as `?`.

### `POST /memory/import`

Exported conversations. Same as `extract`, plus `excluded`: the `record_id` of each conversation the user left out. An id that matches nothing is ignored, so check them. System and tool messages are not sent.

Answer: `drafts`, `failed` as above, `summary` with all counts, `total_tokens`.

### `POST /memory/capture`

One new chat message.

```json
{"chat_id": "7", "message": {"message_id": "91", "role": "user", "text": "I moved to Lisbon in March."},
 "context": [], "switch": {"enabled": true, "paused": false, "health_consent": false}, "policy": {"allow_external_extraction": true}}
```

`context` holds a few earlier messages, oldest first. Answer: `candidates`, or `skipped` with the reason: `capture_off`, `chat_paused`, `not_the_user`, `too_short`, `secret`, `health_without_consent`. Every candidate needs review. `chunks_failed` above 0 means that part of a long message was not read; `retryable: true` means that sending it again can help.

### `POST /memory/rank`

```json
{"question": "Which language do I like?", "items": [{"key": "m1", "text": "Prefers Python", "may_leave": true}]}
```

Send results that are already permission-checked, in search order. `may_leave` must be `false` for private-only and regulated text: it is not sent and keeps its place. Answer: `keys` (best first), `scores`, `fallback`. Only the first 40 items are scored; later ones, and items that may not leave, keep their place and have no entry in `scores`.

When the AI fails, this is still a 200: the keys keep their order and `fallback` is `timeout`, `unavailable`, `invalid_output` or `not_configured`. `withheld` means that the question holds a secret and was not sent. `nothing_to_rank` is normal: there were fewer than two items to score.

### `POST /memory/summarise`

`{"turns": [{"turn_id", "role", "text", "files"}], "may_leave": true}`, oldest first, about 20 older turns, at most 200. Answer: `turn_ids`, `text`, `cut_turn_ids`. About 12,000 tokens are read per call (roughly 35,000 English characters); the longest turns are cut at the end and listed in `cut_turn_ids`. Send fewer turns when they are long. On an error keep the turns and try later. Delete the summary when one of its turns is deleted.

### `POST /memory/history`

What to send to the chat model with a question.

```json
{"question": "Where is the key?", "ceiling": 4000, "chat_kind": "brain",
 "turns": [{"turn_id": "88", "role": "user", "text": "..."}],
 "question_files": ["plan.pdf"],
 "summaries": [{"turn_ids": ["1", "2"], "text": "..."}],
 "recalled": [{"turn_id": "12", "role": "user", "text": "..."}],
 "documents": [{"chunk_id": "a", "file_name": "plan.pdf", "text": "..."}]}
```

Send only the newest page of `turns` (50 is enough for most chats), oldest first and without the question itself; never the whole chat. `recalled` and `documents` are search results, best first; the first 10 of each are used. `summaries` are oldest first; when room is short the newest are kept. `chat_kind` is `brain`, `room` or `website`; the website gets recent turns only, up to 1,000 tokens. Turns with the role `system`, `tool` or `unknown` become user messages: leave them out if you do not want that. Answer: `messages` for the chat model, never above `ceiling` tokens. **The question is not in them and not counted:** add it as the last message, and take it and your system prompt off the ceiling first. Also then `recent_turn_ids`, `tokens`, `left_out`.

## Not available as a route

Also in the library, so that nobody writes them again: `blocks_to_summarise` (which turns need a summary now) and `needs_rebuild` (which summaries a deletion makes invalid) in `memory/history/summary.py`, `split_document` there for indexing attachments, and `merge_candidates` in `memory/capture/compression.py` for drafts with the same `dedup_key`. `quality.py`, `measure.py` and `question_set.py` only measure quality.

The readers for Gemini, ChatGPT and Claude exports (`memory/imports/`) and opening the originals behind a short memory (`memory/capture/originals.py`) need the uploaded files or the chat database, which this service does not have.
