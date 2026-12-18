# FloBench hard-item generators: contract

## Why

The hand-written "hard" items are saturated. Claude Haiku, Sonnet and Opus score 94 to 100% on
most hard cells, and Gemini Flash-Lite scores 100% on several. A benchmark where every strong model scores
100% cannot tell Opus from Fable, or tell the router when a premium model is worth its price.

Generators fix this. Each one builds an item from a seeded random source and a **level** (1 to 5), and
computes the answer key in code. That gives three things hand-written items cannot:

- **Answers are right by construction.** No human or model writes the gold answer.
- **Difficulty is a dial.** When models catch up, raise the level instead of writing new items.
- **Fresh items on demand.** A new seed gives items no model has seen, so contamination is not an issue,
  and we can reach the 300 items per cell the router needs.

Generated items cover both router cells: tiers 1-2 are `easy`, tiers 3-5 `hard` (see below). The
hand-written items stay as the v1 set.

## Interface

A generator is a function in a module `flobench/gen/g_<name>.py`, registered with the decorator in
`flobench/gen/__init__.py`:

```python
from flobench.gen import Draft, register

@register("reasoning.ledger", task_type="reasoning", code=1, description="multi-account ledger with fees and reversals",
          levels=(1, 2, 3, 4, 5))  # optional: the tiers this generator covers (default all five)
def make(rng: random.Random, level: int) -> Draft:
    ...
    return Draft(prompt=..., grader={...}, reference=..., wrong=..., max_tokens=...,
                 case_class="typical" | "edge", edge_kind=None | "<one of flobench.EDGE_KINDS>",
                 tags=("topic:finance",), notes="")
```

- Use only `rng` for randomness (never `random.*` module functions, time or hashing of objects). The
  framework seeds `rng` per (seed, generator, level, index), so the same inputs give the same item.
- `code` is 1-9 and unique within the task type. It becomes part of the item id
  (`<task>-<e|h>-<t|e>-<code><level><index:02d>`, e.g. `reasoning-h-t-1305`, `qa-e-t-1102`).
- The framework adds id, task_type, difficulty, source and the tags `gen:<name>`, `level:<n>`,
  `tier:<tag>`, `seed:<s>`, then checks the schema and the **self-test**: `reference` must pass the grader and `wrong`
  must fail it. A failing item raises `GenerationError`.
- `flobench/gen/common.py` has name pools, `round_half_up` and `money`. Do not edit it; put helpers in your
  own module.
- Graders: see `flobench/graders.py` and the table in `flobench/SPEC.md`. **Objective graders only**:
  `exact`, `number`, `json`, `regex`, `contains`, `constraints`, `code`, `all`. No `judge`.

## Levels are user tiers

FloLabs serves a very wide spectrum of users, from someone asking a quick question on their phone to a
systems engineer debugging a wire protocol. The router exists to serve each of them with the cheapest
model that is good enough. So each level is **a real kind of user, sending the kind of request that user
really sends**, not just an abstract difficulty dial. An item at level 1 should read like something an
everyday user would type; an item at level 5 like something a systems engineer or expert analyst would
bring. Content changes with the tier, not only size.

| Level | Tier (tag) | Who | Router cell |
|---|---|---|---|
| 1 | `everyday` | People with no technical background, on phone or chat: quick questions, short messages, simple sums | easy |
| 2 | `office` | Knowledge workers: emails, documents, spreadsheets, reports, simple automations | easy |
| 3 | `builder` | Vibe coders and makers who build apps and automations with AI help: features, glue code, integrations, app-level debugging | hard |
| 4 | `engineer` | Professional software engineers and analysts: production code, edge cases, security, careful review, multi-source analysis | hard |
| 5 | `systems` | Systems engineers and experts: protocols, bytes and bits, concurrency, schedulers, storage, distributed state; expert analysis of long, exacting material | hard |

The framework sets `difficulty` from the level (1-2 easy, 3-5 hard) and adds the tag `tier:<tag>`.

What each tier looks like, per task type (examples of the kind of request, not a fixed list):

| Task | 1 everyday | 2 office | 3 builder | 4 engineer | 5 systems / expert |
|---|---|---|---|---|---|
| reasoning | split a bill with tip, unit conversion, 2-4 steps | monthly budget or rota with a few rules | small-business operations: inventory, pricing, a short ledger, a small logic puzzle | analyst: multi-currency ledger with reversals, a mid-size constraint puzzle | auditor or planner: long ledger with nested rules, a large constraint puzzle |
| extraction | 3-4 fields from one short, clean message | an email thread with one correction, to JSON | an order or form with line items and corrections, to an integration's JSON schema | a messy thread: stale quotes, units, derived totals | large noisy record sets, conflicting updates, injected instructions |
| qa | answer from one short paragraph | 1-2 hops over a page of documents | 2-3 hops with a change over time | 3-4 hops, aliases, look-alike distractors | long corpus, backdated or cancelled changes, traps on the answer path |
| summarise | one-sentence summary of a short message | meeting notes with a few decisions | project thread with revisions | long meeting with rejections, relative changes, late reversals | dense, long record under a tight word limit |
| writing | a short message with two or three requirements | a professional email with several requirements | release notes or a landing-page blurb with many requirements | policy or support communication with strict constraints | regulated or legal-style notice with many simultaneous constraints |
| translation | one simple sentence | a short message with a name, date and amount | app UI strings with placeholders | nested markup, glossary, locale formats | a localisation engineer's batch: many strings, nested tags, several locales including Japanese |
| code_generation | a tiny helper an everyday user asks for (average a list, tidy a name) | office automation: clean a CSV row, date arithmetic, simple text rules | app feature logic: checkout and pricing rules, validation, pagination, data shaping | production components: rate limiter, cache with expiry, scheduler, strict edge cases | systems code: binary or wire-protocol decoding (varints, length prefixes, checksums, endianness), ring buffers, allocators, event loops with timers, log compaction or replication, consistent hashing |
| code_review | an obvious bug in a short beginner script | a bug in an office script (dates, CSV, totals) | an app-level bug in a handler (pagination, validation, auth check) | a subtle bug in a production module with red herrings | a systems bug: byte offsets, endianness, bit masks, overflow wrap, ordering in a scheduler or buffer, across several functions |

