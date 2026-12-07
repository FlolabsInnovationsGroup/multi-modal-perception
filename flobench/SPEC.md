# FloBench: benchmark spec

FloBench measures how well real LLMs do each kind of work, and writes the result as the score
table FloRouter reads (SRS FR-22). It is the FloBrain side of the architecture: benchmarks ->
score table -> policy lookup. A wrong number here becomes a wrong routing decision, so the
rules below favour objective grading, honest sample sizes and reproducibility.

Package: `flobench/` at the repo root. Python 3.12, `.venv-florouter` (httpx, pyyaml, pydantic;
add nothing else). Models are always called through the LiteLLM proxy by model name, so provider
keys live only in LiteLLM (SRS FR-3). Cost comes from LiteLLM's `x-litellm-response-cost`
response header, tokens from `usage`, latency from the client clock. No price table.

## What is measured

A **cell** is (task type, difficulty). Task types: summarise, extraction, code_generation,
code_review, qa, reasoning, writing, translation. Difficulty: easy, hard (definitions in
`demo/prompts/SPEC.md`). Within a cell every item has a **case class**:

- `typical`: an everyday request of the kind real users send. Sets the average pass rate.
- `edge`: a request built to find where a model breaks, tagged with an `edge_kind`:
  `boundary`, `ambiguous`, `adversarial_instruction` (an instruction hidden in the material to
  be processed), `long_input`, `noisy_input` (typos, OCR junk, mixed scripts), `multilingual`,
  `format_strict`, `contradictory`, `trivial_or_empty`, `numeric_precision`, `rare_domain`,
  `multi_step_trap`, `unit_trap`.

Every cell reports a pooled pass rate (what the score table carries), plus typical-only and
edge-only pass rates, each with n and a 95% Wilson interval. Edge items must be fair: a careful
expert would pass them, and the grader must not depend on taste.

## Item file format

`flobench/items/<task_type>.jsonl`, one JSON object per line, UTF-8:

```json
{"id": "reasoning-h-t-007", "task_type": "reasoning", "difficulty": "hard", "case_class": "typical",
 "edge_kind": null, "source": "synthetic", "prompt": "...", "system": null, "max_tokens": 600,
 "grader": {"type": "number", "answer": 42.5, "tolerance": 0.01},
 "reference": "Working... Answer: 42.5", "wrong": "Answer: 41", "tags": ["finance"], "notes": ""}
```

- `id`: `<task>-<e|h>-<t|e>-<NNN>`, unique. `source`: `synthetic` or `flolabs_real` (real FloLabs
  prompts need consent and redaction first, SRS NFR-9; FR-23 wants real prompts in the end).
