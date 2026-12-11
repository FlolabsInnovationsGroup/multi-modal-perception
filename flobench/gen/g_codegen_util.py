"""Shared machinery for the code_generation generators (g_codegen_rules, g_codegen_stateful).

No generator is registered here. A *domain* is one spec family: it holds rule objects with
random parameters, a reference model (`run`, plain Python over the rule objects), and a
source writer (`source`) that emits a reference solution from the same rules, optionally with
one injected mistake. The two paths are independent code, so agreement between them on every
hidden test is a real check of the answer key.

`assemble` builds the hidden tests:
  1. boundary inputs aimed at every rule, plus random inputs;
  2. for every plausible single mistake (adjacent rules swapped, an off-by-one, wrong rounding,
     a skipped rule, a wrong tie-break), it searches for an input that tells the mistake apart
     and adds it, so the suite is "mutation adequate";
  3. it picks one killed mistake as the item's `wrong` answer.
"""
from __future__ import annotations

import copy
import json
import random
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from flobench.sandbox import same

ALLOWED_IMPORTS_TEXT = (
    "Use only the Python standard library (for example `math`, `collections`, `heapq`, `bisect`); "
    "no third-party packages, no input(), no printing, no file or network access."
)


class SpecBug(RuntimeError):
    """The reference model and the reference source disagree: a bug in the generator itself."""


def py_block(src: str) -> str:
    return "```python\n" + src.strip("\n") + "\n```"


def compile_entry(src: str, entry: str) -> Callable:
    ns: dict[str, Any] = {"__name__": "flobench_gen_check"}
    exec(compile(src, "<generated>", "exec"), ns)  # our own generated code, never model output
    return ns[entry]


def plain(v: Any) -> Any:
    """The JSON value the sandbox would send back (tuples become lists)."""
    return json.loads(json.dumps(v))


def safe_call(fn: Callable, args: tuple) -> tuple[str, Any]:
    try:
        return "ok", plain(fn(*copy.deepcopy(args)))
    except Exception as exc:  # noqa: BLE001 - a mutant may raise; that counts as a difference
        return "err", type(exc).__name__


def agrees(fn: Callable, args: tuple, want: Any, tol: float = 1e-9) -> bool:
    """Same comparison as the grader (floats within 1e-9, everything else exact)."""
    kind, got = safe_call(fn, args)
    return kind == "ok" and same(got, want, tol)


def call_text(entry: str, args: tuple) -> str:
    return f"{entry}({', '.join(repr(a) for a in args)})"


def indent(lines: list[str], n: int) -> list[str]:
    pad = " " * n
    return [pad + ln if ln else ln for ln in lines]


def adjacent_swaps(order: list[int], rng: random.Random, n: int, movable: Callable[[int, int], bool]) -> list[int]:
    """Apply n random adjacent transpositions among positions where movable(a, b) holds."""
    order = list(order)
    for _ in range(n):
        pairs = [i for i in range(len(order) - 1) if movable(order[i], order[i + 1])]
        if not pairs:
            break
        i = rng.choice(pairs)
        order[i], order[i + 1] = order[i + 1], order[i]
    return order


@dataclass
class Mutant:
    kind: str  # swap | obo | rounding | detail | tiebreak | skip | format | case
    label: str  # human description, e.g. "rules 3 and 4 swapped"
    src: str
    rule: Optional[int] = None  # index into dom.rules, when the mistake is about one rule
    fn: Optional[Callable] = None
    killed: bool = False


class Domain:
    """Base class. Subclasses set `entry` and implement the methods below."""

    entry: str = ""
    rules: list = []
    supports: tuple[str, ...] = ("boundary", "adversarial_instruction")

    def run(self, args: tuple) -> Any:  # reference model
        raise NotImplementedError

    def source(self, order: Optional[list[int]] = None, muts: Optional[dict[int, str]] = None,
               gmut: Optional[str] = None) -> str:
        raise NotImplementedError

    def random_args(self, rng: random.Random) -> tuple:
        raise NotImplementedError

    def boundary_args(self, rng: random.Random, per_rule: int) -> list[tuple]:
        raise NotImplementedError

    def example_args(self, rng: random.Random) -> tuple:
        """Inputs for the two worked examples in the prompt (default: like the random tests)."""
        return self.random_args(rng)

    def spec(self) -> str:
        raise NotImplementedError

    def signature(self) -> str:
        raise NotImplementedError

    def rule_no(self, idx: int) -> int:
        """1-based number of rule `idx` as printed in the spec."""
        return idx + 1

    def swappable(self, a: int, b: int) -> bool:
        return True

    def global_mutants(self) -> list[tuple[str, str]]:
        return []

    def mutants(self) -> list[Mutant]:
        n = len(self.rules)
        out: list[Mutant] = []
        base = list(range(n))
        for i in range(n - 1):
            if self.swappable(i, i + 1):
                order = base[:i] + [i + 1, i] + base[i + 2:]
                out.append(Mutant("swap", f"rules {self.rule_no(i)} and {self.rule_no(i + 1)} applied in the wrong order",
                                  self.source(order=order), rule=i))
        for i, r in enumerate(self.rules):
            for kind in r.muts:
                out.append(Mutant(kind, f"{kind} mistake in rule {self.rule_no(i)}", self.source(muts={i: kind}), rule=i))
            out.append(Mutant("skip", f"rule {self.rule_no(i)} left out",
                              self.source(order=[j for j in base if j != i]), rule=i))
        for kind, label in self.global_mutants():
            out.append(Mutant(kind, label, self.source(gmut=kind)))
        for m in out:
            m.fn = compile_entry(m.src, self.entry)
        return out