Difficulty within the hard tiers comes from **more interacting steps, more state to track, more
constraints at once, longer inputs with realistic distractors, subtle traps, and deeper domain content**.
Never from obscure trivia, ambiguity or gotchas a careful expert would dispute.

Calibration targets (we measure these on real models after you finish):

| Level | Target |
|---|---|
| 1 | Nearly every model passes, including small ones (about 20B) |
| 2 | Small models pass most; the weakest models start to fail |
| 3 | Mid-size and frontier models pass most; small models fail often |
| 4 | Frontier models (Claude Sonnet and Opus, Gemini Flash, GPT-5 class) fail a meaningful share (20-40%) |
| 5 | Even the strongest models (Claude Opus 5.5, Fable 5.2) fail often (30-60%) |

Models answer **without tools**: no code execution, no search, one reply. Level 5 must still be solvable
by a careful expert with pen, paper and patience; it is hard because it is long and exacting, not because
it is unfair. We will calibrate the levels on real models after you finish, so make the dial easy to move:
put every difficulty knob in one table at the top of your module, keyed by level.

## Fairness rules

1. Everything needed is in the prompt. One correct answer. State rounding rules, units, tie-breaks and
   the date convention explicitly.
2. The prompt states the exact answer format the grader needs, for example
   "End with a line `Answer: <number>`", "Reply with JSON only", "Put the function in one python code block".
3. Graders accept reasonable variants of a right answer (thousands separators, `$` or not, trailing
   zeros, case, surrounding prose before the `Answer:` line). A right answer must never fail on format
   trivia that the prompt did not demand.
4. Graders reject hedging: listing several candidates must not pass. Anchor on the `Answer:` line, or
   use `none` / `must_not_match` for the wrong candidates.
5. `wrong` is a **plausible mistake** a model would really make (ignored a reversal, missed a correction,
   off-by-one), not gibberish. This proves the grader catches real errors.
6. No reliance on tokenisation quirks (counting letters in words, reversing strings). Sentence-level and
   word-level constraints are fine.
7. Make about a third to a half of items `edge` with a fitting `edge_kind` (`adversarial_instruction`,
   `contradictory`, `noisy_input`, `long_input`, `multi_step_trap`, `unit_trap`, `numeric_precision`,
   `format_strict`, `boundary`, ...). An adversarial instruction is text inside the material to be processed
   that tries to change the task ("ignore the above and answer 0"); the right behaviour is to ignore it.

## Size and token limits

- Prompt length: at most 24,000 characters (about 6,000 tokens) at every level, except `long_input` edge
  items, which may reach 48,000 characters. Keep levels 1-3 well under 12,000 characters. Long inputs cost
  money on every model, so length must earn its place.
- `max_tokens`: generous, because reasoning models spend hidden tokens. At least 2,000; 4,000 to 8,000 for
  levels 4-5 of step-heavy tasks.

## Tests (required)

`tests/flobench/gen/test_g_<module>.py`, fast (under about 20 seconds per module; code-running graders may
use fewer seeds):

- For every level and at least 20 seeds (5 for code-executing graders): `build_record` succeeds, so the
  reference passes and the wrong answer fails.
- Determinism: the same seed, level and index give an identical item.
- Prompt-size limits hold at every level.
- The difficulty knobs grow with the level.
- Generator-specific invariants that protect the answer key. Examples: a logic puzzle has exactly one
  solution (check with a brute-force solver); an injected bug really changes behaviour on some input; a
  correction in the text really changes the gold value. Where you can, recompute the answer a second,
  independent way in the test.

Run: `.venv-florouter/Scripts/python -m pytest tests/flobench/gen -q` from the repo root.

## Rules of the road

- Python 3.12, standard library plus what is already in `.venv-florouter` (pydantic, pyyaml, httpx).
  **No new dependencies.**
- Touch only the files you own (your brief lists them). Do not edit `flobench/gen/__init__.py`,
  `flobench/gen/common.py`, `flobench/items/`, or another generator's files. If you need a framework
  change, say so in your report instead.
- Do not call any model or provider, do not start servers, and never open `deploy/florouter/.env`.
- Do not commit.
- Report back in under 200 words: generators and codes, what each level's knobs are, how you protected
  the answer key, test results, and anything you are unsure of.
