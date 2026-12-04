"""Run untrusted model-written Python in a locked-down child process.

The harness never imports or execs model code. For each grading:

- a fresh temp dir is the child's cwd, HOME and TEMP, and is deleted afterwards;
- the child gets a scrubbed environment (no inherited variables, so no API keys);
- the child is the base interpreter in isolated mode (`-I`: no user site, no PYTHON* vars);
- a wall-clock timeout kills it;
- memory is capped: on Windows by a Job Object (which also forbids child processes and kills
  everything when the job closes), on POSIX by rlimits (address space, CPU, file size, processes);
- inside the child, before the model code runs, an audit hook (PEP 578, cannot be removed
  from Python) blocks sockets, subprocesses, ctypes, and file access outside the temp dir
  (read-only access to the Python installation is allowed so imports work);
- stdout/stderr are capped; a child that floods them is killed.

The audit hook goes on before any answer code runs and has no off switch: solution.py is read
and compiled, and the allowed standard-library modules are imported, first. Imports are then
limited to an allowlist of pure standard-library modules, and frame/object introspection
(sys._getframe, tracebacks' tb_frame, gc, settrace) is refused. The child never sees the
expected values: it sends each call's result back as exact-type JSON and the harness compares,
so an object whose __eq__ always returns True cannot pass a test.

Limits: the audit hook is not a kernel boundary (native code could bypass it, which is why
ctypes, low-level OS modules and process creation are blocked too). FloBench grades model
answers, not adversaries; for untrusted production use, run the grader in a container.
"""
from __future__ import annotations

import builtins
import json
import math
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

BUILTIN_EXCEPTIONS = frozenset(
    n for n, c in vars(builtins).items() if isinstance(c, type) and issubclass(c, BaseException)
)
OUTPUT_CAP_BYTES = 1_000_000  # per stream, harness side; the child is killed beyond this

