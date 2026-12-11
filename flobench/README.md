# FloBench

FloBench measures how well real LLMs do each kind of work and writes the result as the
score table FloRouter reads (SRS FR-22): benchmarks -> score table -> policy lookup.
The binding spec is [SPEC.md](SPEC.md); this file is how to use it.

> **Status: nothing here has been run against real providers yet.** The harness is tested
> against an httpx mock and a small fake OpenAI-style server (`tests/flobench/fake_llm_server.py`), and the
> offline path against the item bank's own reference answers. The LiteLLM template, the cost
> header handling and the judge have not met a real proxy or a real model. Expect to fix
> small things on the first live run; start with `estimate` and a small `--max-usd`.

## What you need

- Python 3.12 with `.venv-florouter` (httpx, pyyaml, pydantic; pytest for the tests). Nothing else.
- For live runs, a **LiteLLM proxy**. FloBench never holds provider keys: it calls the proxy by
  model name and the proxy holds the keys (SRS FR-3). Template: [litellm.bench.yaml](litellm.bench.yaml).
- Keys (see [.env.example](.env.example)):
  - in the proxy's environment: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` (only the
    providers you test), `LITELLM_MASTER_KEY`;
  - in FloBench's environment: `LITELLM_API_KEY` (the key FloBench presents to the proxy).
- Settings live in [config.yaml](config.yaml) (proxy URL, key variable name, judge model,
  temperature 0, default max_tokens, timeouts, sandbox limits); every one can be overridden by a
  `FLOBENCH_*` environment variable.

## Run the benchmark

```bash
PY=.venv-florouter/Scripts/python          # Windows Git Bash; .venv-florouter/bin/python elsewhere

# 0. the proxy (separate environment; LiteLLM is not a FloBench dependency)
litellm --config flobench/litellm.bench.yaml --port 4000

# 1. check the items (schema, ids, vocab, every grader's reference/wrong self-test)
$PY -m flobench validate                                   # all flobench/items/*.jsonl
$PY -m flobench validate flobench/items/qa.jsonl           # just some files

# 2. plan + cost estimate from a 3-item probe per model (makes 3 real calls per model)
$PY -m flobench estimate --models openai/gpt-4o-mini,anthropic/claude-haiku-4-5 --split dev

# 3. run (resumable: re-run the same command to continue; one result line per model/item/repeat)
$PY -m flobench run --models openai/gpt-4o-mini,anthropic/claude-haiku-4-5 \
    --max-usd 5 --concurrency 4 --out flobench/runs/first
#   options: --tasks qa,reasoning  --difficulties hard  --limit 8 (per cell)  --split dev|heldout|all
#            --repeats 3  --retry-errors (redo lines that ended in a request or grader error)  --dry-run

# 4. score table + per-cell detail, then a readable report
$PY -m flobench scores --run flobench/runs/first            # --min-items 30 by default
$PY -m flobench report --run flobench/runs/first --bar 0.85
```