@dataclass
class Built:
    tests: list[dict]
    reference: str
    wrong: Mutant
    examples: list[tuple[str, Any]]
    n_boundary: int
    n_random: int
    n_killers: int
    mutants_total: int
    mutants_killed: int
    cases: list[tuple] = field(default_factory=list)


PREFERENCE = {
    "boundary": ("obo",),
    "adversarial_instruction": ("skip",),
    "format_strict": ("format",),
    "ambiguous": ("tiebreak",),
    "trivial_or_empty": ("empty",),
    "noisy_input": ("noisy",),
    "numeric_precision": ("rounding",),
}


def example_exposes(examples: list[tuple[tuple, Any]], mutants: list[Mutant]) -> list[Mutant]:
    """The mutants whose output differs from the expected output on at least one worked example."""
    return [m for m in mutants if any(not agrees(m.fn, a, val) for a, val in examples)]


def pick_examples(dom: Domain, rng: random.Random, hidden: dict, mutants: list[Mutant],
                  tries: int = 300) -> Optional[list[tuple[str, Any]]]:
    """Two example inputs not among the hidden tests whose outputs expose at least one mutant."""
    for t in range(tries):
        make = dom.example_args if t < tries // 2 else dom.random_args
        pair: list[tuple[tuple, Any]] = []
        for _ in range(20):
            a = make(rng)
            key = call_text(dom.entry, a)
            if key in hidden or any(key == call_text(dom.entry, p[0]) for p in pair):
                continue
            pair.append((a, plain(dom.run(copy.deepcopy(a)))))
            if len(pair) == 2:
                break
        if len(pair) == 2 and example_exposes(pair, mutants):
            return [(call_text(dom.entry, a), val) for a, val in pair]
    return None


def assemble(dom: Domain, rng: random.Random, kn: dict, edge_kind: Optional[str]) -> Optional[Built]:
    """Build the hidden tests and pick the wrong answer. None if the wanted mistake is not catchable."""
    ref_src = dom.source()
    ref = compile_entry(ref_src, dom.entry)
    cases: list[tuple] = []
    want: dict[str, Any] = {}

    def add(args: tuple) -> bool:
        key = call_text(dom.entry, args)
        if key in want:
            return False
        out = plain(dom.run(copy.deepcopy(args)))
        if not agrees(ref, args, out):
            raise SpecBug(f"reference source disagrees with the model on {key}")
        want[key] = out
        cases.append(args)
        return True

    per_rule = kn["boundary_per_rule"] * (2 if edge_kind == "boundary" else 1)
    pool = dom.boundary_args(rng, per_rule)
    for a in pool:
        add(a)
    n_boundary = len(cases)
    tries = 0
    while len(cases) < n_boundary + kn["n_random"] and tries < kn["n_random"] * 5:
        tries += 1
        add(dom.random_args(rng))
    n_random = len(cases) - n_boundary

    muts = dom.mutants()
    n_kill = 0
    for m in muts:
        if any(not agrees(m.fn, a, want[call_text(dom.entry, a)]) for a in cases):
            m.killed = True
            continue
        for t in range(kn["kill_tries"]):
            a = rng.choice(pool) if (pool and t % 4 == 3) else dom.random_args(rng)
            if not agrees(m.fn, a, plain(dom.run(copy.deepcopy(a)))):
                if add(a):
                    n_kill += 1
                m.killed = True
                break
    killed = [m for m in muts if m.killed]
    if not killed:
        return None

    pref = PREFERENCE.get(edge_kind or "")
    if pref:
        cands = [m for m in killed if m.kind in pref]
        if not cands:
            return None
    else:  # typical item: any kind of killed mistake, a left-out rule only as a last resort
        kinds = sorted({m.kind for m in killed if m.kind not in ("skip", "format")})
        kind = rng.choice(kinds) if kinds else "skip"
        cands = [m for m in killed if m.kind == kind] or killed
    wrong = rng.choice(cands)

    # Two worked examples, never among the hidden tests, that together tell at least one plausible
    # mistake apart from the right answer (so the examples are not silent on the rules that matter).
    examples = pick_examples(dom, rng, want, killed)
    if examples is None:
        return None

    order = list(range(len(cases)))
    rng.shuffle(order)
    tests = [{"call": call_text(dom.entry, cases[i]), "expect": want[call_text(dom.entry, cases[i])]} for i in order]
    return Built(tests=tests, reference=ref_src, wrong=wrong, examples=examples, n_boundary=n_boundary,
                 n_random=n_random, n_killers=n_kill, mutants_total=len(muts), mutants_killed=len(killed),
                 cases=[cases[i] for i in order])


def show_value(v: Any) -> str:
    return repr(v)
