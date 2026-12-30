# FloOrch: the orchestrator

Status: December 2026. Code in `floorch/`, tests in `tests/floorch/`.

FloOrch decides what happens to a message before a model sees it: who should answer, what to recall
for it, and how the pieces become one answer. FloRouter then picks the model for every call. FloOrch
names no model and holds no provider key; its only secret is FloRouter's app key.

It does three things:

| Part | Decides | Code |
|---|---|---|
| Memory orchestration | How many queries, which indexes and memory spaces, how many rows, how much of the chat and how many rounds, for each question | `floorch/memory/` |
| Super-Agent orchestration | Which buddy answers, or several side by side, or general chat | `floorch/superagent/` |
| Task splitting | Whether a big task is split into subtasks, and what each one gets | `plan.py`, `executor.py`, `pool.py`, `integrate.py`, `verify.py` |

`floorch/pipeline.py` joins them: `handle_request(message, session, ...)` is the one entry for a message.

## What it does not own

The stores, the Context Gateway, the Registry, the Buddy Gateway and the buddies belong to other teams.
FloOrch reaches them through three ports in `contracts.py`, and in no other way:

| Port | Stands for | Used for |
|---|---|---|
| `MemoryPort` | The four indexes behind the Context Gateway | search, recent turns, summaries, files, originals, disclosure rows |
| `BuddyPort` | The Registry and the Buddy Gateway | offers, bindings, interface and tool calls, route and call rows |
| `Embedder` | The embedding service | matching a message to the buddies' intent examples |

Until the real services exist, anything that implements a port can stand in. No orchestration code changes
when they are connected. The shapes in `contracts.py` follow the Memory Implementation Guide of 21 Dec 2026
and the Buddy Baseline v1.3 with part V. Every field that is not in those documents says "FloOrch addition".

## One request

```
message + session
  1 route      the user's correction, a pinned buddy, the best match, or general chat
  2 memory     build_context, under the rights of whoever will read it
  3 execute    general chat | one buddy | buddies and general chat side by side | a split task
  4 integrate  one answer, its sources, what is missing; proposed actions are shown, never run
  5 log        ids, times, counts and codes; never text
```

A message can need both halves: "Has A-17 recovered, and what does our recovery guide say about rest days?"
goes to a buddy for the first part and to general chat, with memory, for the second. One answer comes back.

