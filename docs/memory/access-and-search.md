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
- Every search and list puts the caller's conditions into the SQL. `memory/access/filters.py` is the access table of the architecture (guide of 21 December, page 13).
- Run `fill_embeddings` in a background job after memories were approved, until it returns 0.
- After a chat, message or file was deleted, call `forget_chat`, `forget_messages` or `forget_documents`; call `forget_account` before a user row is deleted. `forget_messages` returns the summaries that must be made again.
- ChatGPT and Claude exports: unpack the archive safely first (seat M1, S2.1; some exports hold a second archive). Then `validate`, show the user its `diagnostics`, and `enumerate_records`. `missing_part` means that a numbered file is not there, so chats are missing. Neither company documents its format, and ChatGPT's changed during 2026: the readers follow the [format notes of convoviz](https://github.com/mohamed-chs/convoviz/blob/main/docs/dev/export-format.md) and the code of other open-source importers, looked up on 2026-12-30.
- Never log `Hit.query` or `Found.text`: they hold what the user wrote.

## What the database needs

- pgvector 0.8 or newer. Older versions cannot continue a filtered vector search, which then **misses most of a user's own memories in a large table**. Measured with 25,000 rows of other people: 0 of 40 found without this, 40 of 40 with it.
- The tables and columns of the memory pack (03-CONTRACTS 9). `embedding`, `search` and the `rt_` tables do not exist yet (R3). Until then pass `indexed=False` to `update_memory` and `delete_memory`; listing, export and permissions work without them.
- `um_memories.search` computed as `CASE WHEN status = 'active' THEN to_tsvector('english', subject || ' ' || predicate || ' ' || value) END`, so that a revoke clears it in the same moment.
- An index on `(space_id, status)`, which exists, and on `(space_id, category)`.

## Decisions

| Decided | By |
|---|---|
| Deleting a memory removes it, its vector and its stored quotes. The chat message it came from stays, also in the search over old chats | Ahsan, 2026-12-30. The architecture says "every copy" (change 15): the lead should confirm |
| A memory typed in by hand is active at once only for people who may approve. In a team that is the lead | Ahsan, 2026-12-30. ADR-012 and `create_manual` allow every member: the lead should confirm |
| Knowledge files without a team are found by nobody except, when public, by the website of their folder | Ahsan, 2026-12-30 |
| Only the final version of an edited ChatGPT or Claude chat is imported; the rest is counted | Ahsan, 2026-12-30 |
| New areas of life stay hidden from every buddy until the user allows them | the access rules |
| `MemorySpace.access_policy` can only take rights away from a role, `{"member": ["memory:read"]}` | the safe choice until S7.5 decides |

## Not here

- The routes, serializers and the logging of what was shown (access test 13): FloBrain, seats M2, M1 and M3.
- `update_memory` can move a memory to another area, but `MemoryDomainService` refuses the field `category` today, and `CanonicalMemory.Category` is a fixed list (seat M1).
- Erasing the text of a revoked memory from its row and its candidate: roadmap S7.4.
- Rate limits, and any limit on how often a user exports.

## Tests

    python -m unittest discover -s tests -p "test_memory_*.py"

With Postgres, set `MEMORY_TEST_DATABASE_URL` and install `psycopg` or `psycopg2` first. Everything runs in one transaction that is rolled back. CI runs SQLite only, so the test that needs the vector index is shown as skipped there.
