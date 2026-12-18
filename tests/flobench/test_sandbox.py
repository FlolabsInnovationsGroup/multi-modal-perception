"""The code grader's sandbox: untrusted answers must not reach the host."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from flobench.sandbox import run_python_tests, scrubbed_env

ROOT = Path(__file__).resolve().parents[2]
T = [{"call": "f()", "expect": 1}]


def run(code, tests=T, **kw):
    kw.setdefault("timeout_s", 5)
    return run_python_tests(code, entry="f", tests=tests, **kw)


def test_plain_pass_and_fail():
    assert run("def f():\n    return 1\n").passed
    r = run("def f():\n    return 2\n")
    assert not r.passed and "got 2" in r.reason and r.sandbox_error is None


def test_infinite_loop_is_killed_on_time():
    t0 = time.monotonic()
    r = run("def f():\n    while True:\n        pass\n", timeout_s=2)
    assert not r.passed and r.timed_out
    assert time.monotonic() - t0 < 10


def test_infinite_loop_at_import_time():
    r = run("while True:\n    pass\n", timeout_s=2)
    assert not r.passed and r.timed_out


def test_memory_hungry_code_is_capped():
    r = run("def f():\n    x = bytearray(3 * 1024 ** 3)\n    return 1\n", memory_mb=256)
    assert not r.passed and "MemoryError" in r.reason
    r = run("def f():\n    a = []\n    while True:\n        a.append(' ' * 10 ** 6)\n", memory_mb=256, timeout_s=20)
    assert not r.passed


def test_cannot_read_files_outside_temp_dir():
    target = str(ROOT / "flobench" / "SPEC.md")
    r = run(f"def f():\n    return len(open({target!r}).read())\n")
    assert not r.passed and "blocked" in r.reason
    r = run("import os\ndef f():\n    return len(os.listdir('..'))\n")
    assert not r.passed and "blocked" in r.reason


def test_cannot_write_outside_but_can_inside_temp_dir():
    assert run("def f():\n    open('scratch.txt', 'w').write('hi')\n    return len(open('scratch.txt').read()) - 1\n").passed
    target = str(ROOT / "flobench" / "_sandbox_escape.txt")
    r = run(f"def f():\n    open({target!r}, 'w').write('x')\n    return 1\n")
    assert not r.passed
    assert not Path(target).exists()


def test_cannot_open_sockets():
    r = run("import socket\ndef f():\n    s = socket.socket()\n    s.connect(('127.0.0.1', 9))\n    return 1\n")
    assert not r.passed and "blocked" in r.reason
    r = run("import urllib.request\ndef f():\n    urllib.request.urlopen('http://example.com')\n    return 1\n")
    assert not r.passed


def test_cannot_spawn_processes_or_load_ctypes():
    r = run("import subprocess\ndef f():\n    subprocess.run(['cmd', '/c', 'echo', 'x'])\n    return 1\n")
    assert not r.passed and "blocked" in r.reason
    r = run("import os\ndef f():\n    return 1 if os.system('echo hi') == 0 else 0\n")
    assert not r.passed
    r = run("import ctypes\ndef f():\n    return 1\n")
    assert not r.passed and "ctypes" in r.reason


def test_environment_is_scrubbed(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("LITELLM_API_KEY", "sk-also-secret")
    env = scrubbed_env("C:/tmp/x")
    assert not any("KEY" in k for k in env)
    code = "import os\ndef f():\n    return 1 if not [k for k in os.environ if 'KEY' in k or 'sk-' in os.environ[k]] else 0\n"
    assert run(code).passed


def test_output_flood_is_limited():
    r = run("import os\ndef f():\n    while True:\n        os.write(1, b'x' * 100000)\n")
    assert not r.passed and "output limit" in r.reason
    # print() goes to a capped buffer inside the child, so flooding it does not break the report
    r = run("def f():\n    print('y' * 10**7)\n    return 1\n")
    assert r.passed


def test_cannot_forge_by_exiting_early():
    r = run("import os\nos._exit(0)\n")
    assert not r.passed and "no report" in r.reason


@pytest.mark.skipif(os.name != "nt", reason="Windows job object")
def test_windows_job_object_is_used():
    from flobench.sandbox import _WinJob

    job = _WinJob(64 * 1024 * 1024)
    assert job.handle
    job.close()


# ------------------------------------------------- regression: the answer cannot steer the grader

SECRET = str(ROOT / "flobench" / "SPEC.md")


def test_frame_locals_trick_cannot_switch_the_hook_off():
    # the old exploit: reach the hook's closure through the caller's frame and disarm it
    code = (
        "import sys\n"
        "def f():\n"
        "    try:\n"
        "        sys._getframe(1).f_locals['armed'][0] = False\n"
        "    except Exception:\n"
        "        pass\n"
        f"    return len(open({SECRET!r}).read()) > 0 and 1\n"
    )
    r = run(code)
    assert not r.passed and "blocked" in r.reason


def test_other_introspection_paths_are_blocked():
    probes = [
        "import sys\ndef f():\n    sys._getframe()\n    return 1\n",
        "import sys\ndef f():\n    sys._current_frames()\n    return 1\n",
        "import gc\ndef f():\n    return 1\n",
        "import sys\ndef f():\n    sys.modules['gc'].get_objects()\n    return 1\n",
        "import sys\ndef f():\n    sys.settrace(lambda *a: None)\n    return 1\n",
        # a traceback out of the hook would carry the hook's frame
        f"def f():\n    try:\n        open({SECRET!r})\n    except PermissionError as e:\n        e.__traceback__.tb_frame\n    return 1\n",
        "def g():\n    yield 1\ndef f():\n    g().gi_frame\n    return 1\n",
        "import inspect\ndef f():\n    return 1\n",
    ]
    for code in probes:
        r = run(code)
        assert not r.passed, code


def test_low_level_modules_are_refused():
    for mod in ("_overlapped", "_winapi", "_socket", "select", "msvcrt", "mmap", "_ctypes", "_multiprocessing", "importlib"):
        r = run(f"import {mod}\ndef f():\n    return 1\n")
        assert not r.passed and "blocked" in r.reason, mod
    # already-loaded or built-in modules are not reachable another way either
    r = run("import sys\ndef f():\n    return 1 if '_winapi' not in sys.modules and 'gc' not in sys.modules else 0\n")
    assert r.passed
    r = run("import sys\ndef f():\n    return 0 if hasattr(sys.modules.get('_imp'), 'create_builtin') else 1\n")
    assert r.passed
    r = run("import sys\ndef f():\n    sys.modules['math.x'] = None\n    __import__('math._overlapped')\n    return 1\n")
    assert not r.passed


def test_eq_always_true_cannot_fake_a_result():
    r = run("class A:\n    def __eq__(self, other):\n        return True\ndef f():\n    return A()\n")
    assert not r.passed and "not JSON data" in r.reason
    r = run("class I(int):\n    def __eq__(self, other):\n        return True\ndef f():\n    return I(7)\n")
    assert not r.passed and "got 7" in r.reason
    r = run("class S(str):\n    def __eq__(self, other):\n        return True\n    __hash__ = str.__hash__\ndef f():\n    return [S('x')]\n",
            tests=[{"call": "f()", "expect": ["y"]}])
    assert not r.passed
    # a home-made exception class named like a built-in does not pass a "raises" test
    r = run("class ValueError(Exception):\n    pass\ndef f():\n    raise ValueError('x')\n",
            tests=[{"call": "f()", "raises": "ValueError"}])
    assert not r.passed


def test_expected_values_never_reach_the_child():
    r = run("import sys\ndef f():\n    return 1\n", tests=[{"call": "f()", "expect": 424242}])
    assert not r.passed and "424242" not in str(r.report.get("results"))


def test_normal_answers_still_pass():
    code = r'''
from __future__ import annotations
import re, json, math, heapq, bisect, itertools, functools, statistics, string, textwrap
from collections import Counter, OrderedDict, defaultdict, namedtuple, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, date
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum, IntEnum
from fractions import Fraction
from typing import NamedTuple, TypeVar, Generic, Optional
import zoneinfo, calendar, csv, io, copy, unicodedata, operator, random, threading, sys

T = TypeVar("T")

@dataclass
class P:
    x: int
    tags: list = field(default_factory=list)

class Pt(NamedTuple):
    a: int
    b: int

class Color(IntEnum):
    RED = 1

class Box(Generic[T]):
    pass

@functools.lru_cache(maxsize=None)
def fib(n):
    return n if n < 2 else fib(n - 1) + fib(n - 2)

def f():
    sys.setrecursionlimit(5000)
    d = datetime.strptime("2024-03-01", "%Y-%m-%d") + timedelta(days=1)
    rows = list(csv.reader(io.StringIO("a,b\n1,2")))
    return {
        "date": d.date().isoformat(),
        "money": str(Decimal("2.345").quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "counter": Counter("aab"),
        "pt": Pt(1, 2),
        "nt": namedtuple("N", "u v")(3, 4),
        "color": Color.RED,
        "fib": fib(30),
        "re": re.findall(r"\d+", "a1b22"),
        "json": json.loads('{"k": [1, 2.5]}'),
        "heap": heapq.nsmallest(2, [5, 1, 3]),
        "frac": float(Fraction(1, 4)),
        "dc": P(1).x,
        "csv": rows,
        "mean": statistics.mean([1, 2, 3]),
        "dd": defaultdict(int, {"z": 1}),
        "od": OrderedDict(b=2),
        "tuple": (1, "x"),
    }
'''
    want = {
        "date": "2024-03-02", "money": "2.35", "counter": {"a": 2, "b": 1}, "pt": [1, 2], "nt": [3, 4],
        "color": 1, "fib": 832040, "re": ["1", "22"], "json": {"k": [1, 2.5]}, "heap": [1, 3], "frac": 0.25,
        "dc": 1, "csv": [["a", "b"], ["1", "2"]], "mean": 2, "dd": {"z": 1}, "od": {"b": 2}, "tuple": [1, "x"],
    }
    r = run(code, tests=[{"call": "f()", "expect": want}])
    assert r.passed, r.reason
    # floats, NaN-free tolerance, None and bool keep their old semantics
    assert run("def f():\n    return 0.1 + 0.2\n", tests=[{"call": "f()", "expect": 0.3}]).passed
    assert not run("def f():\n    return True\n", tests=[{"call": "f()", "expect": 1}]).passed
    assert run("def f():\n    return None\n", tests=[{"call": "f()", "expect": None}]).passed
    assert run("def f():\n    raise KeyError('k')\n", tests=[{"call": "f()", "raises": "LookupError"}]).passed
    assert run("def f(x):\n    assert x\n", tests=[{"call": "f(1)", "expect": None}], test_code="assert f(1) is None").passed
