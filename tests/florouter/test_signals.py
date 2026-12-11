"""The optional signals' plumbing: RouteLLM loading, what gets scored, what the classifier is told."""
from __future__ import annotations

import pytest

from florouter import signals
from florouter.config import RouteLLMCfg
from florouter.features import last_user_text


def test_routellm_scorer_loads_once_and_fails_fast_while_loading(monkeypatch):
    loads = []

    def fake_load(checkpoint):
        loads.append(checkpoint)
        return lambda prompt: 0.25 if "easy" in prompt else 0.9

    monkeypatch.setattr(signals, "_load_bert_router", fake_load)
    scorer, cfg = signals.RouteLLMScorer(), RouteLLMCfg(enabled=True)
    assert scorer.loaded is False
    assert scorer.score("an easy one", cfg) == 0.25
    assert scorer.score("a brutal proof", cfg) == 0.9
    assert loads == [cfg.checkpoint] and scorer.loaded is True

    busy = signals.RouteLLMScorer()
    busy._lock.acquire()  # another thread is loading the model
    with pytest.raises(RuntimeError, match="still loading"):
        busy.score("anything", cfg)


def test_routellm_warm_never_raises(monkeypatch):
    def broken_load(checkpoint):
        raise OSError("checkpoint not downloaded")

    monkeypatch.setattr(signals, "_load_bert_router", broken_load)
    scorer = signals.RouteLLMScorer()
    scorer.warm(RouteLLMCfg(enabled=True))
    assert scorer.loaded is False


def test_last_user_text_takes_the_last_user_turn_and_clips_it():
    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": [{"type": "text", "text": "x" * 500}, {"type": "image_url", "image_url": {"url": "data:,"}}]},
    ]
    assert last_user_text(messages, 1000) == "x" * 500
    assert len(last_user_text(messages, 100)) == 100
    assert last_user_text([{"role": "system", "content": "s"}], 100) == ""


def test_signals_score_the_plain_last_user_turn(h, monkeypatch):
    seen = []
    monkeypatch.setattr(h.state.engine.signals.routellm, "score", lambda text, cfg: seen.append(text) or 0.4)
    h.set_policy(signals={"routellm": {"enabled": True}})
    h.chat(messages=[
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "an answer"},
        {"role": "user", "content": "the follow-up question"},
    ])
    assert seen == ["the follow-up question"]
    hint = h.upstream.classifier_calls[-1]["body"]["messages"][1]["content"]
    assert '"routellm_score": 0.4' in hint
    assert "Higher means a stronger model" in hint  # the classifier is told what the number means
    assert "jev:" not in hint  # only signals that answered are explained


def test_ready_reports_the_signals(h):
    assert h.client.get("/ready").json()["signals"] == {
        "routellm": {"enabled": False, "loaded": False},
        "jev": {"enabled": False},
    }