# --------------------------------------------------------------------- child runner
# Written into the temp dir and run as the child's main script. Reads its job from stdin.
CHILD_RUNNER = r'''
import sys, json, os

# Standard-library modules an answer may import. They (and what they import) are loaded
# before the audit hook goes on; after that, importing anything not in this set is refused.
ALLOWED_MODULES = (
    "__future__", "abc", "array", "base64", "binascii", "bisect", "calendar", "cmath",
    "collections", "collections.abc", "contextlib", "copy", "csv", "dataclasses", "datetime",
    "decimal", "difflib", "enum", "fractions", "functools", "graphlib", "hashlib", "heapq",
    "hmac", "io", "itertools", "json", "keyword", "locale", "math", "numbers", "operator",
    "pprint", "queue", "random", "re", "secrets", "statistics", "string", "struct",
    "textwrap", "threading", "time", "types", "typing", "unicodedata", "warnings",
    "weakref", "zlib", "zoneinfo", "_strptime",
)
# Never available to an answer, even if something loaded them already: raw file/pipe/socket
# handles, native code, other processes, other interpreters, object/frame introspection.
DENIED_MODULES = (
    "_overlapped", "_winapi", "_socket", "socket", "_ssl", "ssl", "select", "selectors",
    "_multiprocessing", "multiprocessing", "msvcrt", "_ctypes", "ctypes", "mmap", "_testcapi",
    "_testinternalcapi", "subprocess", "_posixsubprocess", "gc", "_xxsubinterpreters",
    "_xxinterpchannels", "_interpreters", "_lsprof", "_tracemalloc", "faulthandler", "pty",
    "fcntl", "termios", "resource", "_signal", "signal", "inspect", "importlib", "_imp", "marshal",
)


def _make_hook(work_root, read_roots, allowed, denied, getfull, getcwd, nt):
    # Everything the hook uses is bound here, before the answer runs: closure cells hold only
    # immutable values (str, tuple, frozenset) and builtins captured now, so the answer can
    # neither switch the hook off nor patch what it calls (os.path, builtins, str subclasses).
    T, S, B, I, Tup = type, str, bytes, int, tuple
    PE = PermissionError
    startswith, lower, replace, split, join = S.startswith, S.lower, S.replace, S.split, S.join
    decode = B.decode
    O_WRITE = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
    sep = "\\" if nt else "/"
    BLOCK_PREFIX = ("socket.", "subprocess.", "os.exec", "os.spawn", "os.posix_spawn", "os.fork",
                    "os.forkpty", "os.system", "os.startfile", "os.kill", "os.killpg", "ctypes.",
                    "winreg.", "_winapi.", "webbrowser.", "urllib.", "http.", "ftplib.", "smtplib.",
                    "poplib.", "imaplib.", "nntplib.", "telnetlib.", "msvcrt.", "os.putenv",
                    "os.unsetenv", "sys.addaudithook", "cpython.", "os.add_dll_directory",
                    "_posixsubprocess.", "pty.", "resource.", "mmap.", "sqlite3.", "shutil.chown",
                    "os.chown", "os.setxattr", "os.link", "os.symlink",
                    "sys._current_frames", "sys._current_exceptions", "sys.settrace",
                    "sys.setprofile", "sys.monitoring", "gc.", "code.__new__", "function.__new__",
                    "_xxsubinterpreters.", "_interpreters.", "marshal.")
    FRAME_ATTRS = frozenset(("tb_frame", "gi_frame", "cr_frame", "ag_frame", "f_back"))
    WRITE_EVENTS = frozenset(("os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod",
                              "os.truncate", "os.utime", "shutil.rmtree", "shutil.move",
                              "shutil.copyfile", "shutil.copytree", "shutil.make_archive",
                              "shutil.unpack_archive", "os.chdir", "os.chflags"))
    LIST_EVENTS = frozenset(("os.listdir", "os.scandir", "glob.glob", "glob.glob/2", "os.walk"))

    def norm(path):
        # path: an exact str. Absolute, normalised, case-folded on Windows. None = refuse.
        if nt:
            try:
                path = getfull(path)
            except Exception:
                return None
            if T(path) is not S:
                return None
            return lower(replace(path, "/", "\\"))
        if not startswith(path, "/"):
            path = getcwd() + "/" + path
        out = []
        for part in split(path, "/"):
            if part == "" or part == ".":
                continue
            if part == "..":
                if out:
                    out.pop()
                continue
            out.append(part)
        return "/" + join("/", out)

    def resolve(path):
        # Only exact str/bytes/int (fd) paths; anything else could run answer code here.
        t = T(path)
        if t is I:
            return "fd"
        if t is B:
            try:
                path = decode(path, "utf-8")
            except Exception:
                return None
        elif t is not S:
            return None
        return norm(path)

    def under(path, root):
        return path == root or startswith(path, root + sep)

    def hook(event, args):
        if event == "import":
            name = args[0] if args else None
            if T(name) is not S:
                raise PE("sandbox: import is blocked")
            if name in allowed:
                return
            if startswith(name, "encodings.") and "." not in name[10:]:
                fn = args[1] if len(args) > 1 else None
                if fn is None or (T(fn) is S and lower(fn)[-3:] == ".py"):
                    return
            raise PE("sandbox: import of " + name + " is blocked")
        if event == "object.__getattr__":
            if len(args) > 1 and T(args[1]) is S and args[1] in FRAME_ATTRS:
                raise PE("sandbox: frame introspection is blocked")
            return
        if event == "sys._getframe" or startswith(event, BLOCK_PREFIX):
            raise PE("sandbox: " + event + " is blocked")
        if event == "open":
            path = args[0] if args else None
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else None
            rp = resolve(path)
            if rp == "fd":
                return
            if rp is None:
                raise PE("sandbox: open of a non-str path is blocked")
            writing = True
            if mode is None or T(mode) is S:
                writing = False
                if T(mode) is S:
                    for c in "wax+":
                        if c in mode:
                            writing = True
                if flags is not None:
                    if T(flags) is not I or flags & O_WRITE:
                        writing = True
            if under(rp, work_root):
                return
            if not writing:
                for r in read_roots:
                    if under(rp, r):
                        return
            raise PE("sandbox: access to " + rp + " is blocked")
        if event in WRITE_EVENTS or event in LIST_EVENTS:
            for a in args:
                if a is None:
                    continue
                rp = resolve(a)
                if rp == "fd":
                    continue
                if rp is None:
                    raise PE("sandbox: " + event + " with a non-str path is blocked")
                if under(rp, work_root):
                    continue
                if event in LIST_EVENTS:
                    ok = False
                    for r in read_roots:
                        if under(rp, r):
                            ok = True
                    if ok:
                        continue
                raise PE("sandbox: " + event + " outside the work dir is blocked")

    return hook


def _make_serialiser(enc_str, int_repr, float_repr, dict_items):
    # JSON writer that reads values through the built-in types' own C methods: none of the
    # answer's __eq__/__repr__/__iter__/__str__ ever runs. A subclass of a built-in (Counter,
    # namedtuple, IntEnum) is written as its built-in value; any other type is not data.
    T, S, Tup, L, D, In, F = type, str, tuple, list, dict, int, float
    join, sub, str_copy = S.join, issubclass, S.__str__
    tup_iter, list_iter = Tup.__iter__, L.__iter__
    type_name = T.__dict__["__name__"].__get__
    SPECIAL = {"nan": "NaN", "inf": "Infinity", "-inf": "-Infinity"}

    class NotData(Exception):
        pass

    def ser(v, depth=0):
        if depth > 60:
            raise NotData("value nested too deeply")
        if v is None:
            return "null"
        if v is True:
            return "true"
        if v is False:
            return "false"
        t = T(v)
        if sub(t, S):
            return enc_str(str_copy(v))
        if sub(t, In):
            return int_repr(v)
        if sub(t, F):
            r = float_repr(v)
            return SPECIAL.get(r, r)
        if sub(t, Tup):
            return "[" + join(",", [ser(x, depth + 1) for x in Tup(tup_iter(v))]) + "]"
        if sub(t, L):
            return "[" + join(",", [ser(x, depth + 1) for x in Tup(list_iter(v))]) + "]"
        if sub(t, D):
            parts = []
            for k, x in Tup(dict_items(v)):
                tk = T(k)
                if sub(tk, S):
                    ks = enc_str(str_copy(k))
                elif sub(tk, In) and k is not True and k is not False:
                    ks = enc_str(int_repr(k))
                else:
                    raise NotData("dict key of type " + type_name(tk) + " is not JSON data")
                parts.append(ks + ":" + ser(x, depth + 1))
            return "{" + join(",", parts) + "}"
        raise NotData("result of type " + type_name(t) + " is not JSON data (int, float, str, bool, None, list, dict)")

    return ser, NotData


def _main():
    job = json.loads(sys.stdin.read())
    try:
        sys.stdin.close()
    except Exception:
        pass
    nonce = job["nonce"]
    real_write = sys.__stdout__.write
    real_flush = sys.__stdout__.flush
    exit_now = os._exit
    nt = os.name == "nt"
    with open("solution.py", encoding="utf-8") as fh:
        src = fh.read()

    # ---- everything below up to sys.addaudithook runs before any answer code
    for name in ALLOWED_MODULES:
        try:
            __import__(name)
        except Exception:
            pass
    from json.encoder import encode_basestring_ascii as enc_str
    getfull = getattr(sys.modules.get("nt"), "_getfullpathname", None) if nt else None
    getcwd = os.getcwd

    def plain_norm(p, real=True):
        p = os.path.realpath(p) if real else os.path.abspath(p)
        if nt:
            p = getfull(p)
            return p.replace("/", "\\").lower()
        return p

    work_root = plain_norm(os.getcwd())
    roots = []
    for p in [sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix] + list(sys.path):
        for real in (True, False):
            try:
                rp = plain_norm(p, real) if p else None
            except Exception:
                continue
            if rp and rp not in roots and rp != work_root:
                roots.append(rp)
    denied = frozenset(DENIED_MODULES)
    allowed = frozenset(n for n in set(ALLOWED_MODULES) | set(sys.modules) if n.split(".")[0] not in denied)
    for n in list(sys.modules):
        if n.split(".")[0] in denied:
            del sys.modules[n]
    imp = sys.modules.get("_imp")
    if imp is not None and hasattr(imp, "create_builtin"):
        del imp.create_builtin  # loads built-in modules without an import audit event
    import builtins as _builtins
    builtin_exc = tuple((n, c) for n, c in vars(_builtins).items() if isinstance(c, type) and issubclass(c, BaseException))
    ser, NotData = _make_serialiser(enc_str, int.__repr__, float.__repr__, dict.items)
    T, S, issub, type_name, str_str = type, str, issubclass, type.__dict__["__name__"].__get__, str.__str__
    get_mro = type.__dict__["__mro__"].__get__
    is_callable = callable

    def brief(exc):
        try:
            msg = str_str(S(exc))
        except BaseException:
            msg = "?"
        try:
            name = type_name(T(exc))
        except BaseException:
            name = "Exception"
        return (name + ": " + msg)[:300]

    calls = []
    for t in job.get("tests") or []:
        try:
            calls.append((t["call"][:200], compile(t["call"], "<test>", "eval"), None))
        except BaseException as exc:
            calls.append((t["call"][:200], None, "call does not compile: " + brief(exc)))
    test_code = None
    if job.get("test_code"):
        test_code = compile(job["test_code"], "test_code", "exec")
    entry = job.get("entry")
    report_stage = ["compile"]
    try:
        code = compile(src, "solution.py", "exec")
        compile_error = None
    except BaseException as exc:
        code, compile_error = None, "does not compile: " + brief(exc)
    # a real module, so dataclasses/typing/pickle can find the answer's globals by __module__
    solution_mod = type(sys)("solution")
    sys.modules["solution"] = solution_mod
    ns = solution_mod.__dict__
    ns["__builtins__"] = __builtins__
    ns["__file__"] = "solution.py"

    import io as _io

    class Cap(_io.TextIOBase):
        def __init__(self, limit):
            self.limit, self.buf, self.size = limit, [], 0
        def writable(self):
            return True
        def write(self, s):
            s = str(s)
            room = self.limit - self.size
            if room > 0:
                self.buf.append(s[:room])
                self.size += min(len(s), room)
            return len(s)

    out_cap, err_cap = Cap(4000), Cap(4000)
    out_buf, err_buf = out_cap.buf, err_cap.buf
    join = S.join
    results = []

    def text_of(buf):
        try:
            return join("", [x for x in tuple(buf) if T(x) is S])[-1500:]
        except BaseException:
            return ""

    def emit(error):
        parts = ['{"stage":', ser(report_stage[0]), ',"error":', ser(error), ',"results":[',
                 join(",", results), '],"stdout":', ser(text_of(out_buf)), ',"stderr":',
                 ser(text_of(err_buf)), "}"]
        real_write(nonce + join("", parts) + "\n")
        real_flush()
        exit_now(0)

    sys.addaudithook(_make_hook(work_root, tuple(roots), allowed, denied, getfull, getcwd, nt))
    # ---- the hook is on for good; from here the answer's code runs
    sys.stdout, sys.stderr = out_cap, err_cap
    if compile_error is not None:
        emit(compile_error)
    report_stage[0] = "load"
    try:
        exec(code, ns)
    except BaseException as exc:
        emit("error while loading the code: " + brief(exc))
    if entry and not is_callable(ns.get(entry)):
        emit("function " + repr(entry) + " is not defined")

    report_stage[0] = "tests"
    for call, cc, err in calls:
        if cc is None:
            results.append('{"call":' + ser(call) + ',"why":' + ser(err) + "}")
            continue
        try:
            got = eval(cc, ns)
        except BaseException as exc:
            tp = T(exc)
            try:
                names = [type_name(c) for c in get_mro(tp)]
            except BaseException:
                names = []
            builtin = [n for n, c in builtin_exc if issub(tp, c)]
            results.append('{"call":' + ser(call) + ',"raised":' + ser(builtin) + ',"raised_names":'
                           + ser(names) + ',"why":' + ser(brief(exc)) + "}")
            continue
        try:
            value = ser(got)
        except NotData as exc:
            results.append('{"call":' + ser(call) + ',"why":' + ser(str_str(exc.args[0])) + "}")
            continue
        except BaseException as exc:
            results.append('{"call":' + ser(call) + ',"why":' + ser("result not serialisable: " + brief(exc)) + "}")
            continue
        results.append('{"call":' + ser(call) + ',"value":' + ser(value) + "}")
    if test_code is not None:
        try:
            exec(test_code, ns)
            results.append('{"call":"test_code","ok":true}')
        except BaseException as exc:
            why = brief(exc) if not issub(T(exc), AssertionError) or str_str(S(exc)) else "assertion failed"
            results.append('{"call":"test_code","ok":false,"why":' + ser(why) + "}")
    report_stage[0] = "done"
    emit(None)

_main()
'''


