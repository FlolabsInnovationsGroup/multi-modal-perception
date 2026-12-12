"""The routing decision: steps 3 to 6 of request handling in the SRS.

    hard rules -> pinned conversation -> task label -> policy lookup

A routing failure always falls back to the default model. Only a hard rule can
refuse a request.

Every decision that names a model also carries a fallback chain for LiteLLM:
the runner-up, then the default model, then the strongest other allowed
models, so an outage of one or two models is never a dead end. Every entry is
allowed by the hard rules for that request.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .classifier import OTHER, Classifier, ClassifierError
from .config import AUTO, Config, ModelSpec, Policy
from .features import RequestFeatures, clip_tokens, last_user_text
from .pins import PinStore
from .policy import OK, UNKNOWN_TASK, lookup, lookup_all_tasks, model_strength, strongest_first
from .rules import RuleOutcome, apply_rules
from .score_table import ScoreTable
from .signals import SignalRunner


@dataclass
class Decision:
    cause: str
    model: Optional[str] = None  # the model sent to LiteLLM; None when refused
    fallbacks: list[str] = field(default_factory=list)  # LiteLLM tries these in order
    runner_up: Optional[str] = None
    rule_hits: list[str] = field(default_factory=list)
    task_type: Optional[str] = None
    difficulty: Optional[str] = None
    confidence: Optional[float] = None
    label_source: Optional[str] = None  # "app" or "classifier"
    signals: dict[str, Any] = field(default_factory=dict)
    classifier: Optional[dict[str, Any]] = None  # how the classifier's label was reached
    details: list[str] = field(default_factory=list)
    forward_as_sent: bool = False
    # Named-model path only: the client's own model lists after the hard rules,
    # when they removed something. Each field is sent as given here, or dropped when empty.
    client_model_lists: Optional[dict[str, list]] = None
    blocked_by: Optional[str] = None
    refusal: Optional[str] = None  # error message when a hard rule refuses

    @property
    def refused(self) -> bool:
        return self.refusal is not None

    @property
    def detail(self) -> Optional[str]:
        return ",".join(self.details) if self.details else None


def _dedupe(models: list[Optional[str]], exclude: Optional[str]) -> list[str]:
    out: list[str] = []
    for model in models:
        if model and model != exclude and model not in out:
            out.append(model)
    return out


def fallback_chain(
    chosen: Optional[str], runner_up: Optional[str], names: list[str], policy: Policy, strength: dict[str, float]
) -> list[str]:
    """Runner-up, default model, then the strongest other allowed models, up to max_fallbacks.

    `names` is what the hard rules allow, so nothing outside it is ever added.
    Strength comes from the score table; a model with no trusted score is never
    a fallback, except the default model, which is the SRS's last resort.
    """
    default = policy.default_model if policy.default_model in names else None
    runner_up = runner_up if runner_up in names else None
    chain = _dedupe([runner_up, default, *strongest_first(names, strength)], chosen)
    return chain[:policy.max_fallbacks]


def _refuse(outcome: RuleOutcome, config: Config) -> Decision:
    rule = next((r for r in config.rules.rules if r.id == outcome.blocked_by), None)
    reason = f": {rule.description}" if rule and rule.description else ""
    return Decision(
        cause="rule_refused",
        rule_hits=outcome.rule_hits,
        blocked_by=outcome.blocked_by,
        refusal=f"No model may serve this request. Blocked by hard rule '{outcome.blocked_by}'{reason}",
    )


def _fall_back(
    decision: Decision, allowed: list[ModelSpec], policy: Policy, table: ScoreTable, *, strongest: bool = False
) -> Decision:
    """Send the request to the default model, with the full fallback chain behind it.

    If a hard rule forbids the default model for this request, another allowed
    model is used instead, so a rule is never broken by a fallback: the first in
    pool order, or with `strongest` (the bypass switch) the strongest by score.
    """
    names = [m.name for m in allowed]
    strength = model_strength(table, policy)
    if policy.default_model in names:
        decision.model = policy.default_model
    else:
        decision.model = (strongest_first(names, strength) or names)[0] if strongest else names[0]
        decision.details.append("default_model_blocked_by_rule")
    decision.fallbacks = fallback_chain(decision.model, None, names, policy, strength)
    return decision


def _screen_client_models(feats: RequestFeatures, config: Config) -> tuple[dict[str, list], int]:
    """Apply the always-enforced rules to every model the client named in its own fallback lists.

    An entry whose model cannot be read is treated as an unknown model, so a
    rule that needs a tag (privacy) removes it: the check fails closed.
    """
    kept: dict[str, list] = {}
    removed = 0
    for name, value in feats.client_model_lists.items():
        entries = value if isinstance(value, list) else [value]
        ok: list = []
        for entry in entries:
            model = entry if isinstance(entry, str) else entry.get("model") if isinstance(entry, dict) else None
            spec = (config.model(model) if isinstance(model, str) else None) or ModelSpec.unknown(
                model if isinstance(model, str) and model else "unnamed"
            )
            if apply_rules(config.rules.rules, [spec], feats, only_always_enforced=True).allowed:
                ok.append(entry)
            else:
                removed += 1
        kept[name] = ok
    return kept, removed


def emergency_decision(
    feats: RequestFeatures, config: Config, error: Exception, table: Optional[ScoreTable] = None
) -> Decision:
    """The decision used when routing itself raised: the default model (NFR-4).

    Rules marked always_enforced still hold. If even they cannot be evaluated, a
    private request is refused rather than risk sending it off local models.
    """
    try:
        outcome = apply_rules(config.rules.rules, config.pool.models, feats, only_always_enforced=True)
        if not outcome.allowed:
            return _refuse(outcome, config)
        decision = Decision(cause="routing_error", rule_hits=outcome.rule_hits, details=[type(error).__name__])
        return _fall_back(decision, outcome.allowed, config.policy, table or ScoreTable())
    except Exception:  # noqa: BLE001 - last line of defence
        if feats.private:
            return Decision(
                cause="rule_refused",
                refusal="No model may serve this request. Routing failed and the request is marked private.",
            )
        return Decision(cause="routing_error", model=config.policy.default_model, details=[type(error).__name__])


def is_unlisted_other(task_type: Optional[str], policy: Policy) -> bool:
    """The label says the request fits no task type on the policy's list."""
    return task_type == OTHER and OTHER not in policy.task_types


