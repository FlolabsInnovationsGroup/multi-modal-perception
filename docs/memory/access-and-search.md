# Access, records and search (seat M2)

For whoever connects this code to the FloBrain backend. Code: `memory/access`, `memory/records`, `memory/search`, `memory/imports/chatgpt.py` and `claude.py`.

**What this is.** Who may see which memory, listing and changing memories, export, deletion, search, and the readers for ChatGPT and Claude exports.

**This service does not run it.** It has no users, teams or database, so there is no route for it here: a route would have to believe whatever ids the caller sends. The code is plain Python that the backend calls after giving it a database connection. **Until that is done, it protects nothing.**

**State, 2026-12-30.** The same tests run on SQLite and on Postgres 15 with pgvector 1.0. It was also run against a copy of FloBrain's branch `feat/memory-s0-scaffold` (`4f9fb617`) with its real users, teams, tables and save service. Not tested: real users' data, a real ChatGPT or Claude export, the real embedding model.

## What the backend gives it

| Piece | Where it is defined | What it is |
|---|---|---|
| `Database` | `memory/database.py` | `query`, `execute`, `atomic` over the Django connection. About 15 lines |
| `Directory` | `memory/access/resolve.py` | Current roles, teams, rooms, website channels, and what each user allowed each buddy |
| `MemoryWriter` | `memory/records/queries.py` | `MemoryDomainService` (seat M1). Its `create_manual` takes a `CandidateClaim`; build it from the given dictionary |
| `embed` | `memory/search/hybrid.py` | Texts in, 384 numbers each out (seat M1, R3) |
| `record_event` | `memory/records/export.py` | `events/emit.py` (seat M1) |

FloBrain already has an app called `memory`. Give the package another name when it moves there, for example `universal_memory/core`, and change the imports.

## How to use it

```python
ctx = resolve_personal_space(user.id, directory)            # or resolve_org_space, resolve_buddy, resolve_room_bot, resolve_website
page = list_memories(ctx, db, MemoryFilter(tags=("food",)))
search = HybridSearch(db, embed)
plan = SearchPlan(("memories", "knowledge"), ("Where do I live?",), spaces=("about_me", "other"))
found = search.load(search.merge(search.run(plan, ctx)), plan, ctx)
items = rank_items(found)                                   # for POST /memory/rank
```

- **Build the context only with the `resolve_...` functions**, from the login or a checked call token. Never from a request body.
- `AuthzError` has the `status` and `code` to answer with. A foreign memory answers 404, the same as a missing one.
- **Background jobs:** store `job_payload(ctx)`, and call `from_job(payload, directory)` when the job runs. It holds ids, never rights. Call `recheck` again before a sensitive step.
- Every search and list puts the caller's conditions into the SQL. `memory/access/filters.py` is the access table of the architecture (guide of 21 December, page 13). For import jobs, candidates and events, use `own_space(ctx)` from there after `require_scope` (the pack calls these `jobs_qs`, `candidates_qs`, `events_qs`).
- **Search in one chat:** set `chat_id` in the plan. `files` narrows a search to these files, and **opens them to a buddy**: put in only what the user handed over in this call, checked by the platform, never ids from the buddy.
- Run `fill_embeddings` in a background job, outside a transaction, after a memory was approved or its text was changed. It does all that wait. A text the model cannot handle is logged by id and skipped.
- After a chat, message or file was deleted, call `forget_chat`, `forget_messages` or `forget_documents`; call `forget_account` with the ids of the user's own chats before a user row is deleted. These need the `rt_` tables, so hook them in with R3, and in any case before chat capture is switched on. `forget_messages` returns the summaries that must be made again: replace the stored one, and check before saving that none of its messages was deleted meanwhile.
- `merge` keeps the best 40, as many as `POST /memory/rank` scores. Very long texts can still be too large for that route: on a 413 keep the order you have.
- For `POST /memory/history`: a found turn has ids but no role, and a file part has no name, so look both up. A history row whose first and last message differ is a summary: send it under `summaries`, never as something the user said.
- `source["evidence"]` of a found memory holds the ids for `evidence_refs`. Only the user's own chat also gets the chat and message id, to leave out what is already among the recent turns.
- ChatGPT and Claude exports: unpack the archive safely first (seat M1, S2.1; some exports hold a second archive). Then `validate`, show the user its `diagnostics`, and `enumerate_records`. `missing_part` means that a numbered file is not there, so chats are missing. Neither company documents its format, and ChatGPT's changed during 2026: the readers follow the [format notes of convoviz](https://github.com/mohamed-chs/convoviz/blob/main/docs/dev/export-format.md) and the code of other open-source importers, looked up on 2026-12-30.
- Never log `Hit.query` or `Found.text`: they hold what the user wrote.

