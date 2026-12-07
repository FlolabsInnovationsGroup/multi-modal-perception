"""code_generation.machines: large, exactly specified state machines (tiers 4-5).

Three domains, each a core plus optional rule groups; the level knob sets how many groups are on
(about 8-10 interacting rules at tier 4, 12-15 at tier 5):
  - vm     `run_vm(program, inputs)`: a stack bytecode interpreter: W-bit wrapping, C-style division,
           logical/arithmetic shifts, stack and call-depth limits, relative jumps, memory, input, step
           limit, atomic errors with a stated check order
  - tcp    `tcp_receive(isn, events)`: TCP-style reassembly: sequence wraparound, receive window,
           duplicates, out-of-order buffering with an overlap policy and a buffer cap, FIN, RST,
           PAWS timestamps, duplicate ACKs and fast-retransmit signals
  - mvcc   `mvcc(ops)`: snapshot-isolation transactions: first-committer-wins, read-your-writes,
           tombstones, first-updater blocking, serializable read validation, scans, garbage collection

Every domain has a reference model and a separately written reference solution that must agree on all
hidden tests; the hidden tests also catch every plausible single mistake (see g_codegen_util.assemble).
"""
from __future__ import annotations

import random
from typing import Any, Optional

from flobench.gen import Draft, register
from flobench.gen.g_codegen_util import Domain, Mutant, assemble, compile_entry, py_block, show_value

# Every difficulty knob, keyed by level (tier 4 engineer, tier 5 systems).
#   vm_opt / tcp_opt / mvcc_opt   how many optional rule groups are switched on (on top of the core)
#   vm_len         program length range; vm_steps: step limit range
#   tcp_events     events per hidden sequence; mvcc_ops: operations per hidden sequence
#   n_random, boundary_per_rule, kill_tries, edge_p: as in the other code generators
LEVELS: dict[int, dict[str, Any]] = {
    4: dict(vm_opt=3, vm_len=(6, 14), vm_steps=(20, 40), tcp_opt=2, tcp_events=(5, 9), mvcc_opt=3, mvcc_ops=(8, 14),
            n_random=10, boundary_per_rule=1, kill_tries=400, edge_p=0.35, max_tokens=12000),
    5: dict(vm_opt=8, vm_len=(10, 22), vm_steps=(30, 80), tcp_opt=5, tcp_events=(7, 14), mvcc_opt=6, mvcc_ops=(12, 22),
            n_random=12, boundary_per_rule=2, kill_tries=500, edge_p=0.35, max_tokens=16000),
}

ASK = ("Reply with the complete function in one python code block (helpers in the same block are fine). Use only "
       "the Python standard library; no printing, no file or network access. It is called directly with arguments "
       "like the examples and its return value is compared exactly with the expected value.")


class MDomain(Domain):
    rules: list = []
    supports = ("boundary",)

    def mut_list(self) -> list[tuple[str, str, str]]:
        raise NotImplementedError

    def mutants(self):
        out = []
        for kind, key, label in self.mut_list():
            src = self.source(gmut=key)
            out.append(Mutant(kind, label, src, fn=compile_entry(src, self.entry)))
        return out

    def n_rules(self) -> int:
        raise NotImplementedError


# =================================================================== stack VM

VM_OPT = ("swap_over", "mul", "divmod", "stack_limit", "relative", "call", "bits", "shifts", "mem", "input", "cmp", "jn")


class VMError(Exception):
    pass


