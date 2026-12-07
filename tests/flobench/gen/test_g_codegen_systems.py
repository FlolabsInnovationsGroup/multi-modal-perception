"""code_generation.systems (tiers 4-5): sandbox self-test, determinism, sizes, knobs, byte-level checks."""
from __future__ import annotations

import functools
import re
import struct

import pytest

from flobench.gen import LEVEL_DIFFICULTY, build_record, discover, item_rng
from flobench.gen import g_codegen_systems as mod
from flobench.gen.g_codegen_util import compile_entry, plain
from flobench.sandbox import same

NAME = "code_generation.systems"
LEVELS = (4, 5)
N = 20


def _gen():
    return discover()[NAME]


@functools.lru_cache(maxsize=None)
def _draft(level: int, index: int, seed: int = 2026):
    return _gen().make(item_rng(seed, NAME, level, index), level)


def _code(block: str) -> str:
    m = re.search(r"```python\n(.*?)```", block, re.S)
    assert m
    return m.group(1)


def _results(draft):
    entry = draft.grader["entry"]
    ref = compile_entry(_code(draft.reference), entry)
    wrong = compile_entry(_code(draft.wrong), entry)
    ref_ok, wrong_ok = [], []
    for t in draft.grader["tests"]:
        ref_ok.append(same(plain(eval(t["call"], {entry: ref})), t["expect"]))
        try:
            wrong_ok.append(same(plain(eval(t["call"], {entry: wrong})), t["expect"]))
        except Exception:
            wrong_ok.append(False)
    return ref_ok, wrong_ok


def test_registered_tiers_match_knob_table():
    assert _gen().levels == tuple(mod.LEVELS) == LEVELS


@pytest.mark.parametrize("level", LEVELS)
def test_build_record_selftest_in_sandbox(level):
    g = _gen()
    for i in range(5):
        rec = build_record(g, _draft(level, i), seed=2026, level=level, index=i)
        assert rec["id"].startswith(f"code_generation-{LEVEL_DIFFICULTY[level][0]}-")


@pytest.mark.parametrize("level", LEVELS)
def test_reference_agrees_with_expected_and_wrong_fails(level):
    for i in range(N):
        ref_ok, wrong_ok = _results(_draft(level, i))
        assert all(ref_ok), (level, i)
        assert not all(wrong_ok), (level, i)


@pytest.mark.parametrize("level", LEVELS)
def test_model_and_source_agree(level):
    kn = mod.LEVELS[level]
    for i in range(6):
        rng = item_rng(99, NAME, level, i)
        for cls in mod.DOMAINS:  # every domain at both tiers' settings, even if a tier does not draw it
            dom = cls(rng, level, kn, None)
            fn = compile_entry(dom.source(), dom.entry)
            for args in dom.boundary_args(rng, 1) + [dom.random_args(rng) for _ in range(25)]:
                assert same(plain(fn(*args)), plain(dom.run(args))), (cls.__name__, args)


def test_determinism():
    for level in LEVELS:
        assert _gen().make(item_rng(7, NAME, level, 4), level) == _gen().make(item_rng(7, NAME, level, 4), level)


def test_prompt_size_and_tokens():
    for level in LEVELS:
        for i in range(N):
            d = _draft(level, i)
            assert len(d.prompt) <= 24000
            assert d.max_tokens >= 4000
            assert "one python code block" in d.prompt
            for t in d.grader["tests"]:
                assert t["call"] not in d.prompt


def test_knobs_grow():
    a, b = mod.LEVELS[4], mod.LEVELS[5]
    assert len(b["frame_types"]) > len(a["frame_types"])
    assert b["frame_frag"] and not a["frame_frag"]
    assert a["ring_ext"] and a["hash_replicas"]  # tier 4 gets the extended ring buffer and replicas
    assert b["n_frames"][1] > a["n_frames"][1]
    assert b["max_tokens"] >= a["max_tokens"]