What a run records (`<run>/results.jsonl`, one JSON line per model/item/repeat): ids, model,
model version (from the response's `model` field), response text, grader verdict and reason,
`grader_error`, tokens in/out (`usage`), cost (`x-litellm-response-cost`), latency (client
clock), HTTP status, error, attempts. Request errors and grader errors are left out of n
and the pass rate and reported separately (count and share of attempts per cell); `scores`
warns about every cell where errors exceed 20% of attempts. Transient errors (connection, timeout, 408/409/425/429/5xx) are retried twice.
`run.json` holds the run's settings and status; no key is ever written or printed.

**Budget.** `--max-usd` counts every cost recorded in the run directory, model calls and judge
calls, across resumed sessions. When it is reached the runner stops starting new calls and lets
in-flight ones finish (overshoot is at most `--concurrency` calls). A resumed run with the same
cap does nothing; raise the cap to continue. Cost comes only from LiteLLM's header: without it
(any server that is not LiteLLM) the budget cannot see the spend, and the runner warns.

## Outputs

- `cells.json`: per model and cell (task type x difficulty): n items, pooled / typical / edge
  pass rates with 95% Wilson intervals, per-edge-kind pass rates, request and grader error
  counts with their share of attempts, cost per request, latency p50/p95, graders used, stale-item count.
- `score_table.json`: `{"rows": [...]}` with exactly the fields of FloRouter's `ScoreRow`
  (`florouter/score_table.py`). A cell with fewer than `--min-items` items (default 30) gets
  **no row** (n counts only items with an error-free result); `scores` lists those thin cells,
  saying when a cell was mostly errors. `tested_at` is the cell's oldest result, and `scores`
  warns when a cell mixes model versions. With repeats, a cell's pass rate is the mean of
  per-item pass rates and n is the number of items (repeats do not shrink the interval).

### Hand the score table to FloRouter

FloRouter reads the table from the path or URL in `florouter/config/policy.yaml`
(`score_table.source`), or from `FLOROUTER_SCORE_TABLE`, which overrides it:

```bash
cp flobench/runs/first/score_table.json data/score_table.json
FLOROUTER_SCORE_TABLE=data/score_table.json   # or set score_table.source in policy.yaml
```

FloRouter refreshes it every `refresh_seconds`, keeps its last good copy if the file is
unreadable, and stops routing to a model whose newest row is older than `staleness_days`.
Rows only cover models you benchmarked; the model names must be the LiteLLM names FloRouter
routes to. Check `report`'s "cheapest model clearing the bar" section: it previews what the
router will pick.

## Sizing guidance

With n items and a true pass rate near 0.85, the 95% interval is about plus or minus
2 * sqrt(0.85 * 0.15 / n): **n = 16 gives about 18 points, 60 about 9, 300 about 4.** The seed
bank of 16 items per cell is for checking the pipeline and spotting large gaps; it is far too
small to rank models that are within a few points of each other (this is why `scores` refuses
cells under 30 items by default). A score table the router can trust needs **300 or more
graded items per cell, from real FloLabs work** (FR-23). Repeats (`--repeats`) measure a
model's run-to-run noise; they do not add items.

## Add a model

Nothing to register. Any model the proxy can reach is called by its LiteLLM name:
`--models openai/<model>`, `anthropic/<model>`, `gemini/<model>`. For another provider, add a
wildcard route to `litellm.bench.yaml` with its key variable (`os.environ/<VAR>`, never a value)
and set that variable in the proxy's environment. The judge model (`judge_model` in config.yaml)
must not be a model under test: the judge grader refuses to grade answers of its own model
(names are compared loosely, so `claude-sonnet` and `anthropic/claude-sonnet-4-5` count as the
same), and those items become grader errors.

## Generated items (v2): five user tiers

The hand-written hard items in `flobench/items` were too easy: strong models scored 94-100% on
them. `flobench/gen` generates items from code instead. Each generator builds an item from a seed
and a level, and computes the answer key itself, so keys are right by construction and the level
can be raised when models catch up. Levels are real user tiers: 1 everyday user, 2 office power
user, 3 builder or vibe coder, 4 professional engineer, 5 systems engineer. Tiers 1-2 score the
router's `easy` cell and tiers 3-5 its `hard` cell. The rules are in `flobench/gen/CONTRACT.md`.

    python -m flobench generate --list
    python -m flobench generate --out flobench/items_v2 --seed v2-2026-12-07 --per-cell 6
    python -m flobench run --models <names> --items flobench/items_v2

`flobench/items_v2` is the 240-item set used on 7 Dec 2026 (6 items per task and tier). A new
seed gives fresh items no model has seen. For reasoning models, set `FLOBENCH_MIN_MAX_TOKENS`
(for example 16000) so answers are not cut off, and `FLOBENCH_MAX_MAX_TOKENS` to a model's
output limit when it is lower (Cohere: 8000 for command-a, 4000 for command-r7b).

## Items and graders

Items are `flobench/items/<task_type>.jsonl`, format in SPEC.md. `validate` checks: JSON per
line, UTF-8 without BOM, unknown or missing fields, id format `<task>-<e|h>-<t|e>-<NNN>` and
that its letters match the item, unique ids across files, task/difficulty/case-class/edge-kind
vocabulary, `edge_kind` present iff `case_class` is `edge`, the task type matching the file
name, every grader spec (unknown fields, bad regexes, test calls that do not parse), and that
`reference` passes and `wrong` fails the item's grader unless `"selftest": false` (required for
judge items). It prints one `ERROR <file>:<line> [<id>]: ...` per problem, one summary line per
file, and exits 1 on any problem. The held-out split (`sha256(id)` rule) is derived, never stored.