class VM(MDomain):
    entry = "run_vm"

    def __init__(self, rng: random.Random, level: int, kn: dict, edge_kind: Optional[str]):
        self.w = rng.choice((8, 16)) if level == 4 else rng.choice((8, 16, 32))
        self.opt = set(rng.sample(VM_OPT, kn["vm_opt"]))
        self.limit = rng.randint(*kn["vm_steps"])
        self.s = rng.randint(4, 7)
        self.r = rng.randint(2, 4)
        self.m = rng.randint(2, 5)
        self.len_range = kn["vm_len"]

    def n_rules(self):
        return 6 + len(self.opt)

    @property
    def lo(self):
        return -(1 << (self.w - 1))

    @property
    def hi(self):
        return (1 << (self.w - 1)) - 1

    def wrap(self, x):
        m = 1 << self.w
        return (x + (m >> 1)) % m - (m >> 1)

    # --- which ops exist
    def ops(self):
        ops = ["PUSH", "POP", "DUP", "ADD", "SUB", "JMP", "JZ", "PRINT", "HALT"]
        extra = {"swap_over": ["SWAP", "OVER"], "mul": ["MUL"], "divmod": ["DIV", "MOD"], "call": ["CALL", "RET"],
                 "bits": ["AND", "OR", "XOR"], "shifts": ["SHL", "SHR", "SAR"], "mem": ["LOAD", "STORE"],
                 "input": ["IN"], "cmp": ["LT", "EQ"], "jn": ["JN"]}
        for k in VM_OPT:
            if k in self.opt:
                ops += extra.get(k, [])
        return ops

    # --- reference model
    def run(self, args):
        prog, inputs = args
        n = len(prog)
        st = {"pc": 0, "stack": [], "out": [], "rs": [], "mem": [0] * self.m, "inp": 0}
        steps = 0
        status = None
        while True:
            if st["pc"] == n:
                status = "end"
                break
            if steps == self.limit:
                status = "timeout"
                break
            new = {"pc": st["pc"], "stack": list(st["stack"]), "out": list(st["out"]), "rs": list(st["rs"]),
                   "mem": list(st["mem"]), "inp": st["inp"]}
            ins = prog[st["pc"]]
            try:
                halted = self._exec(ins, new, inputs, n)
            except VMError as e:
                status = str(e)
                break
            st = new
            steps += 1
            if halted:
                status = "halt"
                break
        return {"status": status, "pc": st["pc"], "steps": steps, "stack": st["stack"], "out": st["out"]}

    def _target(self, pc, t, n):
        tgt = pc + 1 + t if "relative" in self.opt else t
        if not 0 <= tgt <= n:
            raise VMError("bad_jump")
        return tgt

    def _exec(self, ins, s, inputs, n):
        op = ins[0]
        arg = ins[1] if len(ins) > 1 else None
        stk = s["stack"]
        need = {"POP": 1, "DUP": 1, "PRINT": 1, "JZ": 1, "JN": 1, "STORE": 1, "SWAP": 2, "OVER": 2, "ADD": 2,
                "SUB": 2, "MUL": 2, "DIV": 2, "MOD": 2, "AND": 2, "OR": 2, "XOR": 2, "SHL": 2, "SHR": 2, "SAR": 2,
                "LT": 2, "EQ": 2}.get(op, 0)
        if len(stk) < need:
            raise VMError("underflow")
        nxt = s["pc"] + 1
        if op == "PUSH":
            stk.append(self.wrap(arg))
        elif op == "POP":
            stk.pop()
        elif op == "DUP":
            stk.append(stk[-1])
        elif op == "SWAP":
            stk[-1], stk[-2] = stk[-2], stk[-1]
        elif op == "OVER":
            stk.append(stk[-2])
        elif op in ("ADD", "SUB", "MUL", "DIV", "MOD", "AND", "OR", "XOR", "SHL", "SHR", "SAR", "LT", "EQ"):
            b = stk.pop()
            a = stk.pop()
            if op in ("DIV", "MOD") and b == 0:
                raise VMError("div_zero")
            if op == "ADD":
                r = a + b
            elif op == "SUB":
                r = a - b
            elif op == "MUL":
                r = a * b
            elif op == "DIV":
                q = abs(a) // abs(b)
                r = q if (a >= 0) == (b > 0) else -q
            elif op == "MOD":
                q = abs(a) // abs(b)
                q = q if (a >= 0) == (b > 0) else -q
                r = a - b * q
            elif op == "AND":
                r = a & b
            elif op == "OR":
                r = a | b
            elif op == "XOR":
                r = a ^ b
            elif op == "SHL":
                r = a << (b % self.w)
            elif op == "SHR":
                r = (a % (1 << self.w)) >> (b % self.w)
            elif op == "SAR":
                r = a >> (b % self.w)
            elif op == "LT":
                r = 1 if a < b else 0
            else:
                r = 1 if a == b else 0
            stk.append(self.wrap(r))
        elif op == "JMP":
            nxt = self._target(s["pc"], arg, n)
        elif op in ("JZ", "JN"):
            a = stk[-1]
            take = a == 0 if op == "JZ" else a < 0
            if take:
                nxt = self._target(s["pc"], arg, n)
            stk.pop()
        elif op == "PRINT":
            s["out"].append(stk.pop())
        elif op == "CALL":
            tgt = self._target(s["pc"], arg, n)
            if len(s["rs"]) >= self.r:
                raise VMError("call_overflow")
            s["rs"].append(s["pc"] + 1)
            nxt = tgt
        elif op == "RET":
            if not s["rs"]:
                raise VMError("ret_empty")
            nxt = s["rs"].pop()
        elif op == "LOAD":
            if not 0 <= arg < self.m:
                raise VMError("bad_addr")
            stk.append(s["mem"][arg])
        elif op == "STORE":
            if not 0 <= arg < self.m:
                raise VMError("bad_addr")
            s["mem"][arg] = stk.pop()
        elif op == "IN":
            if s["inp"] >= len(inputs):
                raise VMError("eof")
            stk.append(self.wrap(inputs[s["inp"]]))
            s["inp"] += 1
        elif op == "HALT":
            return True
        if "stack_limit" in self.opt and len(stk) > self.s:
            raise VMError("overflow")
        s["pc"] = nxt
        return False

    # --- reference source (one function, if/elif chain)
    def source(self, order=None, muts=None, gmut=None):
        g = gmut or ""
        W, n_mem = self.w, self.m
        L = ["def run_vm(program, inputs):", f"    W = {W}", "    MOD_ = 1 << W", "    HALF = MOD_ >> 1", "",
             "    def wrap(x):", "        return (x + HALF) % MOD_ - HALF", "",
             "    pc = 0", "    stack = []", "    out = []", "    rstack = []", f"    mem = [0] * {n_mem}", "    nin = 0",
             "    steps = 0", "    n = len(program)", f"    limit = {self.limit + (1 if g == 'timeout' else 0)}",
             "    status = None", "    while True:", "        if pc == n:", "            status = 'end'", "            break",
             "        if steps >= limit:", "            status = 'timeout'", "            break",
             "        op = program[pc][0]", "        arg = program[pc][1] if len(program[pc]) > 1 else None",
             "        # work on copies so that a failing instruction changes nothing",
             "        s2 = stack[:]" if g != "atomic" else "        s2 = stack",
             "        out2 = out[:]", "        rs2 = rstack[:]", "        mem2 = mem[:]", "        nin2 = nin",
             "        npc = pc + 1", "        err = None", "        halted = False",
             "        need = {'POP': 1, 'DUP': 1, 'PRINT': 1, 'JZ': 1, 'JN': 1, 'STORE': 1}.get(op, 0)",
             "        if op in ('SWAP', 'OVER', 'ADD', 'SUB', 'MUL', 'DIV', 'MOD', 'AND', 'OR', 'XOR', 'SHL', 'SHR', 'SAR', 'LT', 'EQ'):",
             "            need = 2"]
        rel = "relative" in self.opt
        if rel:
            base = "pc + t" if g == "rel_base" else "pc + 1 + t"
        else:
            base = "t"
        end_ok = "0 <= x < n" if g == "end_target" else "0 <= x <= n"
        L[L.index("    status = None"):L.index("    status = None")] = [
            "    def target(t):", f"        x = {base}", f"        return x if {end_ok} else None", ""]
        L += ["        if len(s2) < need:", "            err = 'underflow'",
              "        elif op == 'PUSH':", "            s2.append(arg)" if g == "push_wrap" else "            s2.append(wrap(arg))",
              "        elif op == 'POP':", "            s2.pop()", "        elif op == 'DUP':", "            s2.append(s2[-1])",
              "        elif op == 'SWAP':", "            s2[-1], s2[-2] = s2[-2], s2[-1]",
              "        elif op == 'OVER':", "            s2.append(s2[-2])",
              "        elif op in ('ADD', 'SUB', 'MUL', 'DIV', 'MOD', 'AND', 'OR', 'XOR', 'SHL', 'SHR', 'SAR', 'LT', 'EQ'):",
              "            b = s2.pop()", "            a = s2.pop()",
              "            if op in ('DIV', 'MOD') and b == 0:", "                err = 'div_zero'",
              "            else:"]
        cmp_a, cmp_b = ("b", "a") if g == "cmp_order" else ("a", "b")
        if g == "trunc":
            div = ["                elif op == 'DIV':", "                    r = a // b", "                elif op == 'MOD':",
                   "                    r = a % b"]
        else:
            div = ["                elif op in ('DIV', 'MOD'):", "                    q = abs(a) // abs(b)",
                   "                    if (a < 0) != (b < 0):", "                        q = -q"]
            if g == "mod_sign":
                div += ["                    r = q if op == 'DIV' else a % b"]
            else:
                div += ["                    r = q if op == 'DIV' else a - b * q"]
        shift = "b" if g == "shift_mask" else "b % W"
        shr = f"a >> ({shift})" if g == "shr_arith" else f"(a % MOD_) >> ({shift})"
        L += ["                if op == 'ADD':", "                    r = a + b", "                elif op == 'SUB':",
              "                    r = a - b", "                elif op == 'MUL':", "                    r = a * b", *div,
              "                elif op == 'AND':", "                    r = a & b", "                elif op == 'OR':",
              "                    r = a | b", "                elif op == 'XOR':", "                    r = a ^ b",
              "                elif op == 'SHL':", f"                    r = a << ({shift})", "                elif op == 'SHR':",
              f"                    r = {shr}", "                elif op == 'SAR':", f"                    r = a >> ({shift})",
              "                elif op == 'LT':", f"                    r = 1 if {cmp_a} < {cmp_b} else 0",
              "                else:", "                    r = 1 if a == b else 0",
              "                s2.append(r if op in ('ADD', 'SUB') else wrap(r))" if g == "add_wrap" else "                s2.append(wrap(r))",
              "        elif op == 'JMP':", "            npc = target(arg)", "            if npc is None:", "                err = 'bad_jump'",
              "        elif op in ('JZ', 'JN'):", "            a = s2.pop()", "            take = a == 0 if op == 'JZ' else a < 0"]
        if g == "jz_check":
            L += ["            npc = target(arg)", "            if npc is None:", "                err = 'bad_jump'",
                  "            elif not take:", "                npc = pc + 1"]
        else:
            L += ["            if take:", "                npc = target(arg)", "                if npc is None:",
                  "                    err = 'bad_jump'"]
        call_ret = "pc" if g == "call_ret" else "pc + 1"
        call_cmp = ">" if g == "call_obo" else ">="
        addr = f"0 <= arg <= {n_mem}" if g == "addr_obo" else f"0 <= arg < {n_mem}"
        L += ["        elif op == 'PRINT':", "            out2.append(s2.pop())",
              "        elif op == 'CALL':", "            npc = target(arg)", "            if npc is None:", "                err = 'bad_jump'",
              f"            elif len(rs2) {call_cmp} {self.r}:", "                err = 'call_overflow'", "            else:",
              f"                rs2.append({call_ret})",
              "        elif op == 'RET':", "            if not rs2:", "                err = 'ret_empty'", "            else:",
              "                npc = rs2.pop()",
              "        elif op in ('LOAD', 'STORE'):", f"            if not ({addr}):", "                err = 'bad_addr'",
              "            elif op == 'LOAD':", "                s2.append(mem2[arg])", "            else:",
              "                mem2[arg] = s2.pop()",
              "        elif op == 'IN':", "            if nin2 >= len(inputs):", "                err = 'eof'", "            else:",
              "                s2.append(wrap(inputs[nin2]))", "                nin2 += 1",
              "        elif op == 'HALT':", "            halted = True"]
        if "stack_limit" in self.opt:
            cmp = ">=" if g == "limit_obo" else ">"
            L += [f"        if err is None and len(s2) {cmp} {self.s}:", "            err = 'overflow'"]
        L += ["        if err is not None:", "            status = err"]
        if g == "steps":
            L += ["            steps += 1"]
        L += ["            break", "        stack, out, rstack, mem, nin = s2, out2, rs2, mem2, nin2", "        steps += 1"]
        if g == "halt_pc":
            L += ["        pc = npc"]
        L += ["        if halted:", "            status = 'halt'", "            break"]
        if g != "halt_pc":
            L += ["        pc = npc"]
        L += ["    return {'status': status, 'pc': pc, 'steps': steps, 'stack': stack, 'out': out}"]
        return "\n".join(L) + "\n"

    def mut_list(self):
        m = [("detail", "push_wrap", "PUSH does not wrap its operand"),
             ("detail", "add_wrap", "ADD and SUB results not wrapped"),
             ("detail", "atomic", "a failing instruction still pops its operands"),
             ("obo", "steps", "the failing instruction is counted as a step"),
             ("obo", "timeout", "one step too many before timeout"),
             ("obo", "end_target", "a jump to len(program) treated as bad_jump"),
             ("detail", "jz_check", "conditional jump target checked even when the jump is not taken"),
             ("detail", "halt_pc", "pc moves past HALT")]
        o = self.opt
        if "divmod" in o:
            m += [("rounding", "trunc", "floor division instead of truncation"),
                  ("rounding", "mod_sign", "MOD takes the sign of the divisor (Python %)")]
        if "stack_limit" in o:
            m.append(("obo", "limit_obo", f"overflow at {self.s} values instead of above {self.s}"))
        if "relative" in o:
            m.append(("obo", "rel_base", "relative jumps counted from the jump itself"))
        if "call" in o:
            m += [("detail", "call_ret", "CALL saves its own address"),
                  ("obo", "call_obo", "one call too many allowed")]
        if "shifts" in o:
            m += [("detail", "shr_arith", "SHR shifts arithmetically"), ("detail", "shift_mask", "shift count not reduced mod W")]
        if "mem" in o:
            m.append(("obo", "addr_obo", "address equal to the memory size accepted"))
        if "cmp" in o:
            m.append(("detail", "cmp_order", "LT compares the operands the wrong way round"))
        return m

    # --- programs
    def _val(self, rng):
        return rng.choice((0, 1, -1, 2, 3, 7, self.hi, self.lo, self.hi - 1, self.lo + 1, self.hi + 1, self.lo - 1,
                           rng.randint(self.lo, self.hi), rng.randint(-20, 20), 1 << (self.w - 2)))

    def _arg_for(self, op, rng, n, idx):
        if op == "PUSH":
            return self._val(rng)
        if op in ("JMP", "JZ", "JN", "CALL"):
            tgt = rng.choice((rng.randint(0, n), rng.randint(idx + 1, n), rng.randint(0, n), n, n + 1, -1, idx + 1))
            return tgt - (idx + 1) if "relative" in self.opt else tgt
        if op in ("LOAD", "STORE"):
            return rng.choice((0, 1, self.m - 1, self.m, rng.randint(0, self.m - 1)))
        return None

    NEED = {"POP": 1, "DUP": 1, "PRINT": 1, "JZ": 1, "JN": 1, "STORE": 1, "SWAP": 2, "OVER": 2, "ADD": 2, "SUB": 2,
            "MUL": 2, "DIV": 2, "MOD": 2, "AND": 2, "OR": 2, "XOR": 2, "SHL": 2, "SHR": 2, "SAR": 2, "LT": 2, "EQ": 2}

    def _soup(self, rng, n):
        ops = self.ops()
        prog = []
        depth = 0
        for idx in range(n):
            if depth < 2 and rng.random() < 0.6:
                op = rng.choice(("PUSH", "PUSH", "IN") if "input" in self.opt else ("PUSH",))
            else:
                for _ in range(4):  # mostly pick an op the expected stack depth can feed
                    op = rng.choice(ops)
                    if self.NEED.get(op, 0) <= depth or rng.random() < 0.1:
                        break
                if op == "HALT" and idx < n - 2 and rng.random() < 0.7:
                    op = "PRINT"
            arg = self._arg_for(op, rng, n, idx)
            prog.append([op] if arg is None else [op, arg])
            depth += {"PUSH": 1, "DUP": 1, "OVER": 1, "IN": 1, "LOAD": 1, "POP": -1, "PRINT": -1, "JZ": -1, "JN": -1,
                      "STORE": -1}.get(op, -1 if op in ("ADD", "SUB", "MUL", "DIV", "MOD", "AND", "OR", "XOR", "SHL",
                                                        "SHR", "SAR", "LT", "EQ") else 0)
            depth = max(depth, 0)
        return prog

    def _loop(self, rng):
        # counter loop: PUSH k; L: DUP; PRINT; PUSH d; SUB; DUP; JZ E; JMP L; E: <tail>
        k = rng.choice((2, 3, 4, 5, rng.randint(1, 12)))
        d = rng.choice((1, 1, 2))
        body = [["PUSH", k], ["DUP"], ["PRINT"], ["PUSH", d], ["SUB"], ["DUP"], ["JZ", 8], ["JMP", 1]]
        tail = [rng.choice((["HALT"], ["POP"], ["PRINT"], ["PUSH", self._val(rng)]))]
        prog = body + tail
        if "relative" in self.opt:
            prog = [[op, a - (i + 1)] if op in ("JZ", "JMP") else ([op, a] if a is not None else [op])
                    for i, (op, *rest) in enumerate(prog) for a in [rest[0] if rest else None]]
        return prog

    def _call(self, rng):
        # main: PUSH a; CALL F; PRINT; HALT; F: DUP; ADD; RET   (with optional recursion)
        prog = [["PUSH", self._val(rng)], ["CALL", 4], ["PRINT"], ["HALT"], ["DUP"], ["ADD"],
                rng.choice((["RET"], ["CALL", 4], ["RET"])) ]
        if "relative" in self.opt:
            prog = [[op, a - (i + 1)] if op == "CALL" else ([op, a] if a is not None else [op])
                    for i, (op, *rest) in enumerate(prog) for a in [rest[0] if rest else None]]
        return prog

    def random_args(self, rng, n=None):
        r = rng.random()
        if r < 0.25:
            prog = self._loop(rng)
            if rng.random() < 0.5:
                prog = self._soup(rng, rng.randint(2, 4)) + prog if "relative" in self.opt else prog
        elif r < 0.35 and "call" in self.opt:
            prog = self._call(rng)
        else:
            prog = self._soup(rng, n or rng.randint(*self.len_range))
        inputs = [self._val(rng) for _ in range(rng.randint(0, 3))]
        return (prog, inputs)

    def example_args(self, rng):
        return self.random_args(rng, n=rng.randint(5, 8))

    def boundary_args(self, rng, per_rule):
        hi, lo = self.hi, self.lo
        out = [([], []), ([["HALT"]], []), ([["PUSH", hi], ["PUSH", 1], ["ADD"], ["PRINT"]], []),
               ([["PUSH", lo], ["PUSH", 1], ["SUB"], ["PUSH", hi + 1], ["PUSH", lo - 1]], []),
               ([["PUSH", 1], ["JZ", 99], ["PUSH", 0], ["JZ", 99]], []),
               ([["JMP", 0]], []), ([["POP"]], []), ([["PUSH", 5], ["JMP", 0 if "relative" in self.opt else 2]], []),
               ([["PUSH", 5], ["JMP", 1 if "relative" in self.opt else 3]], [])]
        o = self.opt
        if "divmod" in o:
            for a, b in ((-7, 2), (7, -2), (-7, -2), (lo, -1), (5, 0)):
                out.append(([["PUSH", a], ["PUSH", b], ["DIV"], ["PUSH", a], ["PUSH", b], ["MOD"]], []))
        if "stack_limit" in o:
            out.append(([["PUSH", 1]] * (self.s + 1), []))
            out.append(([["PUSH", 1]] * self.s + [["DUP"]], []))
        if "shifts" in o:
            out.append(([["PUSH", -8], ["PUSH", 1], ["SHR"], ["PUSH", -8], ["PUSH", 1], ["SAR"], ["PUSH", 1],
                         ["PUSH", self.w + 1], ["SHL"]], []))
        if "mem" in o:
            out.append(([["PUSH", 3], ["STORE", self.m - 1], ["LOAD", self.m - 1], ["LOAD", self.m]], []))
        if "input" in o:
            out.append(([["IN"], ["IN"], ["ADD"], ["IN"]], [hi, 1]))
        if "call" in o:
            out.append((self._call(rng), []))
        if "cmp" in o:
            out.append(([["PUSH", 1], ["PUSH", 2], ["LT"], ["PUSH", -1], ["PUSH", -1], ["EQ"]], []))
        out.append((self._loop(rng), []))
        return out

    # --- prompt
    def signature(self):
        return "run_vm(program, inputs)"

    def spec(self):
        W, lo, hi = self.w, self.lo, self.hi
        o = self.opt
        jump = ("relative: the target is (index of the jump instruction) + 1 + t" if "relative" in o
                else "absolute: the target is t")
        lines = [
            f"Implement `{self.signature()}`, the interpreter for a small stack machine used in our firmware tests.",
            "",
            "`program` is a list of instructions; each is a list `[OP]` or `[OP, n]` with an int operand. `inputs` is "
            "a list of ints. The machine has a program counter pc (starting at 0), a stack of ints (empty at the "
            "start; \"top\" is the last pushed), an output list and a step counter (0)."
            + (f" It also has a return stack (empty) and {self.m} memory cells numbered 0..{self.m - 1}, all 0."
               if ("call" in o and "mem" in o) else
               " It also has a return stack (empty)." if "call" in o else
               f" It also has {self.m} memory cells numbered 0..{self.m - 1}, all 0." if "mem" in o else ""),
            "",
            "Rules:",
            f"1. Values are {W}-bit two's complement integers, from {lo} to {hi}. wrap(x) maps any integer x to that "
            f"range: wrap(x) = ((x + {1 << (W - 1)}) mod {1 << W}) - {1 << (W - 1)} (so {hi} + 1 wraps to {lo}). Every "
            "value pushed by an instruction goes through wrap (operands of PUSH included).",
            f"2. The run loop: if pc == len(program), stop with status \"end\". Otherwise, if the step counter equals "
            f"{self.limit}, stop with status \"timeout\". Otherwise execute program[pc]. If it succeeds, the step counter "
            "goes up by 1; if it was HALT, stop with status \"halt\" (pc stays at the HALT instruction); else pc becomes "
            "the next pc (pc + 1 unless the instruction jumps).",
            "3. Errors are atomic: if an instruction fails, stop with the error name as the status. The failing "
            "instruction has no effect at all (stack, output, memory, return stack and input position are as before "
            "it), pc stays at it, and it is not counted as a step.",
            "4. An instruction that needs k values from the stack fails with \"underflow\" if the stack has fewer than "
            "k; this is checked before any other error of that instruction.",
            f"5. Jumps are {jump}. A target must be between 0 and len(program) inclusive (len(program) is allowed and "
            "makes the next loop iteration stop with \"end\"); any other target fails with \"bad_jump\". A conditional "
            "jump checks its target only when it actually jumps.",
            "6. For binary operations, pop b (the top) and then a; the result is pushed after wrap.",
        ]
        k = 7
        if "stack_limit" in o:
            lines.append(f"{k}. The stack may hold at most {self.s} values: an instruction that would leave more than "
                         f"{self.s} values on the stack fails with \"overflow\" (checked after its other errors).")
            k += 1
        if "call" in o:
            lines.append(f"{k}. CALL t: jump to the target like JMP (bad target: \"bad_jump\"); push pc + 1 onto the "
                         f"return stack, which holds at most {self.r} entries (if it is already full: "
                         f"\"call_overflow\", checked after the target). RET: pop the return stack and continue at that "
                         f"index (empty return stack: \"ret_empty\").")
            k += 1
        if "divmod" in o:
            lines.append(f"{k}. DIV and MOD round toward zero like C: DIV gives a / b with the fraction dropped "
                         f"(-7 DIV 2 = -3), MOD gives a - b * (a DIV b) (so -7 MOD 2 = -1 and 7 MOD -2 = 1). b = 0 "
                         f"fails with \"div_zero\". The result is wrapped ({lo} DIV -1 = {lo}).")
            k += 1
        if "shifts" in o:
            lines.append(f"{k}. Shifts pop b (the count) then a, and use s = b mod {W} (a non-negative number). "
                         f"SHL: a shifted left by s, wrapped. SHR (logical): take the unsigned {W}-bit pattern of a "
                         f"(a mod {1 << W}), shift right by s, then wrap. SAR (arithmetic): floor(a / 2**s).")
            k += 1
        if "mem" in o:
            lines.append(f"{k}. LOAD n pushes memory cell n; STORE n pops a value into cell n. n outside "
                         f"0..{self.m - 1} fails with \"bad_addr\".")
            k += 1
        if "input" in o:
            lines.append(f"{k}. IN pushes wrap(next unread value of `inputs`); if all inputs were read it fails with "
                         "\"eof\".")
            k += 1
        ops = [
            "- PUSH n: push wrap(n). POP: remove the top. DUP: push a copy of the top.",
            "- ADD, SUB: a + b, a - b.",
            "- JMP t: jump. JZ t: pop a; jump if a == 0.",
            "- PRINT: pop a value and append it to the output.",
            "- HALT: stop (see rule 2).",
        ]
        if "jn" in o:
            ops.append("- JN t: pop a; jump if a < 0.")
        if "swap_over" in o:
            ops.append("- SWAP: exchange the top two values. OVER: push a copy of the value below the top (needs 2).")
        if "mul" in o:
            ops.append("- MUL: a * b.")
        if "divmod" in o:
            ops.append("- DIV, MOD: see above.")
        if "bits" in o:
            ops.append("- AND, OR, XOR: bitwise on the two's complement values (Python's &, |, ^ on the ints give the "
                       "same result).")
        if "shifts" in o:
            ops.append("- SHL, SHR, SAR: see above.")
        if "cmp" in o:
            ops.append("- LT: push 1 if a < b else 0. EQ: push 1 if a == b else 0.")
        if "call" in o:
            ops.append("- CALL t, RET: see above.")
        if "mem" in o:
            ops.append("- LOAD n, STORE n: see above.")
        if "input" in o:
            ops.append("- IN: see above.")
        lines += ["", "Instructions:", *ops, "",
                  "Return a dict `{\"status\": str, \"pc\": int, \"steps\": int, \"stack\": list, \"out\": list}` "
                  "describing the machine when it stopped (stack bottom first)."]
        return "\n".join(lines)