def route_labelled(
    decision: Decision, allowed: list[ModelSpec], policy: Policy, table: ScoreTable, *, alt_task_type: Optional[str] = None
) -> Decision:
    """Step 6 for a labelled decision, whatever the label's source.

    A label of "other" that is not on the task list follows other_task_route:
    `default_model` sends it to the default model with cause unknown_task;
    `all_tasks` uses the cheapest model whose mean pass rate over every task passes.
    """
    names = [m.name for m in allowed]
    if is_unlisted_other(decision.task_type, policy):
        if policy.other_task_route == "default_model":
            decision.cause = UNKNOWN_TASK
            return _fall_back(decision, allowed, policy, table)
        result = lookup_all_tasks(table, decision.difficulty, names, policy)
    else:
        result = lookup(table, decision.task_type, decision.difficulty, names, policy, alt_task_type=alt_task_type)
    if result.detail:
        decision.details.append(result.detail)
    if result.reason != OK:
        decision.cause = result.reason
        return _fall_back(decision, allowed, policy, table)
    decision.model = result.chosen
    decision.runner_up = result.runner_up
    decision.fallbacks = fallback_chain(result.chosen, result.runner_up, names, policy, model_strength(table, policy))
    return decision


def plan_for_label(
    config: Config, table: ScoreTable, task_type: str, difficulty: str, feats: Optional[RequestFeatures] = None
) -> Decision:
    """What decide() would do for an app-labelled request with no pin: rules, bypass, then step 6.

    With no request features the hard rules are not applied (every pool model is allowed).
    """
    policy, pool = config.policy, config.pool.models
    if feats is not None:
        outcome = apply_rules(config.rules.rules, pool, feats)
        if not outcome.allowed:
            return _refuse(outcome, config)
        allowed, hits = outcome.allowed, outcome.rule_hits
    else:
        allowed, hits = list(pool), []
    if policy.bypass:
        return _fall_back(Decision(cause="bypass", rule_hits=hits), allowed, policy, table, strongest=True)
    decision = Decision(
        cause="routed", rule_hits=hits, task_type=task_type, difficulty=difficulty, label_source="app"
    )
    return route_labelled(decision, allowed, policy, table)