Grader notes beyond the SPEC table:

- `exact`: default normalisation is NFKC, casefold, strip punctuation, collapse whitespace,
  trim, and unwrap a whole-output code fence; `"normalize": ["trim"]` (or `false`) is stricter.
- `number`: the first number after the last `Answer:` (markdown bold ignored), else the last
  number; handles `1,234.5`, `-3.5` and the Unicode minus, `1.5e3`; a hyphen after a digit or
  letter (`2023-05`) is not a minus. Passes when `|got - answer| <= max(abs_tolerance,
  tolerance * |answer|)`.
- `json`: only a surrounding code fence is stripped, so prose around the JSON fails. Options
  `case_insensitive` (strings) and `unordered_lists`.
- `contains` / `constraints`: case-insensitive, NFKC, `*` and backticks ignored, whitespace
  collapsed. Words are whitespace tokens with a letter or digit; sentences end at `. ! ?`
  followed by space (or `。！？`), with `*`/`_` emphasis ignored and `e.g. i.e. vs. Mr. Mrs. Dr.`,
  `etc.` (unless the next word is capitalised) and list numbers like `1. ` not ending a sentence; bullets are lines starting `-`, `*`, `•`, `+` or `1.`/`1)`;
  `language_script` takes a Unicode script name (or a list, e.g. `["Han","Hiragana","Katakana"]`)
  and passes when at least 80% of letters (or `min_fraction`) are in it.
- **Negation-aware forbidden phrases** (`contains.none`, `constraints.must_not_include`): a
  forbidden phrase does not count when (a) it sits inside a quoted string (`"..."`, `“...”`,
  `‘...’`, `'...'`) or an inline code span (`` `...` ``), except for code-like phrases (containing `( ) [ ] =`
  or a quote or backtick), which count even there, or (b) a negator governs it: `not`,
  `no`, `never`, `without`, `nothing`, `none`, `nobody`, `unable`, `neither`, `nor`, `cannot`, any `...n't` word,
  `not able`, `unable to`, `rather than` or `instead of` at most 3 words before the phrase in the same clause. Clauses end at
  `. ! ? ; : , ( )` or a newline and at the words `but however although though yet whereas and
  because so while`. `not only/just/merely/simply X` and `nothing but X` assert X, so they do
  not negate. Any other occurrence counts. So "this is not a syntax error" passes an item that
  forbids "syntax error", "not only a syntax error but also..." fails it. This is a heuristic:
  items should not rely on subtle negation.
- `code`: the first ```` ```python ```` block (else the first untagged block) runs with the
  tests in the sandbox below; `tests` compare with JSON values (tuples compare as lists, `True`
  is not `1`, subclasses of built-ins such as `Counter` or namedtuples compare as their built-in
  value, any other type fails, floats within `float_tolerance`, default 1e-9) or `"raises": "ValueError"`;
  `test_code` is Python with asserts.
- `judge`: temperature 0; the prompt holds the rubric, the item's system/user text and the
  answer, nothing about which model answered. The reply must be exactly one `<n>: yes|no` line
  per question; anything else is a grader **error** (never a pass). Must sit inside `all` with an
  objective grader; `all` runs the objective graders first and calls the judge only if they pass.

### The code sandbox

Model-written code never runs in the harness process. Each grading starts the base Python
interpreter in isolated mode (`-I`) in a fresh temp dir (its cwd, HOME and TEMP; deleted
afterwards) with a scrubbed environment (no inherited variables, so no API keys), a wall-clock
timeout (default 10 s), stdout/stderr caps (the child is killed past 1 MB) and a memory cap:
on Windows a Job Object (512 MB, one process only, everything killed when the job closes), on
POSIX rlimits (address space, CPU, file size, no new processes). Inside the child, `solution.py`
is read and compiled and the allowed modules are imported first; then an audit hook (PEP 578;
cannot be removed from Python, and it has no off switch or state the answer can reach) goes on
for good. It blocks sockets, process creation, file access outside the temp dir (read-only
access to the Python installation stays allowed), frame and object introspection
(`sys._getframe`, `sys._current_frames`, `sys.settrace`, `gc`, a traceback's `tb_frame`) and
every import outside an allowlist of pure standard-library modules (`math`, `re`, `json`,
`datetime`, `collections`, `itertools`, `functools`, `decimal`, `fractions`, `statistics`,
`typing`, `dataclasses`, `heapq`, `bisect`, `csv`, `io`, `enum`, `zoneinfo` and similar);
`os` and `sys` stay importable with their dangerous calls blocked. The child never sees the
expected values: it returns each call's result as JSON read through the built-in types' own
methods (an object whose `__eq__` always returns True is not data and fails) and the harness
compares. `test_code` asserts still run inside the child, so they can be fooled that way; the
item bank uses `tests`. The POSIX branch has not been exercised (developed on Windows).

The audit hook is not a kernel boundary: native code or an interpreter bug could get around
it. The sandbox protects the host from careless or overreaching model code; for untrusted
production use of the code grader (code from unknown users, or hostile code), run it inside a
container or VM with no network and a throwaway filesystem.

## Testing without an API key

The models under test can answer offline (for example Claude Code subagents playing Haiku,
Sonnet and Opus) and FloBench grades their answers with the same graders and writes the same
results and score files.

```bash
# 1. answer sheets: prompts only, in batches of 64 per task
$PY -m flobench export --out flobench/runs/sheets --split all --batch-size 64
#    -> flobench/runs/sheets/<task>_<n>.jsonl, lines {"id", "system", "prompt", "max_tokens"}
#    -> flobench/runs/sheets/MANIFEST.json (sheet id -> item id per batch)