@dataclass
class SandboxResult:
    passed: bool
    reason: str
    sandbox_error: Optional[str] = None
    timed_out: bool = False
    report: Optional[dict] = None
    duration_s: float = 0.0


def same(got: Any, want: Any, tol: float = 1e-9) -> bool:
    """`got` is plain JSON data from the child; compare it with the item's expected value."""
    if isinstance(want, bool) or want is None:
        return got is want
    if isinstance(want, (int, float)):
        if isinstance(got, bool) or not isinstance(got, (int, float)):
            return False
        if isinstance(want, int) and isinstance(got, int):
            return got == want
        return math.isclose(got, want, rel_tol=tol, abs_tol=tol)
    if isinstance(want, str):
        return isinstance(got, str) and got == want
    if isinstance(want, list):
        return isinstance(got, list) and len(got) == len(want) and all(same(a, b, tol) for a, b in zip(got, want))
    if isinstance(want, dict):
        return isinstance(got, dict) and set(got) == set(want) and all(same(got[k], want[k], tol) for k in want)
    return False


def judge_results(raw: list, tests: list[dict[str, Any]], has_test_code: bool, tol: float) -> list[dict[str, Any]]:
    """Turn the child's raw per-call results into verdicts. The comparing happens here."""
    out: list[dict[str, Any]] = []
    raw = [r for r in raw if isinstance(r, dict)]
    calls = raw[: len(tests)]  # the child reports the calls in order, then test_code
    for i, t in enumerate(tests):
        r = calls[i] if i < len(calls) else {"why": "no result"}
        rec: dict[str, Any] = {"call": str(t["call"])[:200], "ok": False}
        if "raises" in t:
            want = t["raises"]
            if "raised" in r:
                builtin = r.get("raised") or []
                names = r.get("raised_names") or []
                rec["ok"] = (want in builtin) if want in BUILTIN_EXCEPTIONS else (want in names)
                if not rec["ok"]:
                    rec["why"] = f"raised {r.get('why', '')}, expected {want}"[:300]
            elif "value" in r:
                rec["why"] = f"returned {str(r['value'])[:150]}, expected {want}"
            else:
                rec["why"] = str(r.get("why", "no result"))[:300]
        else:
            if "value" in r and isinstance(r["value"], str):
                try:
                    got = json.loads(r["value"])
                except ValueError:
                    rec["why"] = "result was not valid JSON"
                else:
                    rec["ok"] = same(got, t.get("expect"), tol)
                    if not rec["ok"]:
                        rec["why"] = f"got {r['value'][:150]}, expected {json.dumps(t.get('expect'))[:150]}"
            else:
                rec["why"] = str(r.get("why", "no result"))[:300]
        out.append(rec)
    if has_test_code:
        tc = raw[len(tests)] if len(raw) > len(tests) else None
        rec = {"call": "test_code", "ok": bool(tc and tc.get("ok") is True)}
        if not rec["ok"]:
            rec["why"] = str((tc or {}).get("why", "no result"))[:300]
        out.append(rec)
    return out