- `prompt` is the whole user message and must tell the model the answer format the grader needs
  (for example "End with a line `Answer: <number>`", "Reply with JSON only", "Put the function in
  one python code block"). `system` is optional.
- `reference` is an answer that must PASS the item's own grader, and `wrong` one that must FAIL
  it. `python -m flobench validate` runs both, so every grader is proven to discriminate. Items
  whose grader includes a judge are exempt from this self-test (marked `"selftest": false`).
- The held-out split is derived, never stored: `heldout` if `int(sha256(id)[:8], 16) % 5 == 0`,
  else `dev`. Held-out items must never train the classifier (FR-23).

## Graders (`flobench/graders.py`)

Deterministic first. Each returns pass/fail plus a short reason. `grader.type`:

| type | Fields | Passes when |
|---|---|---|
| `exact` | `answers: [..]`, `normalize` (default lower, trim, strip punctuation) | normalised output equals an accepted answer |
| `number` | `answer`, `tolerance` (relative, default 0.0), `abs_tolerance` | the number after the last `Answer:` (else the last number) matches |
| `json` | `gold`, `mode` (`strict` or `subset`), `numeric_tolerance` | output (fences stripped) parses and matches gold |
| `regex` | `must_match: [..]`, `must_not_match: [..]` | all must_match hit and no must_not_match hits |
| `contains` | `all: [..]`, `none: [..]`, `any_of: [[..],..]` (case-insensitive) | required facts present, forbidden text absent |
| `constraints` | any of `max_words`, `min_words`, `max_sentences`, `min_sentences`, `sentences` (exact), `paragraphs` (exact, blank-line separated), `paragraph_starts` (first word of each paragraph, in order, case-insensitive), `max_words_per_sentence`, `min_words_per_sentence`, `phrase_positions` (`[{phrase, paragraph, sentence?}]`: the phrase sits in that paragraph, optionally in that sentence or `"last"`), `paragraph_figures` (every paragraph contains exactly one of the listed figures), `max_word_repeats` with `repeat_ignore` (no word, ignoring case and words with digits, used more often), `forbidden_chars` (string of characters that must not appear), `bullets`, `starts_with`, `ends_with`, `must_include`, `must_not_include`, `language_script` | every stated constraint holds |
| `code` | `entry` (function name), `tests: [{"call": "f(2,3)", "expect": 5}, ...]` or `test_code`, `timeout_s` | the first python code block runs in a subprocess (no network, temp dir, timeout, memory cap) and every test passes |
| `judge` | `rubric: [..]` (each a yes/no question), `min_yes` | a judge model, never the model under test, answers yes to at least `min_yes` rubric questions. Run at temperature 0 with the rubric and the item only; judge model set in config |
| `all` | `graders: [..]` | every sub-grader passes (use to combine an objective check with a judge) |

Use `judge` only where no objective check exists (open writing, summary quality) and always
combine it with objective constraints through `all`. Prefer objective checks for translation
(`contains` for key terms in the target language plus `constraints` on script), summarisation
(`contains` for the facts that must survive, `constraints` on length) and review (`contains` for
the defects that must be named).

## Run

`python -m flobench run --models a,b,c [--tasks ..] [--difficulties ..] [--limit N] [--split dev|heldout|all] [--max-usd 5] [--concurrency 4] [--repeats 1] [--out flobench/runs/<name>]`

- Calls `POST <litellm>/v1/chat/completions` with `temperature 0` (config), the item's `max_tokens`,
  retries transient errors twice, and records one line per (model, item, repeat) in
  `results.jsonl`: ids, model, response text, grader verdict and reason, tokens in and out,
  cost, latency, HTTP status, error. Request errors and grader errors are not verdicts on the
  answer: they are left out of n and of the pass rate and reported separately (count and share
  of attempts per cell).
- Resumable (skips finished pairs), stops cleanly when `--max-usd` is reached, never prints keys.
- `--dry-run` prints the plan and a cost estimate from a probe of 3 items per model.
- Model versions are read from the response `model` field and recorded.

## Output

`python -m flobench scores --run <dir>` writes `score_table.json` in FloRouter's format
(`{"rows": [...]}`, fields exactly as `ScoreRow` in `florouter/score_table.py`: task_type,
difficulty, model, model_version, pass_rate, n_items, cost_per_request_usd, latency_p50_ms,
latency_p95_ms, grader, tested_at) and `cells.json` with, per model and cell: n, pooled,
typical and edge pass rates, Wilson 95% intervals, per-edge-kind pass rates, error counts. It
refuses to write a row when n is below `--min-items` (default 30) and says which cells are thin.

`python -m flobench report --run <dir>` prints a plain table: cells with the fewest items,
widest intervals, where models differ by more than their intervals, and the cheapest model that
clears a given quality bar per cell (a preview of what the router would pick).

## Sizing guidance (put in the README)

With n items and a true pass rate near 0.85, the 95% interval is about plus or minus 2 * sqrt(0.85 *
0.15 / n): n = 16 gives about 18 points, 60 about 9, 300 about 4. The seed bank of 16 items per
cell is for checking the pipeline and spotting large gaps. A score table the router can trust
needs 300 or more graded items per cell, from real FloLabs work (FR-23).
