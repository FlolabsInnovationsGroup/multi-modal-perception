"""Classifier fallback models: sent to LiteLLM, never to a direct endpoint."""
from __future__ import annotations


def test_fallback_models_are_sent_through_litellm(h):
    h.set_policy(classifier={"base_url": None, "fallback_models": ["cloud/backup-a", "cloud/backup-b"]})
    h.chat()
    body = h.upstream.classifier_calls[-1]["body"]
    assert body["fallbacks"] == ["cloud/backup-a", "cloud/backup-b"]
    assert body["num_retries"] == 0  # fail over at once, inside the classifier deadline


def test_fallback_models_are_not_sent_to_a_direct_endpoint(h):
    h.set_policy(classifier={"fallback_models": ["cloud/backup-a"]})  # harness classifier has a base_url
    h.chat()
    assert "fallbacks" not in h.upstream.classifier_calls[-1]["body"]
    assert "num_retries" not in h.upstream.classifier_calls[-1]["body"]


def test_no_fallbacks_by_default(h):
    h.set_policy(classifier={"base_url": None})
    h.chat()
    assert "fallbacks" not in h.upstream.classifier_calls[-1]["body"]