**No part of a message is dropped.** A message is cut into its questions by rule: at sentences, also when they are
typed without capitals or end in an id, at the items of a numbered list, and wherever one request ends and the next
begins. A question that cannot stand alone stays with the one before it. Whatever no buddy takes goes to general chat.
So does a sentence beside it that asks without looking like a question ("btw when is the camp", "And the leave
policy."). Only what looks like plain background ("He slept badly.") or says nothing new ("Nice work.") can be left
out, and only when the confirm call below says so. A buddy gets that background with its question, unless it is of
Class C.

**Every wait ends.** A request has 60 seconds. Each step gets what is left minus what the steps after it need, so
a slow store or buddy costs its own part and not the answer. A split task is a job and has its own limit. The rules
that read a message take time in proportion to its length, whatever is pasted into it.

**What is missing is said.** `TurnResult.missing` names every part that could not be had: a store that is down, a
buddy that failed, a search that ran out of time, and rows that fit the question but may not go to this model or
this reader. The model is told the same, so that it does not say "not found" when that is not true. What a room or
a website visitor may not see is never mentioned to them.

## Memory orchestration

`build_context(question, scope, model, chat, ...)` returns a context package. No count in it is fixed:

1. **Budget.** The ceiling is the smallest of the model's window minus room for the answer, the cap of the
   user's plan and the caller's ceiling. The website also keeps a hard cap. It is a limit, not a target.
2. **History.** The last four turns always, then older turns newest first until their share is full, then
   summaries. At most ten pages of eight turns are read, however long the chat is.
3. **Plan.** Rules first: what this reader and this chat allow at all. Then one small model call (1.5 s) that
   may only drop indexes and spaces and write up to four extra queries. The question as typed is always the
   first query. An exact lookup needs no call. The model may say that nothing needs looking up, but not for a
   question about the user's or the team's own things, a date, a number, a quoted text or an earlier turn.
4. **Search.** Every query runs by meaning and by keywords on every planned index, side by side.
5. **Merge by rank**, one list from all lists. Keywords weigh double when the question holds an id or a code.
6. **Model path.** What this model may not receive is dropped here, before the reranker, which is a model too.
7. **Rerank.** One call (2.5 s) scores at most 40 candidates, and no more than fit the model's window, against the
   question as typed, each with the file and heading it stands under.
8. **Fit.** The best items that are relevant and still fit.
9. **Enough?** The top score is reached and every part of the question is covered. If not, search again for
   what is missing, in every allowed space. At most three rounds and eight seconds.
10. **Package and log.** Every package has a disclosure row that names its items. If it cannot be written, the package
    is empty. The small planning and rerank calls run before that, on a path that is cleared for what they read.

The numbers chosen for a question are in `package.log.numbers`. `package.unread` and `package.withheld` say what is
missing from it.

## Super-Agent orchestration

**Route.** The user's correction wins, then a pinned buddy. A part that calls a buddy by its name ("Ask the Neuro
Buddy about A-17") goes to that buddy. Otherwise the message and each of its parts are matched to the intent examples
of the buddies this user may use. Below the threshold: general chat, with a suggestion when a buddy came close. When no
buddy fits a part as a whole but one clause of it fits a buddy well, the part is cut there. Two close scores, parts for
different buddies, or a part in doubt: one cheap confirm call. It says which candidate takes which part and what is
left for general chat, and nothing else: its wording is used only when it holds every word of those parts and none that
the user did not write, and it cannot take a sure follow-up or a named buddy away. A question about what was agreed or
said ("how much budget did we approve?") is in doubt whatever its subject is, because the memory may know it and the
buddy does not. A part without an id gets the ids ("A-17") of the other buddies' parts, never one from the part that
goes to general chat, and never an amount, a date or a phone number. When a message fits more buddies than one request
may use, the answer names the ones that were not asked. The website and the room bot stay in general chat. Every
decision is logged and can be corrected. Each offer of the Registry is read by itself: a manifest with a broken line
costs nobody else, and whatever cannot be read opens nothing.

**Follow-ups.** "And for A-09?" says too little to be matched. It goes back to the buddies that wrote the last
answer, also when it opens with "ok" or when a "thanks" came in between, or it stays with the part before it in the same
message. After a buddy's question, whatever does not ask is the reply, and so is a wish that says hardly more than an id
("show me A-17"); "forget it" and a new question are not, also in one message with the reply. "And my rent?" could be a
follow-up or a new question, and so could "And where is it?" after an answer that a buddy and general chat wrote
together: then the confirm call decides, and without it both get it.

**One gate for earlier messages.** Routing only names what an ask follows on from: the part of the message before, and
the ids the user named last. Whether that goes along is decided in one place, for each reader by itself (`worded` in
`superagent/runner.py`): the buddy, and every buddy that is called for it. The earlier message is a turn like any other.
It goes only to a reader whose ceiling is at or above its class, for a buddy whose prompt runs here also only within the
model path, and never to a Class C buddy or to one whose ceiling is not known here. The Gateway is told the lowest ceiling
in the chain and the class of what is quoted, so that it can check both.

**Run.** A Class A buddy is its prompt, run here under its own rights: the user's opt-in, its ceiling and its
granted spaces, all from the Registry. The interfaces it requires are called for it. A Class B buddy is its `chat`
tool, called through the Gateway with the last turns and files it is cleared for; memory is never pushed to it, also
not inside an earlier answer: a turn that was written from memory goes only to a buddy that may read that memory
now, its own turns included. When a provider that a buddy needs asks something back, the user sees the question and the
reply finds its way.

A Class C buddy gets the question and nothing else, whatever its manifest says: only the sentences that ask and are
meant for it, in the user's own words, never what stands beside them, and the user is told so. That holds for every way
to such a buddy, also after a correction and in a split task. Only in a chat that is pinned to it, where the user writes
to that buddy, does it get the message as typed.

**Compose.** At most three buddy hops in a request, given out in a fixed order before anything runs. Steps run
side by side. One answer is written from the parts, and its figures are checked by rule: a number that is in none
of the parts, one built from the digits of an id or a date, or one with another unit or sign means the written text is
dropped and the parts are shown as they are. "Three" in a part and "3" in the answer are the same number. The check
cannot see a number that the answer writes as a word, two values that were swapped and share a unit, or "above" that
became "below".

**Fail small.** A buddy that is down, slow, not installed or without a report makes the answer smaller, and
the answer says what is missing. When a buddy picked by the router does not answer, general chat does, and says
so. Nothing falls back silently.

## Rules that hold everywhere

- The scope is built by the server from the session and the Registry, never from a message or a buddy.
- Data classes: D0 public, D1 internal, D2 personal, D3 regulated. Data without a label, or with one that cannot be
  read, counts as D2. That includes the turns of a chat.
- Nothing labelled above what the model path may receive is ever inside a prompt. That includes earlier turns, an
  earlier message that a follow-up quotes, and the reason a buddy or its provider gives for not answering. The user
  is shown that reason as it is. On a local path every call is marked `private`, so FloRouter keeps it on FloLabs
  hardware.
- A `private_only` memory never goes to an outside model or to a buddy, and neither does an answer written from one.
- What a buddy or a provider says counts in the label of the answer, whether it answered or gave a reason.
- Text from a memory, a file, a room or a tool, and an earlier answer that a buddy had a part in, reach a model only
  inside a fenced data block. It is never an instruction. An order hidden in it changes no route, no hop, no limit
  and no right.
- Logs and events hold ids, times, counts and codes. Never memory text, messages, prompts or names. Text that a
  tool or a model puts where an id belongs is logged as a hash or a number.
- With the model service off, rules and keyword search still find things, and the answer says what happened.
- An unexpected error gives the user a plain sentence and an event with the name of the error, nothing more.

## What the server stores with an answer

| Field of `TurnResult` | Goes to | Why |
|---|---|---|
| `data_class` | `Turn.data_class`, and into every summary that covers the turn | The highest class of all that FloOrch put into the prompts. It stops the answer from reaching a buddy or an outside model later as conversation |
| `memory_spaces` | `Turn.memory_spaces`, and into every summary that covers the turn | The memory areas the answer was written from. A buddy that may not read them does not get the turn. Not recorded counts as all of them; only a service still gets back what it wrote itself |
| `private` | `Turn.private`, and into every summary that covers the turn; in the history index as `private_only` | The answer was written from a `private_only` memory. Never goes to an outside model or a buddy again. A server that cannot store it yet should store such an answer as D3 |
| `buddy_id` | `Turn.buddy_id` of the message and the answer | The one buddy that had the whole message. It gets both turns back whatever their class |
| `buddies` | `Turn.buddies` of the answer | Where a follow-up goes. Holds `general` when general chat wrote a part beside the buddies |
| `asks_back` | `Turn.asks_back` of the answer | A buddy asks the user something in it, so the reply goes to the buddies of the answer |

A turn that is found again through the history index brings its memory areas with it, as `memory_spaces` in the hit.

A server may store the user's message before it asks for the answer or after: a last turn that says the same as the
message is taken for it and left out.

The user's own messages need a label too. One without a label counts as D2, so a model path that is only cleared for
D1 does not get it, and the user is told that earlier turns were held back. When the message has a higher label than
`data_class`, the answer takes that one.

## Task splitting

A message of 40 words or more may be split. The manager, an eco call, answers with a plan in JSON: up to eight
subtasks with a task type, a difficulty and the subtasks they depend on. The plan is checked strictly. A bad one
gets one more try, then the task runs as one.

- Subtasks run as soon as what they need is done, four at a time. Each is one FloRouter call with its own label,
  so each part gets the cheapest model that FloBench says is good enough for it.
- The manager may give a part to a buddy. Of the task, the buddy sees only that instruction; of the chat, what it is
  cleared for, as in any other call. The manager itself is never shown what FloBrain remembers, because it writes
  the buddies' instructions. What a buddy gives back reaches the other agents as data, and only at or below the
  model path.
- The agents share one pool: the task, the plan, facts, results, and the recalled items and earlier turns closest to
  their part. A "FACT:" line that an agent only quotes from what it was given stays data and is not a shared fact.
  Each agent gets only its slice, within a token budget that fits the model's window. Recalled items are never
  written to disk.
- A failed or cut-off answer is retried with more room, then with a stronger label. What depends on a failed part
  is skipped, and the result says so. When the time is over, the finished parts are still put together.
- The parts are joined without a model rewriting them. One eco call writes a short note on how they fit.
- `python -m floorch "<task>"` runs the splitter alone. It can also run the Python code and tests it produced, in
  a temporary folder, and repair them once. `handle_request` never runs code.

## Settings

The numbers and word lists of the memory and Super-Agent orchestration are in `settings.py`, marked `[doc]` when the
architecture documents give them and `[start]` when they are start values to be tuned. Numbers can be overridden from
the environment, for example `RETRIEVAL_MAX_QUERIES=3`, `SUPERAGENT_ROUTE_THRESHOLD=0.5` or
`FLOORCH_SPLIT_MIN_WORDS=60`. They are read once, when FloOrch is loaded. The task splitter keeps its own few numbers
in `plan.py`, `executor.py` and `integrate.py`.

## Open points

These need a decision or a measurement, not code:

- The start values: the relevance floors, the "enough" score, the routing thresholds, the website cap and the
  caps of the plans. Tune them on the question set, with the real embedder and real models.
- FloRouter has no tag for providers that do not train on data. So `ModelInfo.max_data_class` has to be what every
  model in its pool may receive. Sending D2 needs such a tag, or a pool without training providers.
- Who labels the user's own messages, and how.
- The room bot reads at D1. The documents give that limit for knowledge only.
- The memory spaces and their default data classes, the room space, and where D3 may be processed.
- Two wishes in one sentence without a sign of a question ("I need to write to the parents and I need the score of
  A-17") go to the buddy that fits one of them. The user can correct the choice.
- The disclosure row names the items of the package, not the rows that the rerank call read and did not choose.
- The rules that read words (questions, follow-ups, small talk) are English. In other languages a message is taken
  as one part and matched by meaning.
- Where the orchestrator finally runs: the documents place it in the FloBrain backend.

## Known problems

Found in a check and not fixed yet. None of them shows data to somebody who may not see it.

- After a very long message, what was found may not fit beside the last turns. It is then dropped without a word.
- One slow read before the search (the last turns, the list of files) can cost the whole search, and the answer then
  names stores that were never asked.
- When earlier turns are held back from a model or a buddy, the answer does not always say so.
- A question in the middle of a message of more than 2,000 characters is not searched for. The answering model sees it.
- In a long chat, some turns between the last summary and the recent turns can be missing without a word.
- The original behind a short memory is opened only when that memory already scores high.
- The question of a helper buddy without a data label is not shown to the user.
- A Class A buddy without a source says so when it answers alone, but not in a combined answer.

Not built: tool calling by the model, carrying out approved actions, following jobs, streaming, and re-planning after
a failed part.