# 2. each answerer gets batch files only (NOT MANIFEST.json) and writes one line per prompt:
#    {"id": "<the sheet id>", "answer": "<the full answer>"}

# 3. grade one model's answers into a run directory (repeat per model, same --out)
$PY -m flobench import --model claude-haiku --version "claude-haiku via Claude Code, 2026-11" \
    --answers answers/haiku/ --manifest flobench/runs/sheets/MANIFEST.json --out flobench/runs/offline1

# 4. scores and report as usual; prices are optional and user-supplied
$PY -m flobench scores --run flobench/runs/offline1 --prices flobench/prices.yaml
$PY -m flobench report --run flobench/runs/offline1 --prices flobench/prices.yaml
```

- Sheets carry no grader, reference, wrong answer, tags, notes, case class or edge kind, and the
  sheet ids are opaque hashes because item ids encode difficulty and case class. Keep
  `MANIFEST.json` and `flobench/items/` away from answerers.
- `import` refuses the whole file (exit 3, nothing written) if any line has a `grader`,
  `reference` or `wrong` key: a sign the answerer saw the answer key. Missing answers are
  recorded as failures with reason `no answer`; unknown ids and duplicates (first one kept) are
  reported. The expected set is the manifest's items (or, without a manifest, every item of
  the answered task types). Plain item ids are accepted as well as sheet ids.
- Offline result lines have `source: "offline"`, tokens estimated as characters / 4
  (`tokens_estimated: true`), and null cost and latency. In `cells.json` cost and latency are
  null. In `score_table.json`, cost comes from `--prices` ([prices.yaml](prices.yaml): USD per
  million input/output tokens; the shipped entries are commented-out UNVERIFIED placeholders,
  fill in real prices yourself) times the estimated tokens; with no price the row's cost is 0
  and latency is always 0, and `scores` prints a loud warning. A router fed zero costs will
  think those models are free, so do not ship an offline table without prices.
- Judge items need a judge model reachable through the proxy; without a key they become
  grader errors (left out of n and the pass rate, reported separately). The current item bank has no judge items.
- Offline answers are not produced under the live runner's conditions (no temperature 0 or
  max_tokens enforcement, a different system prompt around the answerer), so treat an offline
  table as a preview, not a measurement of the API models.

## Tests

```bash
.venv-florouter/Scripts/python -m pytest tests/flobench -q
```

The tests cover every grader with passing, failing and nasty outputs (code fences, Unicode,
empty and huge output; infinite loops, memory hogs, file reads outside the temp dir, sockets
and subprocesses in the sandbox), the judge's refusal, blindness and strict parsing, validate's
error reporting, the held-out split, Wilson intervals against hand-computed values, resume and
the budget stop, export/import, and an end-to-end run against a self-contained fake
OpenAI-style server (`tests/flobench/fake_llm_server.py`, in a thread on a free port) whose `score_table.json` loads through `florouter.score_table.parse_rows`.
