"""Hard rules: fixed checks that limit which models may serve a request.

Rules come from the versioned rules file and run before any model call (FR-10).
They remove models; they never pick one.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .config import ModelSpec, Rule
from .features import RequestFeatures


@dataclass(frozen=True)
class RuleOutcome:
    allowed: list[ModelSpec]  # in pool order
    rule_hits: list[str]  # rules that fired
    blocked_by: Optional[str]  # the rule that removed the last model, if none are left


def _applies(rule: Rule, feats: RequestFeatures) -> bool:
    if rule.when == "has_image":
        return feats.has_image
    if rule.when == "private":
        return feats.private
    return True


def _passes(rule: Rule, model: ModelSpec, feats: RequestFeatures) -> bool:
    if rule.require_tag is not None:
        return model.has_tag(rule.require_tag)
    # fits_context: input plus the output room the request asks for (FR-8).
    return feats.est_input_tokens + feats.max_output_tokens <= model.context_window


def apply_rules(
    rules: list[Rule],
    candidates: list[ModelSpec],
    feats: RequestFeatures,
    *,
    only_always_enforced: bool = False,
) -> RuleOutcome:
    """Filter candidates through the rules, in file order.

    A conditional rule "fires" when its condition matches the request. An
    unconditional rule fires only when it removes a model.
    """
    allowed = list(candidates)
    hits: list[str] = []
    blocked_by: Optional[str] = None
    for rule in rules:
        if only_always_enforced and not rule.always_enforced:
            continue
        if not _applies(rule, feats):
            continue
        kept = [m for m in allowed if _passes(rule, m, feats)]
        if rule.when != "always" or len(kept) != len(allowed):
            hits.append(rule.id)
        if allowed and not kept and blocked_by is None:
            blocked_by = rule.id
        allowed = kept
    return RuleOutcome(allowed=allowed, rule_hits=hits, blocked_by=blocked_by)
