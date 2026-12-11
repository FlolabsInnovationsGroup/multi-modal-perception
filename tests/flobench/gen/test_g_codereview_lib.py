"""The function library behind the code-review generators: each function meets its hand-written
expectations, alone and with every red-herring rewrite applied (so herrings really are equivalent)."""
import ast

import pytest

from flobench.gen import g_codereview_findbug as fb
from flobench.gen.g_codereview_lib import BY_NAME, LIBRARY, MODULES, dep_closure, run_suite, suite_matches_expected


def _code(names, all_herrings: bool) -> str:
    imports = []
    for n in names:
        for imp in BY_NAME[n].imports:
            if imp not in imports:
                imports.append(imp)
    lines = [fb.Line(t, None, "import") for t in imports] + [fb.Line("", None, "blank")]
    for n in names:
        herr = set(range(len(BY_NAME[n].herrings))) if all_herrings else set()
        lines += fb._fn_lines(n, herr) + [fb.Line("", None, "blank")]
    return fb.render(lines)


@pytest.mark.parametrize("fn", [f.name for f in LIBRARY])
@pytest.mark.parametrize("herrings", [False, True])
def test_function_meets_expectations(fn, herrings):
    names = dep_closure([fn])
    code = _code(names, herrings)
    assert suite_matches_expected(run_suite(code, names)) == []


def test_library_shape():
    assert len(LIBRARY) >= 20
    assert len({f.name for f in LIBRARY}) == len(LIBRARY)
    assert len(MODULES) >= 6
    for f in LIBRARY:
        assert f.src.isascii()
        tree = ast.parse(f.src)
        assert len(tree.body) == 1 and isinstance(tree.body[0], ast.FunctionDef) and tree.body[0].name == f.name
        assert ast.get_docstring(tree.body[0]), f"{f.name} needs a docstring (it is the spec)"
        assert len(f.tests) >= 4, f"{f.name} needs at least 4 test inputs"
        for d in f.deps:
            assert BY_NAME[d].module == f.module
        rows = [r.strip() for r in f.src.split("\n")]
        for old, new in f.herrings:
            assert rows.count(old) == 1, (f.name, old)
            assert old != new
        for old, new, cls, _label in f.custom:
            assert rows.count(old) == 1, (f.name, old)
            assert cls in (1, 2, 3, 4)


def test_runner_catches_infinite_loops():
    code = "def page_count(total_items, per_page):\n    while True:\n        pass\n"
    res = run_suite(code, ["page_count"])
    assert all(v == ("exc", "Timeout") for v in res.values())