def sandbox_python() -> str:
    """The real interpreter (a Windows venv python.exe is a launcher that spawns a child)."""
    base = getattr(sys, "_base_executable", None)
    if base and Path(base).exists():
        return base
    return sys.executable


def scrubbed_env(workdir: str) -> dict[str, str]:
    env = {
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "HOME": workdir,
        "USERPROFILE": workdir,
        "TMP": workdir,
        "TEMP": workdir,
        "TMPDIR": workdir,
        "PATH": "",
        "LANG": "C.UTF-8",
    }
    if os.name == "nt":
        # Windows needs SYSTEMROOT for the C runtime and random seeding; it is not a secret.
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")
    return env


# --------------------------------------------------------------------- Windows job object

class _WinJob:
    """A Job Object: memory cap, one process only, everything killed when closed."""

    def __init__(self, memory_bytes: int) -> None:
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32 = k32
        self.ntdll = ctypes.WinDLL("ntdll")

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class EXTENDED(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        self.ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        self.ntdll.NtResumeProcess.restype = ctypes.c_long

        self.handle = k32.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x2000 | 0x100 | 0x200 | 0x8 | 0x400
        # KILL_ON_JOB_CLOSE | PROCESS_MEMORY | JOB_MEMORY | ACTIVE_PROCESS | DIE_ON_UNHANDLED_EXCEPTION
        info.BasicLimitInformation.ActiveProcessLimit = 1
        info.ProcessMemoryLimit = memory_bytes
        info.JobMemoryLimit = memory_bytes
        if not k32.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            err = ctypes.get_last_error()
            self.close()
            raise OSError(err, "SetInformationJobObject failed")

    def adopt(self, proc: subprocess.Popen) -> None:
        handle = int(proc._handle)  # type: ignore[attr-defined]
        if not self.k32.AssignProcessToJobObject(self.handle, handle):
            raise OSError(self.ctypes.get_last_error(), "AssignProcessToJobObject failed")
        status = self.ntdll.NtResumeProcess(handle)
        if status != 0:
            raise OSError(status, "NtResumeProcess failed")

    def kill(self) -> None:
        if self.handle:
            self.k32.TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        if self.handle:
            self.k32.CloseHandle(self.handle)
            self.handle = None


def _posix_limits(memory_bytes: int, cpu_s: int):  # pragma: no cover - not exercised on Windows
    def apply() -> None:
        import resource

        for res, val in (
            (resource.RLIMIT_AS, memory_bytes),
            (resource.RLIMIT_CPU, cpu_s),
            (resource.RLIMIT_FSIZE, 16 * 1024 * 1024),
            (resource.RLIMIT_CORE, 0),
        ):
            try:
                resource.setrlimit(res, (val, val))
            except (ValueError, OSError):
                pass
        try:
            resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
        except (ValueError, OSError, AttributeError):
            pass

    return apply


# --------------------------------------------------------------------- runner

class _Reader(threading.Thread):
    def __init__(self, stream, cap: int, on_overflow) -> None:
        super().__init__(daemon=True)
        self.stream, self.cap, self.on_overflow = stream, cap, on_overflow
        self.chunks: list[bytes] = []
        self.size = 0
        self.overflow = False

    def run(self) -> None:
        try:
            while True:
                chunk = self.stream.read(65536)
                if not chunk:
                    break
                if self.size < self.cap:
                    self.chunks.append(chunk[: self.cap - self.size])
                self.size += len(chunk)
                if self.size > self.cap and not self.overflow:
                    self.overflow = True
                    self.on_overflow()
        except (OSError, ValueError):
            pass

    def text(self) -> str:
        return b"".join(self.chunks).decode("utf-8", "replace")


def run_python_tests(
    code: str,
    *,
    entry: Optional[str],
    tests: Optional[list[dict[str, Any]]] = None,
    test_code: Optional[str] = None,
    timeout_s: float = 10.0,
    memory_mb: int = 512,
    float_tolerance: float = 1e-9,
) -> SandboxResult:
    """Run `code` plus the tests in a sandboxed child. Pass only if every test passes."""
    started = time.monotonic()
    workdir = tempfile.mkdtemp(prefix="flobench_sbx_")
    nonce = "@@FLOBENCH-" + secrets.token_hex(16) + "@@"
    job_spec = {
        "nonce": nonce,
        "entry": entry,
        # only the calls: expected values stay in the harness, which does the comparing
        "tests": [{"call": t["call"]} for t in (tests or [])],
        "test_code": test_code,
        "float_tolerance": float_tolerance,
    }
    memory_bytes = int(memory_mb) * 1024 * 1024
    win_job: Optional[_WinJob] = None
    proc: Optional[subprocess.Popen] = None
    try:
        Path(workdir, "_runner.py").write_text(CHILD_RUNNER, encoding="utf-8")
        Path(workdir, "solution.py").write_text(code, encoding="utf-8")
        cmd = [sandbox_python(), "-I", "-B", "-X", "utf8", "-X", "faulthandler", "_runner.py"]
        kwargs: dict[str, Any] = dict(
            cwd=workdir,
            env=scrubbed_env(workdir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if os.name == "nt":
            try:
                win_job = _WinJob(memory_bytes)
            except OSError as exc:
                return SandboxResult(False, "", sandbox_error=f"cannot create job object: {exc}")
            CREATE_SUSPENDED, CREATE_NO_WINDOW = 0x00000004, 0x08000000
            kwargs["creationflags"] = CREATE_SUSPENDED | CREATE_NO_WINDOW
            proc = subprocess.Popen(cmd, **kwargs)
            try:
                win_job.adopt(proc)
            except OSError as exc:
                proc.kill()
                proc.wait()
                return SandboxResult(False, "", sandbox_error=f"cannot confine the child: {exc}")
        else:  # pragma: no cover
            kwargs["preexec_fn"] = _posix_limits(memory_bytes, int(timeout_s) + 2)
            kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **kwargs)

        def kill() -> None:
            try:
                if win_job is not None:
                    win_job.kill()
                elif proc is not None and os.name != "nt":  # pragma: no cover
                    import signal

                    os.killpg(proc.pid, signal.SIGKILL)
                if proc is not None:
                    proc.kill()
            except OSError:
                pass

        out_r = _Reader(proc.stdout, OUTPUT_CAP_BYTES, kill)
        err_r = _Reader(proc.stderr, OUTPUT_CAP_BYTES, kill)
        out_r.start()
        err_r.start()
        try:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(job_spec).encode("utf-8"))
            proc.stdin.close()
        except OSError:
            pass
        timed_out = False
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill()
            proc.wait(timeout=10)
        out_r.join(5)
        err_r.join(5)
        duration = time.monotonic() - started
        if out_r.overflow or err_r.overflow:
            return SandboxResult(False, "output limit exceeded", duration_s=duration)
        if timed_out:
            return SandboxResult(False, f"timed out after {timeout_s:g}s", timed_out=True, duration_s=duration)
        report = None
        for line in out_r.text().splitlines():
            if line.startswith(nonce):
                try:
                    report = json.loads(line[len(nonce):])
                except json.JSONDecodeError:
                    report = None
                break
        if report is None:
            tail = " ".join(err_r.text().split())[-200:]
            code_ = proc.returncode
            hint = "memory limit or crash" if code_ not in (0, None) else "no report"
            return SandboxResult(False, f"child exited with code {code_} ({hint}) {tail}".strip(), duration_s=duration)
        if report.get("error"):
            return SandboxResult(False, report["error"], report=report, duration_s=duration)
        results = judge_results(report.get("results") or [], tests or [], bool(test_code), float_tolerance)
        if not results:
            return SandboxResult(False, "no tests ran", report=report, duration_s=duration)
        report["tests"] = results
        failed = [r for r in results if not r.get("ok")]
        if failed:
            first = failed[0]
            return SandboxResult(
                False,
                f"{len(failed)}/{len(results)} test(s) failed; {first.get('call')}: {first.get('why', '')}"[:400],
                report=report,
                duration_s=duration,
            )
        return SandboxResult(True, f"{len(results)}/{len(results)} test(s) passed", report=report, duration_s=duration)
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if win_job is not None:
            win_job.close()
        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        shutil.rmtree(workdir, ignore_errors=True)