class RoutingEngine:
    def __init__(self, pins: PinStore, classifier: Classifier, signals: SignalRunner) -> None:
        self.pins = pins
        self.classifier = classifier
        self.signals = signals

    async def decide(
        self,
        feats: RequestFeatures,
        messages: list,
        config: Config,
        table: ScoreTable,
        caller_key: Optional[str],
    ) -> Decision:
        policy, pool, rules = config.policy, config.pool.models, config.rules.rules

        # A named model skips routing and is forwarded as sent. Rules marked
        # always_enforced (privacy) still hold, for the named model and for every
        # model in the client's own fallback lists.
        if feats.model != AUTO:
            spec = config.model(feats.model) or ModelSpec.unknown(feats.model)
            outcome = apply_rules(rules, [spec], feats, only_always_enforced=True)
            if not outcome.allowed:
                return _refuse(outcome, config)
            decision = Decision(cause="explicit", model=feats.model, forward_as_sent=True, rule_hits=outcome.rule_hits)
            kept, removed = _screen_client_models(feats, config)
            if removed:
                decision.forward_as_sent = False
                decision.client_model_lists = kept
                decision.details.append("client_fallbacks_removed_by_rule")
            listed = kept.get("fallbacks", [])
            decision.fallbacks = [m for m in listed if isinstance(m, str)] if isinstance(listed, list) else []
            return decision

        # Bypass: all traffic to the default model (FR-21), but only where the
        # hard rules let it go. Otherwise the strongest model they allow.
        if policy.bypass:
            outcome = apply_rules(rules, pool, feats)
            if not outcome.allowed:
                return _refuse(outcome, config)
            decision = Decision(cause="bypass", rule_hits=outcome.rule_hits)
            return _fall_back(decision, outcome.allowed, policy, table, strongest=True)

        # Step 3: hard rules remove the models that may not serve this request.
        outcome = apply_rules(rules, pool, feats)
        if not outcome.allowed:
            return _refuse(outcome, config)
        allowed = outcome.allowed
        names = [m.name for m in allowed]
        decision = Decision(cause="routed", rule_hits=outcome.rule_hits)

        # Step 4: a pinned conversation reuses its model while that model is allowed.
        pin = None
        if feats.conversation_id:
            pin = self.pins.get(feats.app, feats.conversation_id, policy.pinning.ttl_hours)
        if pin is not None:
            if pin.model in names:
                decision.cause = "pinned"
                decision.model = pin.model
                decision.runner_up = pin.runner_up if pin.runner_up in names else None
                decision.fallbacks = fallback_chain(
                    pin.model, decision.runner_up, names, policy, model_strength(table, policy)
                )
                decision.task_type, decision.difficulty = pin.task_type, pin.difficulty
                return decision
            decision.details.append("pinned_model_blocked_by_rule")  # route again and re-pin

        # Step 5: the task label, from the app when it sent one, else the classifier.
        alt_task_type = None
        if feats.task_type:
            decision.label_source = "app"
            decision.task_type = feats.task_type
            decision.difficulty = feats.difficulty if feats.difficulty in policy.difficulties else policy.app_label_difficulty
        else:
            failure = await self._classify(decision, feats, messages, config, caller_key)
            if failure:
                decision.cause = "classifier_failed"
                decision.details.append(failure)
                return _fall_back(decision, allowed, policy, table)
            alt_task_type = (decision.classifier or {}).get("alt_task_type")

        # Step 6: the allowed model that passes the quality bar (cheapest, or with
        # pick "best" the highest pass rate), plus a runner-up.
        route_labelled(decision, allowed, policy, table, alt_task_type=alt_task_type)
        if decision.cause == "routed" and feats.conversation_id:
            self.pins.set(
                feats.app, feats.conversation_id, decision.model, decision.runner_up,
                decision.task_type, decision.difficulty, policy.pinning.max_conversations,
            )
        return decision

    async def label(
        self, feats: RequestFeatures, messages: list, config: Config, caller_key: Optional[str]
    ) -> tuple[Decision, Optional[str]]:
        """Label a request the way decide() does (classifier, low-confidence rule), choosing no model.

        Returns the labelled decision and a failure reason, or None.
        """
        decision = Decision(cause="routed")
        failure = await self._classify(decision, feats, messages, config, caller_key)
        return decision, failure

    async def _classify(
        self,
        decision: Decision,
        feats: RequestFeatures,
        messages: list,
        config: Config,
        caller_key: Optional[str],
    ) -> Optional[str]:
        """Label the request with the classifier. Returns a failure reason, or None."""
        policy = config.policy
        cfg = policy.classifier
        if not cfg.enabled:
            return "classifier_disabled"
        if feats.private and not cfg.local:
            return "classifier_not_local_for_private_request"  # NFR-8: private text stays local

        if policy.signals.routellm.enabled or policy.signals.jev.enabled:
            text = clip_tokens(last_user_text(messages), cfg.max_input_tokens, policy.tokens)
            decision.signals = await self.signals.collect(text, feats, config, caller_key)

        try:
            label = await self.classifier.classify(messages, decision.signals, config, caller_key)
        except ClassifierError as exc:
            return f"classifier_{exc.reason}"

        decision.label_source = "classifier"
        decision.task_type = label.task_type
        decision.difficulty = label.difficulty
        decision.confidence = label.confidence
        decision.classifier = label.record()
        if label.p_hard is not None and label.difficulty != label.raw_difficulty:
            decision.details.append("difficulty_set_by_logprobs")
        if label.confidence < policy.confidence_threshold:
            harder = policy.harder(label.difficulty)
            if harder != label.difficulty:
                decision.difficulty = harder
            decision.details.append("low_confidence_treated_as_harder")
        return None