def test_domains_by_tier():
    """Tier 4: decoder, ring buffer and hashing; tier 5: the full decoder only (the most interacting rules)."""
    seen4 = {t for i in range(N) for t in _draft(4, i).tags if t.startswith("domain:")}
    seen5 = {t for i in range(N) for t in _draft(5, i).tags if t.startswith("domain:")}
    assert seen4 == {"domain:decode_stream", "domain:ring_run", "domain:ring_route"}
    assert seen5 == {"domain:decode_stream"}


def test_edge_items():
    n_edge = sum(_draft(lv, i).case_class == "edge" for lv in LEVELS for i in range(N))
    assert 6 <= n_edge <= 25
    for lv in LEVELS:
        for i in range(N):
            d = _draft(lv, i)
            if d.edge_kind == "boundary":
                assert "wrong:obo" in d.tags


# ---- independent byte-level checks of the reference model

def test_leb128_and_zigzag_known_values():
    assert mod.leb128(0) == b"\x00" and mod.leb128(127) == b"\x7f"
    assert mod.leb128(128) == b"\x80\x01" and mod.leb128(300) == b"\xac\x02"
    assert [mod.zigzag(v) for v in (0, -1, 1, -2, 2, -64, 63, 2**31 - 1, -2**31)] == \
        [0, 1, 2, 3, 4, 127, 126, 2**32 - 2, 2**32 - 1]


def test_fnv1a_known_vectors():
    """Published FNV-1a test vectors."""
    rng = item_rng(1, NAME, 4, 0)
    h32 = mod.HashRing(rng, 4, dict(mod.LEVELS[4], hash_bits=(32,)), None)
    assert h32.bits == 32
    assert h32.h("") == 0x811C9DC5 and h32.h("a") == 0xE40C292C and h32.h("foobar") == 0xBF9CF968
    h64 = mod.HashRing(rng, 5, dict(mod.LEVELS[5], hash_bits=(64,)), None)
    assert h64.h("") == 0xCBF29CE484222325 and h64.h("a") == 0xAF63DC4C8601EC8C and h64.h("foobar") == 0x85944171F73967E8


def test_fletcher16_known_vectors():
    """Fletcher-16 of "abcde" is 0xC8F0 and of "abcdef" is 0x2057 (s2 high byte, s1 low byte)."""
    rng = item_rng(1, NAME, 5, 0)
    dom = mod.Frames(rng, 5, mod.LEVELS[5], None)
    assert dom.check == "fletcher16"
    assert dom._cs(b"", b"abcde") == bytes([0xC8, 0xF0])
    assert dom._cs(b"", b"abcdef") == bytes([0x20, 0x57])


def test_frames_decode_a_hand_built_stream():
    """Build a stream with struct/manual bytes, independent of the generator's encoder."""
    rng = item_rng(3, NAME, 4, 0)
    dom = mod.Frames(rng, 4, dict(mod.LEVELS[4], frame_len_modes=("be16",), frame_checks=("sum8",)), None)
    t16 = dom.ids["u16"]
    payload = struct.pack(">HH" if dom.endian16 == "big" else "<HH", 1, 65535)
    frame = bytes([t16]) + struct.pack(">H", len(payload)) + payload + bytes([sum(payload) % 256])
    assert dom.run((frame.hex(),)) == [["u16", [1, 65535]]]
    assert dom.run((frame[:-1].hex(),)) == [["error", "truncated"]]
    bad = frame[:-1] + bytes([(frame[-1] + 1) % 256])
    assert dom.run(((bad + frame).hex(),)) == [["error", "checksum"], ["u16", [1, 65535]]]


def test_ring_indices_wrap():
    rng = item_rng(4, NAME, 4, 0)
    dom = mod.Ring(rng, 4, dict(mod.LEVELS[4], ring_ext=False), None)
    cap = 3
    ops = [["write", [1, 2, 3]], ["read", 2], ["write", [4, 5]], ["state"], ["read", 5], ["state"]]
    out = dom.run((cap, ops))
    assert out[3] == [2, 2, 3] and out[4] == [3, 4, 5] and out[5] == [2, 2, 0]