## What the database needs

- pgvector. **The search does not use a vector index (HNSW), on purpose.** Such an index picks the nearest rows of everybody and filters by owner afterwards, so a user's own memories go missing in a large table: with 25,000 rows of other people it found 0 of 40. Instead the caller's rows are selected first and compared exactly, which found all 40 in about the same time. The indexes below make the first step fast. This differs from the architecture, which plans one vector index per area of life.
- The tables and columns of the memory pack (03-CONTRACTS 9). `embedding`, `search` and the `rt_` tables do not exist yet (R3). Until then pass `indexed=False` to `update_memory` and `delete_memory`; listing, export and permissions work without them.
- `um_memories.search` computed as `CASE WHEN status = 'active' THEN to_tsvector('english', subject || ' ' || predicate || ' ' || value) END`, so that a revoke clears it in the same moment.
- Indexes, besides the one on `(space_id, status)` that exists: `um_memories (space_id, category)`, and `(created_at, id) WHERE status = 'active' AND embedding IS NULL` for the job that makes vectors; `rt_history_chunks (chat_id)`, `(owner_id)` and `(room_id)`; `rt_document_chunks (document_id)`, `(owner_id)` and `(room_id)`; `rt_knowledge_chunks (team)`; `um_source_evidence (conversation_id, message_id)`; GIN on `um_memory_candidates (evidence jsonb_path_ops)` and on every `search` column.
- `rt_knowledge_chunks.team` as a number: the id of the team, `0` for the label `team: all`, empty without a label. Ids of chats, messages and files are whole numbers.

## Decisions

| Decided | By |
|---|---|
| Deleting a memory removes it, its vector and its stored quotes. The chat message it came from stays, also in the search over old chats | Ahsan, 2026-12-30. The architecture says "every copy" (change 15): the lead should confirm |
| A memory typed in by hand is active at once only for people who may approve. In a team that is the lead | Ahsan, 2026-12-30. ADR-012 and `create_manual` allow every member: the lead should confirm |
| Knowledge files without a team are found by nobody except, when public, by the website of their folder | Ahsan, 2026-12-30 |
| A buddy may read a file the user hands over, whatever the buddy's ceiling | Ahsan, 2026-12-30 |
| When a chat is deleted, its words also leave the suggestions that wait for approval; such a suggestion can then only be rejected | Ahsan, 2026-12-30 |
| The keyword search looks for any word of a question, not for all of them as in the plan's formula. With all of them, 29 of the 35 sample questions found nothing | measured, 2026-12-30 |
| Only the final version of an edited ChatGPT or Claude chat is imported; the rest is counted | Ahsan, 2026-12-30 |
| New areas of life stay hidden from every buddy until the user allows them | the access rules |
| `MemorySpace.access_policy` can only take rights away from a role, `{"member": ["memory:read"]}` | the safe choice until S7.5 decides |

## Not here

- The count of what was left out (`omitted`, `over_ceiling`). The search leaves out memories above the ceiling and all of D3 without counting them. The gateway (seat M3) needs a query of its own, and the pack does not say whether it counts matching memories or all of them.
- What this code writes itself, past the save service: `embedding` (`update_memory`, `delete_memory`, `fill_embeddings`), the quotes (`delete_memory` and the `forget_` functions, also in candidates), and the status of memories in `forget_account`, without an event for each.
- The routes, serializers and the logging of what was shown (access test 13): FloBrain, seats M2, M1 and M3.
- `update_memory` can move a memory to another area, but `MemoryDomainService` refuses the field `category` today, and `CanonicalMemory.Category` is a fixed list (seat M1).
- Erasing the text of a revoked memory from its row and its candidate: roadmap S7.4.
- Rate limits, and any limit on how often a user exports.

## Tests

    python -m unittest discover -s tests -p "test_memory_*.py"

With Postgres, set `MEMORY_TEST_DATABASE_URL` and install `psycopg` or `psycopg2` first. Everything runs in one transaction that is rolled back. CI runs SQLite only, so the test that needs a real vector index is shown as skipped there.

The 35 sample questions run through the real search in `tests/test_memory_search.py`. The right answer was among the first five for 79% of them on Postgres, and for 74% with keywords alone. The embedding model there is a stand-in, so the real numbers will differ.