# =================================================================== TCP-style reassembly

TCP_OPT = ("fin", "rst", "cap", "dupack", "paws", "dupseg", "overlap_last")


class TCP(MDomain):
    entry = "tcp_receive"

    def __init__(self, rng: random.Random, level: int, kn: dict, edge_kind: Optional[str]):
        self.bits = 16 if level == 4 else rng.choice((16, 32))
        self.opt = set(rng.sample(TCP_OPT, kn["tcp_opt"]))
        self.win = rng.randint(6, 14)
        self.cap = rng.randint(3, self.win - 2)
        self.n_events = kn["tcp_events"]

    def n_rules(self):
        return 6 + len(self.opt)

    @property
    def mod(self):
        return 1 << self.bits

    # --- reference model (absolute sequence numbers)
    def run(self, args):
        isn, events = args
        M, half = self.mod, self.mod >> 1
        o = self.opt
        nxt = isn % M
        buf: dict[int, str] = {}
        data: list[str] = []
        acks: list[int] = []
        st = {"dup_bytes": 0, "dropped": 0, "dup_segments": 0, "paws": 0}
        state = "open"
        fin = None
        ts_recent = None
        dup_run = 0
        fast = []
        prev_ack = None
        for idx, ev in enumerate(events):
            kind = ev[0]
            is_dup = False
            if state != "open":
                acks.append(nxt)
                prev_ack = nxt
                dup_run = 0
                continue
            if kind == "rst":
                if ev[1] % M == nxt:
                    state = "reset"
                    buf.clear()
                acks.append(nxt)
                prev_ack = nxt
                dup_run = 0
                continue
            ts = ev[3] if (kind == "seg" and "paws" in o) else (ev[2] if (kind == "fin" and "paws" in o) else None)
            if ts is not None and ts_recent is not None and ts < ts_recent:
                st["paws"] += 1
                acks.append(nxt)
                prev_ack = nxt
                dup_run = 0
                continue
            seq = ev[1] % M
            if ts is not None and ((seq - nxt) % M == 0 or (seq - nxt) % M >= half):
                ts_recent = ts
            if kind == "fin":
                off = (seq - nxt) % M
                if fin is None and off < half and off < self.win:
                    fin = seq
                    for s in list(buf):
                        if (s - nxt) % M >= off:
                            del buf[s]
                            st["dropped"] += 1
            else:
                text = ev[2]
                old = 0
                for i, ch in enumerate(text):
                    s = (seq + i) % M
                    off = (s - nxt) % M
                    if off >= half:
                        st["dup_bytes"] += 1
                        old += 1
                    elif off >= self.win or (fin is not None and off >= (fin - nxt) % M):
                        st["dropped"] += 1
                    elif s in buf:
                        if "overlap_last" in o:
                            buf[s] = ch
                    elif "cap" in o and len(buf) >= self.cap:
                        st["dropped"] += 1
                    else:
                        buf[s] = ch
                if text and old == len(text):
                    st["dup_segments"] += 1
            while nxt in buf:
                data.append(buf.pop(nxt))
                nxt = (nxt + 1) % M
            if fin is not None and nxt == fin:
                nxt = (nxt + 1) % M
                state = "closed"
            if kind == "seg" and ev[2] and prev_ack == nxt and buf:
                is_dup = True
            acks.append(nxt)
            if "dupack" in o:
                if is_dup:
                    dup_run += 1
                    if dup_run == 3:
                        fast.append(idx)
                        dup_run = 0
                else:
                    dup_run = 0
            prev_ack = nxt
        res = {"data": "".join(data), "acks": acks, "dup_bytes": st["dup_bytes"], "dropped": st["dropped"],
               "state": state}
        if "dupack" in o:
            res["fast_retransmit"] = fast
        if "paws" in o:
            res["paws_drops"] = st["paws"]
        if "dupseg" in o:
            res["dup_segments"] = st["dup_segments"]
        return res

    # --- reference source (offset arithmetic, different layout from the model)
    def source(self, order=None, muts=None, gmut=None):
        g = gmut or ""
        o = self.opt
        M = self.mod
        half_cmp = ">" if g == "half" else ">="
        win_cmp = ">" if g == "win_obo" else ">="
        L = [f"def tcp_receive(isn, events):", f"    MOD = {M}", f"    HALF = {M >> 1}", f"    WIN = {self.win}",
             "    rcv = isn % MOD", "    pending = {}  # absolute seq -> byte", "    got = []", "    acks = []",
             "    dup_bytes = dropped = dup_segments = paws_drops = 0", "    state = 'open'", "    fin = None",
             "    ts_recent = None", "    run = 0", "    fast = []", "    last_ack = None", "",
             "    def offset(s):", "        return (s - rcv) % MOD", "",
             "    for idx, ev in enumerate(events):", "        kind = ev[0]",
             "        if state != 'open':", "            acks.append(rcv)", "            last_ack = rcv", "            run = 0",
             "            continue"]
        if "rst" in o:
            rst_ok = "ev[1] % MOD == rcv" if g != "rst_any" else "offset(ev[1] % MOD) < WIN"
            L += ["        if kind == 'rst':", f"            if {rst_ok}:", "                state = 'reset'",
                  "                pending = {}", "            acks.append(rcv)", "            last_ack = rcv", "            run = 0",
                  "            continue"]
        L += ["        seq = ev[1] % MOD"]
        if "paws" in o:
            ts_expr = "ev[3] if kind == 'seg' else ev[2]"
            paws_cmp = "<=" if g == "paws_obo" else "<"
            L += [f"        ts = {ts_expr}", f"        if ts_recent is not None and ts {paws_cmp} ts_recent:",
                  "            paws_drops += 1", "            acks.append(rcv)", "            last_ack = rcv", "            run = 0",
                  "            continue"]
            if g == "paws_update":
                L += ["        ts_recent = ts"]
            else:
                L += [f"        if offset(seq) == 0 or offset(seq) {half_cmp} HALF:", "            ts_recent = ts"]
        if "fin" in o:
            L += ["        if kind == 'fin':", "            f_off = offset(seq)",
                  f"            if fin is None and not f_off {half_cmp} HALF and not f_off {win_cmp} WIN:",
                  "                fin = seq"]
            if g != "fin_purge":
                L += ["                for s in sorted(pending):", "                    if offset(s) >= f_off:",
                      "                        del pending[s]", "                        dropped += 1"]
        L += ["        if kind == 'seg':", "            old = 0", "            for i, ch in enumerate(ev[2]):",
              "                s = (seq + i) % MOD", "                off = offset(s)",
              f"                if off {half_cmp} HALF:", "                    dup_bytes += 1", "                    old += 1",
              f"                elif off {win_cmp} WIN:", "                    dropped += 1"]
        if "fin" in o:
            L += ["                elif fin is not None and off >= offset(fin):", "                    dropped += 1"]
        L += ["                elif s in pending:"]
        if ("overlap_last" in o) != (g == "overlap"):
            L += ["                    pending[s] = ch"]
        else:
            L += ["                    pass"]
        if "cap" in o:
            cap_cmp = ">" if g == "cap_obo" else ">="
            L += [f"                elif len(pending) {cap_cmp} {self.cap}:", "                    dropped += 1"]
        L += ["                else:", "                    pending[s] = ch"]
        if "dupseg" in o:
            L += ["            if ev[2] and old == len(ev[2]):", "                dup_segments += 1"]
        L += ["        while rcv in pending:", "            got.append(pending.pop(rcv))", "            rcv = (rcv + 1) % MOD"]
        if "fin" in o:
            fin_step = "rcv" if g == "fin_seq" else "(rcv + 1) % MOD"
            L += ["        if fin is not None and rcv == fin:", f"            rcv = {fin_step}", "            state = 'closed'"]
        L += ["        acks.append(rcv)"]
        if "dupack" in o:
            cond = "kind == 'seg' and ev[2] and last_ack == rcv" + ("" if g == "dupack_any" else " and pending")
            reset = "" if g == "dupack_reset" else "            run = 0"
            L += [f"        if {cond}:", "            run += 1", "            if run == 3:", "                fast.append(idx)"]
            if reset:
                L += ["    " + reset]
            L += ["        else:", "            run = 0"]
        L += ["        last_ack = rcv",
              "    res = {'data': ''.join(got), 'acks': acks, 'dup_bytes': dup_bytes, 'dropped': dropped, 'state': state}"]
        if "dupack" in o:
            L += ["    res['fast_retransmit'] = fast"]
        if "paws" in o:
            L += ["    res['paws_drops'] = paws_drops"]
        if "dupseg" in o:
            L += ["    res['dup_segments'] = dup_segments"]
        L += ["    return res"]
        return "\n".join(L) + "\n"

    def mut_list(self):
        m = [("obo", "half", "a byte exactly half the sequence space ahead is treated as new"),
             ("obo", "win_obo", "a byte at offset WIN accepted"),
             ("detail", "overlap", "the wrong copy wins when bytes overlap")]
        o = self.opt
        if "fin" in o:
            m += [("detail", "fin_seq", "FIN does not consume a sequence number"),
                  ("detail", "fin_purge", "bytes already buffered beyond the FIN are kept")]
        if "rst" in o:
            m.append(("detail", "rst_any", "any in-window RST accepted"))
        if "cap" in o:
            m.append(("obo", "cap_obo", "one byte more than the cap buffered"))
        if "dupack" in o:
            m += [("detail", "dupack_any", "every repeated ACK counts as a duplicate"),
                  ("detail", "dupack_reset", "duplicate-ACK count not reset after a fast retransmit")]
        if "paws" in o:
            m += [("obo", "paws_obo", "a timestamp equal to ts_recent rejected"),
                  ("detail", "paws_update", "ts_recent updated from every accepted segment")]
        return m

    # --- events
    def _stream(self, rng, n):
        return "".join(rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(n))

    def random_args(self, rng, n=None):
        M = self.mod
        isn = rng.choice((M - rng.randint(1, 6), rng.randint(0, M - 1), 0, M - 1))
        total = rng.randint(4, 3 * self.win)
        stream = self._stream(rng, total)
        events: list = []
        ts = rng.randint(1, 50)
        pos = 0
        for _ in range(n or rng.randint(*self.n_events)):
            r = rng.random()
            if r < 0.55:  # a slice near the front, sometimes out of order or overlapping
                i = max(0, min(total - 1, pos + rng.randint(-3, self.win)))
                j = min(total, i + rng.randint(0, 6))
                piece = stream[i:j]
                if rng.random() < 0.15 and piece:  # a conflicting copy
                    piece = piece[:-1] + "Z"
                ev = ["seg", (isn + i) % M, piece]
                if i <= pos:
                    pos = max(pos, j)
            elif r < 0.7:  # retransmission of old data
                i = rng.randint(0, max(0, pos - 1))
                ev = ["seg", (isn + i) % M, stream[i:i + rng.randint(1, 4)]]
            elif r < 0.78:
                ev = ["seg", (isn + pos + rng.choice((self.win - 1, self.win, self.win + 1, M // 2))) % M, "xy"]
            elif r < 0.86 and "fin" in self.opt:
                ev = ["fin", (isn + rng.choice((total, pos, pos + 2))) % M]
            elif r < 0.92 and "rst" in self.opt:
                ev = ["rst", (isn + pos + rng.choice((0, 0, 1, 3))) % M]
            else:
                ev = ["seg", (isn + pos) % M, ""]
            if "paws" in self.opt and ev[0] != "rst":
                ts += rng.choice((0, 1, 1, 2, -1, -3))
                ev.append(ts)
            events.append(ev)
        return (isn, events)

    def example_args(self, rng):
        return self.random_args(rng, n=rng.randint(4, 6))

    def boundary_args(self, rng, per_rule):
        M, W = self.mod, self.win
        isn = M - 2
        p = "paws" in self.opt

        def seg(off, text, ts=10):
            return ["seg", (isn + off) % M, text] + ([ts] if p else [])

        out = [(isn, [seg(0, "ab"), seg(2, "cd"), seg(0, "ab")]),
               (isn, [seg(W, "x"), seg(W - 1, "y"), seg(1, "q"), seg(0, "p")]),
               (isn, [seg(M // 2, "z"), seg(-1, "o"), seg(0, "")]),
               (isn, [seg(2, "CD"), seg(1, "bcd"), seg(0, "a")])]
        if "fin" in self.opt:
            f = ["fin", (isn + 3) % M] + ([10] if p else [])
            out.append((isn, [seg(4, "e"), f, seg(0, "abcd"), seg(0, "x")]))
        if "rst" in self.opt:
            out.append((isn, [seg(1, "b"), ["rst", (isn + 1) % M], ["rst", isn % M], seg(0, "a")]))
        if "cap" in self.opt:
            out.append((isn, [seg(1, "b" * (self.cap + 2)), seg(0, "a")]))
        if "dupack" in self.opt:
            out.append((isn, [seg(0, "a"), seg(3, "d"), seg(4, "e"), seg(5, "f"), seg(6, "g"), seg(1, "bc")]))
        if "paws" in self.opt:
            out.append((isn, [seg(0, "a", 20), seg(1, "b", 19), seg(1, "b", 20), seg(5, "f", 5), seg(2, "c", 20)]))
        return out

    def signature(self):
        return "tcp_receive(isn, events)"

    def spec(self):
        M, W, o = self.mod, self.win, self.opt
        half = M >> 1
        lines = [
            f"Implement `{self.signature()}`, the receive side of a TCP-like byte stream.",
            "",
            f"Sequence numbers are {self.bits}-bit: all sequence arithmetic is mod {M}. Every data byte has its own "
            f"sequence number; `isn` is the sequence number of the first byte the receiver expects. The receiver "
            f"keeps rcv_nxt (initially isn mod {M}), a buffer of received-but-not-yet-delivered bytes (by sequence "
            f"number), the delivered data, and a state \"open\".",
            "",
            "`events` is a list processed in order. Kinds:",
            "- `[\"seg\", seq, text" + (", ts" if "paws" in o else "") + "]`: a segment; text[i] is the byte with sequence "
            "number seq + i (text may be empty).",
        ]
        if "fin" in o:
            lines.append("- `[\"fin\", seq" + (", ts" if "paws" in o else "") + "]`: the sender's stream ends just before "
                         "sequence number seq.")
        if "rst" in o:
            lines.append("- `[\"rst\", seq]`: a reset request.")
        lines += [
            "",
            "Rules, applied to each event in this order:",
            "1. If the state is not \"open\", the event is ignored except that the ACK rule still records an ACK.",
        ]
        k = 2
        if "rst" in o:
            lines.append(f"{k}. RST: if seq mod {M} == rcv_nxt exactly, the state becomes \"reset\" and the buffer is "
                         f"emptied; otherwise the RST is ignored. Either way, go to the ACK rule.")
            k += 1
        if "paws" in o:
            lines.append(f"{k}. PAWS: the receiver keeps ts_recent (initially unset). A seg or fin whose ts is smaller "
                         "than ts_recent is discarded whole: count it in paws_drops and go to the ACK rule. Otherwise, if the "
                         "event's seq has offset 0 or is old (see the next rule), set ts_recent = ts.")
            k += 1
        lines.append(f"{k}. The offset of a sequence number s is (s - rcv_nxt) mod {M}, computed with rcv_nxt as it is "
                     f"at that moment. s is \"old\" when its offset is >= {half}.")
        k += 1
        if "fin" in o:
            lines.append(f"{k}. FIN: ignore it if a FIN was already accepted, or its seq is old, or its offset is >= "
                         f"{W}. Otherwise remember fin = seq, and remove from the buffer every byte whose offset is >= "
                         f"the FIN's offset, counting each removed byte in dropped.")
            k += 1
        seg_rules = [f"   a. old: count it in dup_bytes;",
                     f"   b. else offset >= {W} (outside the window): count it in dropped;"]
        if "fin" in o:
            seg_rules.append("   c. else if a FIN was accepted and the byte's offset is >= the FIN's offset: count it in dropped;")
        seg_rules.append("   " + ("d" if "fin" in o else "c") + ". else if a byte with that sequence number is already "
                         "buffered: " + ("the new byte replaces it;" if "overlap_last" in o else
                                         "keep the buffered byte (the first copy wins);"))
        if "cap" in o:
            seg_rules.append(f"   {'e' if 'fin' in o else 'd'}. else if the buffer already holds {self.cap} bytes: count "
                             f"it in dropped;")
        seg_rules.append("   otherwise put it in the buffer.")
        lines.append(f"{k}. Segment bytes are handled one at a time, in order:")
        lines += seg_rules
        k += 1
        if "dupseg" in o:
            lines.append(f"{k}. A segment with non-empty text in which every byte was old counts in dup_segments.")
            k += 1
        lines.append(f"{k}. Delivery: while the buffer holds the byte with sequence number rcv_nxt, remove it, append it "
                     f"to the delivered data and set rcv_nxt = (rcv_nxt + 1) mod {M}."
                     + (f" Then, if a FIN was accepted and rcv_nxt == fin, set rcv_nxt = (fin + 1) mod {M} (the FIN uses "
                        f"one sequence number) and the state becomes \"closed\"." if "fin" in o else ""))
        k += 1
        lines.append(f"{k}. ACK rule: append rcv_nxt to acks. Every event gets exactly one ACK, including ignored, "
                     f"discarded and reset events.")
        if "dupack" in o:
            k += 1
            lines.append(f"{k}. Duplicate ACKs: an event is a duplicate ACK if it is a seg with non-empty text, that was "
                         "not discarded or ignored, its ACK equals the previous event's ACK, and the buffer is not empty "
                         "after delivery. Keep a count of consecutive duplicate ACKs; any other event sets it to 0. When "
                         "the count reaches 3, append the event's index (0-based position in `events`) to "
                         "fast_retransmit and set the count to 0.")
        if "rst" in o or "paws" in o:
            pass
        keys = ["\"data\": the delivered bytes as a string", "\"acks\": list of ints", "\"dup_bytes\": int",
                "\"dropped\": int", "\"state\": \"open\"" + (", \"closed\"" if "fin" in o else "")
                + (" or \"reset\"" if "rst" in o else "")]
        if "dupack" in o:
            keys.append("\"fast_retransmit\": list of ints")
        if "paws" in o:
            keys.append("\"paws_drops\": int")
        if "dupseg" in o:
            keys.append("\"dup_segments\": int")
        lines += ["", "All counters start at 0. Return a dict with exactly these keys: " + "; ".join(keys) + "."]
        text = "\n".join(lines)
        return text


# =================================================================== MVCC

MVCC_OPT = ("delete", "fuw", "serializable", "gc", "scan", "readonly_free", "reuse_error")


class MVCC(MDomain):
    entry = "mvcc"

    def __init__(self, rng: random.Random, level: int, kn: dict, edge_kind: Optional[str]):
        self.opt = set(rng.sample(MVCC_OPT, kn["mvcc_opt"]))
        self.n_ops = kn["mvcc_ops"]
        self.keys = list(rng.sample(("acct:1", "acct:2", "acct:3", "cfg", "user:7", "user:8"), rng.randint(3, 4)))

    def n_rules(self):
        return 5 + len(self.opt)

    # --- reference model
    def run(self, args):
        (ops,) = args
        o = self.opt
        versions: dict[str, list] = {}  # key -> list of (ts, value, deleted)
        clock = 0
        txs: dict[str, dict] = {}
        used: set = set()
        out: list = []

        def visible(key, snap):
            best = None
            for ts, val, dead in versions.get(key, []):
                if ts <= snap and (best is None or ts > best[0]):
                    best = (ts, val, dead)
            return None if best is None or best[2] else best[1]

        def read(tx, key):
            if key in tx["writes"]:
                v = tx["writes"][key]
                return None if v is DEL else v
            return visible(key, tx["snap"])

        for op in ops:
            kind = op[0]
            if kind == "begin":
                if op[1] in txs or (op[1] in used and "reuse_error" in o):
                    out.append("error")
                    continue
                used.add(op[1])
                txs[op[1]] = {"snap": clock, "writes": {}, "reads": set()}
                out.append(clock)
                continue
            if kind == "gc":
                low = min((t["snap"] for t in txs.values()), default=clock)
                removed = 0
                for key in list(versions):
                    vs = sorted(versions[key])
                    base = max((i for i, v in enumerate(vs) if v[0] <= low), default=None)
                    if base is None:
                        continue
                    keep = vs[base:]
                    removed += base
                    if keep[0][2]:
                        keep = keep[1:]
                        removed += 1
                    if keep:
                        versions[key] = keep
                    else:
                        del versions[key]
                out.append(removed)
                continue
            tx = txs.get(op[1])
            if tx is None:
                out.append("error")
                continue
            if kind == "read":
                tx["reads"].add(op[2])
                out.append(read(tx, op[2]))
            elif kind in ("write", "delete"):
                key = op[2]
                if "fuw" in o and any(key in t["writes"] for name, t in txs.items() if name != op[1]):
                    out.append("blocked")
                    continue
                tx["writes"][key] = DEL if kind == "delete" else op[3]
                out.append("ok")
            elif kind == "scan":
                res = []
                for key in sorted(set(versions) | set(tx["writes"])):
                    if key.startswith(op[2]):
                        v = read(tx, key)
                        if v is not None:
                            res.append([key, v])
                            tx["reads"].add(key)
                out.append(res)
            elif kind == "abort":
                del txs[op[1]]
                out.append("aborted")
            elif kind == "commit":
                del txs[op[1]]
                check = set(tx["writes"]) | (tx["reads"] if "serializable" in o else set())
                if tx["writes"] and any(ts > tx["snap"] for k in check for ts, _v, _d in versions.get(k, [])):
                    out.append("conflict")
                    continue
                if not tx["writes"] and "readonly_free" in o:
                    out.append(tx["snap"])
                    continue
                clock += 1
                for k, v in tx["writes"].items():
                    versions.setdefault(k, []).append((clock, None if v is DEL else v, v is DEL))
                out.append(clock)
        return out

    def source(self, order=None, muts=None, gmut=None):
        g = gmut or ""
        o = self.opt
        cmp = ">=" if g == "conflict_obo" else ">"
        L = ["def mvcc(ops):", "    store = {}  # key -> list of [commit_ts, value, is_tombstone], oldest first",
             "    ts = 0", "    active = {}  # tx -> [snapshot, writes dict, read keys set]", "    seen = set()",
             "    out = []", "    TOMB = object()", "",
             "    def committed(key, snap):", "        val = None", "        for cts, v, dead in store.get(key, []):",
             "            if cts <= snap:", "                val = None if dead else v", "        return val", "",
             "    def get(t, key):"]
        if g == "own":
            L += ["        return committed(key, t[0])"]
        else:
            L += ["        if key in t[1]:", "            return None if t[1][key] is TOMB else t[1][key]",
                  "        return committed(key, t[0])"]
        L += ["", "    for op in ops:", "        kind = op[0]", "        if kind == 'begin':"]
        if "reuse_error" in o:
            L += ["            if op[1] in seen:", "                out.append('error')", "                continue"]
        snap = "ts + 1" if g == "snap" else "ts"
        L += ["            if op[1] in active:", "                out.append('error')", "                continue",
              "            seen.add(op[1])", f"            active[op[1]] = [{snap}, {{}}, set()]", f"            out.append({snap})",
              "            continue", "        if kind == 'gc':",
              "            low = min([t[0] for t in active.values()] or [ts])", "            removed = 0",
              "            for key in sorted(store):", "                vs = store[key]",
              "                idx = [i for i, v in enumerate(vs) if v[0] <= low]", "                if not idx:",
              "                    continue", "                base = idx[-1]", "                removed += base",
              "                vs = vs[base:]"]
        if g == "gc_tomb":
            L += ["                if vs[-1][2]:", "                    removed += len(vs)", "                    vs = []"]
        else:
            L += ["                if vs[0][2]:", "                    removed += 1", "                    vs = vs[1:]"]
        L += ["                if vs:", "                    store[key] = vs", "                else:", "                    del store[key]",
              "            out.append(removed)", "            continue",
              "        t = active.get(op[1])", "        if t is None:", "            out.append('error')", "            continue",
              "        if kind == 'read':", "            t[2].add(op[2])", "            out.append(get(t, op[2]))",
              "        elif kind in ('write', 'delete'):", "            key = op[2]"]
        if "fuw" in o:
            others = "active.items()" if g == "fuw_self" else "((n, x) for n, x in active.items() if n != op[1])"
            L += [f"            if any(key in x[1] for n, x in {others}):", "                out.append('blocked')",
                  "                continue"]
        L += ["            t[1][key] = TOMB if kind == 'delete' else op[3]", "            out.append('ok')",
              "        elif kind == 'scan':", "            rows = []",
              "            for key in sorted(set(store) | set(t[1])):", "                if not key.startswith(op[2]):",
              "                    continue", "                v = get(t, key)"]
        if g == "scan_none":
            L += ["                rows.append([key, v])", "                t[2].add(key)"]
        else:
            L += ["                if v is not None:", "                    rows.append([key, v])", "                    t[2].add(key)"]
        L += ["            out.append(rows)", "        elif kind == 'abort':", "            del active[op[1]]",
              "            out.append('aborted')", "        elif kind == 'commit':", "            del active[op[1]]",
              "            snap, writes, reads = t"]
        if "serializable" in o and g != "no_serial":
            L += ["            keys = set(writes) | reads"]
        else:
            L += ["            keys = set(writes)"]
        L += ["            clash = any(cts " + cmp + " snap for k in keys for cts, _v, _d in store.get(k, []))",
              "            if writes and clash:", "                out.append('conflict')", "                continue"]
        if "readonly_free" in o and g != "ro_bump":
            L += ["            if not writes:", "                out.append(snap)", "                continue"]
        L += ["            ts += 1", "            for k, v in writes.items():",
              "                store.setdefault(k, []).append([ts, None if v is TOMB else v, v is TOMB])",
              "            out.append(ts)", "    return out"]
        return "\n".join(L) + "\n"

    def mut_list(self):
        o = self.opt
        m = [("obo", "conflict_obo", "a version committed exactly at the snapshot counts as a conflict"),
             ("detail", "own", "reads do not see the transaction's own writes"),
             ("obo", "snap", "snapshot taken one commit later")]
        if "fuw" in o:
            m.append(("detail", "fuw_self", "a transaction blocks on its own pending write"))
        if "serializable" in o:
            m.append(("detail", "no_serial", "read set not validated at commit"))
        if "gc" in o:
            m.append(("detail", "gc_tomb", "GC drops keys whose newest version is a tombstone, even if still visible"))
        if "scan" in o:
            m.append(("detail", "scan_none", "scan lists deleted or missing keys with None"))
        if "readonly_free" in o:
            m.append(("detail", "ro_bump", "read-only commits take a new timestamp"))
        return m

    def random_args(self, rng, n=None):
        n = n or rng.randint(*self.n_ops)
        names = ["T1", "T2", "T3", "T4"]
        ops: list = []
        live: list = []
        began = 0
        for _ in range(n):
            r = rng.random()
            if (not live or r < 0.18) and began < len(names):
                name = names[began] if rng.random() > 0.08 or began == 0 else names[began - 1]
                began += 1
                ops.append(["begin", name])
                if name not in live:
                    live.append(name)
                continue
            tx = rng.choice(live) if live and rng.random() > 0.05 else rng.choice(names)
            key = rng.choice(self.keys)
            r = rng.random()
            if r < 0.3:
                ops.append(["read", tx, key])
            elif r < 0.55:
                ops.append(["write", tx, key, rng.randint(1, 99)])
            elif r < 0.62 and "delete" in self.opt:
                ops.append(["delete", tx, key])
            elif r < 0.68 and "scan" in self.opt:
                ops.append(["scan", tx, rng.choice(("acct:", "user:", "", "c"))])
            elif r < 0.74 and "gc" in self.opt:
                ops.append(["gc"])
            elif r < 0.8:
                ops.append(["abort", tx])
                if tx in live:
                    live.remove(tx)
            else:
                ops.append(["commit", tx])
                if tx in live:
                    live.remove(tx)
        return (ops,)

    def example_args(self, rng):
        return self.random_args(rng, n=rng.randint(6, 9))

    def boundary_args(self, rng, per_rule):
        a, b = self.keys[0], self.keys[1]
        d = "delete" in self.opt
        out = [([["begin", "T1"], ["begin", "T2"], ["write", "T1", a, 1], ["write", "T2", a, 2], ["commit", "T1"],
                 ["commit", "T2"], ["begin", "T3"], ["read", "T3", a]],),
               ([["begin", "T1"], ["write", "T1", a, 5], ["read", "T1", a], ["commit", "T1"], ["begin", "T2"],
                 ["read", "T2", a], ["commit", "T2"], ["begin", "T3"], ["read", "T3", a], ["commit", "T9"]],),
               ([["begin", "T1"], ["read", "T1", a], ["begin", "T2"], ["write", "T2", a, 7], ["commit", "T2"],
                 ["write", "T1", b, 1], ["commit", "T1"]],)]
        if d:
            out.append(([["begin", "T1"], ["write", "T1", a, 3], ["commit", "T1"], ["begin", "T2"], ["delete", "T2", a],
                         ["read", "T2", a], ["commit", "T2"], ["begin", "T3"], ["read", "T3", a]]
                        + ([["gc"]] if "gc" in self.opt else []),))
        if "gc" in self.opt:
            out.append(([["begin", "T1"], ["write", "T1", a, 1], ["commit", "T1"], ["begin", "T2"], ["begin", "T3"],
                         ["write", "T3", a, 2], ["commit", "T3"], ["gc"], ["read", "T2", a], ["commit", "T2"], ["gc"]],))
        if "reuse_error" in self.opt:
            out.append(([["begin", "T1"], ["commit", "T1"], ["begin", "T1"], ["read", "T1", a]],))
        return out

    def signature(self):
        return "mvcc(ops)"

    def spec(self):
        o = self.opt
        lines = [
            f"Implement `{self.signature()}`, a tiny multi-version key-value store with snapshot transactions.",
            "",
            "The store keeps, for every key, a list of committed versions; each version has a commit timestamp and "
            "a value" + (" or is a tombstone (a delete)" if "delete" in o else "") + ". A global commit counter starts "
            "at 0. `ops` is a list of operations, processed in order; return a list with one result per operation.",
            "",
            "Rules:",
            "1. `[\"begin\", tx]`: start transaction tx (a string) with snapshot = the current commit counter. Result: "
            "the snapshot (int)." + (" If the name tx was used by any earlier successful begin (even if that "
                                     "transaction finished), the result is \"error\" and nothing starts." if "reuse_error" in o else
                                     " A name may be reused after its transaction finished, but beginning a name that is "
                                     "currently active returns \"error\" and changes nothing."),
            "2. Visibility: a transaction with snapshot s sees, for each key, the committed version with the largest "
            "commit timestamp <= s; if there is none" + (" or it is a tombstone" if "delete" in o else "")
            + ", the key has no value (None).",
            "3. Read your own writes: `[\"read\", tx, key]` returns the value tx itself wrote last for key, if any"
            + (" (None if tx deleted it)" if "delete" in o else "") + "; otherwise the visible value per rule 2 (None if "
            "none). The key is added to tx's read set.",
            "4. `[\"write\", tx, key, value]` records value in tx's private write set (a later write to the same key in "
            "tx replaces it). Result: \"ok\". Nothing is visible to others before commit.",
            "5. Any operation naming a tx that is not active (never begun, or already committed or aborted) returns "
            "\"error\" and does nothing. `[\"abort\", tx]` discards tx and returns \"aborted\".",
            "6. `[\"commit\", tx]`: tx ends either way. If tx's write set is not empty and some key in "
            + ("its write set or its read set" if "serializable" in o else "its write set")
            + " has a committed version with commit timestamp > tx's snapshot, the result is \"conflict\" and nothing "
            "is written. Otherwise"
            + (", if the write set is empty, the result is tx's snapshot and the counter does not change; else" if
               "readonly_free" in o else "")
            + " the counter goes up by 1 and every key in the write set gets a new version with that timestamp; the "
            "result is the new counter value.",
        ]
        k = 7
        if "delete" in o:
            lines.append(f"{k}. `[\"delete\", tx, key]` records a delete of key in tx's write set (replacing any "
                         "earlier write to it in tx; a later write replaces the delete). On commit it becomes a tombstone "
                         "version. Result: \"ok\".")
            k += 1
        if "fuw" in o:
            lines.append(f"{k}. First updater wins: a write" + (" or delete" if "delete" in o else "") + " on a key that "
                         "another active transaction already has in its write set returns \"blocked\" and records "
                         "nothing (the blocking transaction's entry goes away when it commits or aborts).")
            k += 1
        if "scan" in o:
            lines.append(f"{k}. `[\"scan\", tx, prefix]`: for every key starting with prefix, in sorted order, that "
                         "has a value for tx (its own writes first, as for read), list `[key, value]`. Keys without a "
                         "value are left out. Every listed key is added to tx's read set.")
            k += 1
        if "gc" in o:
            lines.append(f"{k}. `[\"gc\"]`: let low = the smallest snapshot among active transactions, or the commit "
                         "counter if none is active. For each key, find its newest version with commit timestamp <= low; "
                         "remove every older version of that key"
                         + (", and also remove that version itself if it is a tombstone" if "delete" in o else "")
                         + ". Keys with no version <= low are untouched. Result: the number of versions removed.")
            k += 1
        return "\n".join(lines)


DEL = object()  # tombstone marker in the MVCC model


# =================================================================== the generator

DOMAINS = (VM, TCP, MVCC)


@register("code_generation.machines", task_type="code_generation", code=5, levels=tuple(LEVELS),
          description="large exactly specified state machines: stack VM, TCP-style reassembly, MVCC transactions")
def make(rng: random.Random, level: int) -> Draft:
    kn = LEVELS[level]
    for _attempt in range(10):
        cls = rng.choice(DOMAINS)
        edge_kind = rng.choice(cls.supports) if rng.random() < kn["edge_p"] else None
        dom = cls(rng, level, kn, edge_kind)
        built = assemble(dom, rng, kn, edge_kind)
        if built is None:
            continue
        parts = [dom.spec(), "", "Two worked examples (the hidden tests use many other inputs, including edge cases):"]
        for call, val in built.examples:
            parts.append(f"- `{call}` returns `{show_value(val)}`")
        parts += ["", ASK]
        tags = (f"domain:{dom.entry}", f"rules:{dom.n_rules()}", f"wrong:{built.wrong.kind}")
        notes = (f"{len(built.tests)} hidden tests ({built.n_boundary} targeted, {built.n_random} random, "
                 f"{built.n_killers} mistake-catching); {built.mutants_killed}/{built.mutants_total} plausible mistakes "
                 f"caught; wrong answer: {built.wrong.label}.")
        return Draft(
            prompt="\n".join(parts),
            grader={"type": "code", "entry": dom.entry, "tests": built.tests, "timeout_s": 20},
            reference=py_block(built.reference),
            wrong=py_block(built.wrong.src),
            max_tokens=kn["max_tokens"],
            case_class="edge" if edge_kind else "typical",
            edge_kind=edge_kind,
            tags=tags,
            notes=notes,
        )
    raise RuntimeError("code_generation.machines: could not build an item")  # pragma: no cover
