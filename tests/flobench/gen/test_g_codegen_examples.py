"""Every code generator: the two worked examples in a prompt expose at least one plausible mistake.

A pair of examples on which every mistake variant gives the right output teaches nothing about the rules
that matter (an alphabetical key order that happens to match the recency order, for instance).
"""
from __future__ import annotations

import copy
import random

import pytest

from flobench.gen import g_codegen_helpers, g_codegen_machines, g_codegen_rules, g_codegen_stateful, g_codegen_systems
from flobench.gen.g_codegen_util import assemble, plain, safe_call
from flobench.sandbox import same

MODULES = (g_codegen_helpers, g_codegen_rules, g_codegen_stateful, g_codegen_systems, g_codegen_machines)


def _domains(mod, level):
    pools = getattr(mod, "POOLS", None)
    if pools:
        return pools[level]
    return mod.DOMAINS


@pytest.mark.parametrize("mod", MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_examples_expose_a_mistake(mod):
    for level in mod.LEVELS:
        kn = mod.LEVELS[level]
        for cls in _domains(mod, level):
            for i in range(3):
                rng = random.Random(f"examples:{mod.__name__}:{level}:{cls.__name__}:{i}")
                dom = cls(rng, level, kn, None)
                built = assemble(dom, rng, kn, None)
                if built is None:
                    continue
                assert len(built.examples) == 2
                hidden = {t["call"] for t in built.tests}
                muts = [m for m in dom.mutants()]
                exposed = 0
                for call, val in built.examples:
                    assert call not in hidden
                    assert same(plain(eval(call, {dom.entry: lambda *a: dom.run(copy.deepcopy(a))})), val)
                    for m in muts:
                        kind, got = safe_call(lambda *a: eval(call, {dom.entry: m.fn}), ())
                        if kind != "ok" or not same(got, val):
                            exposed += 1
                assert exposed >= 1, (mod.__name__, level, cls.__name__, i)
