"""Versioned config: a rules file, a policy file and pool tags (FR-10, FR-19).

The three YAML files are re-read when they change on disk, so the quality bar,
staleness limit, default model, confidence threshold and bypass switch can be
changed without a deploy. A file that fails validation is ignored and the last
good config stays in force, so a bad edit cannot take routing down.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Optional, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

logger = logging.getLogger(__name__)

AUTO = "auto"
UNKNOWN_CONTEXT_WINDOW = 2**31


class ConfigError(Exception):
    """The config files are missing or invalid."""


class _Strict(BaseModel):
    # Unknown keys are rejected so a typo in a policy file is caught, not ignored.
    model_config = ConfigDict(extra="forbid")


# --- pool tags ---------------------------------------------------------------

class ModelSpec(_Strict):
    name: str = Field(min_length=1)  # LiteLLM model name
    tags: list[str] = Field(default_factory=list)  # "local", "vision"
    context_window: int = Field(gt=0)

    def has_tag(self, tag: str) -> bool:
        return tag in self.tags

    @classmethod
    def unknown(cls, name: str) -> "ModelSpec":
        """A model named by the caller that is not in the pool: no tags, window unknown."""
        return cls(name=name, tags=[], context_window=UNKNOWN_CONTEXT_WINDOW)


class Pool(_Strict):
    version: Union[int, str]
    models: list[ModelSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_names(self) -> "Pool":
        names = [m.name for m in self.models]
        if len(names) != len(set(names)):
            raise ValueError("pool model names must be unique")
        if AUTO in names:
            raise ValueError(f"'{AUTO}' is reserved and cannot be a pool model name")
        return self


# --- hard rules --------------------------------------------------------------

class Rule(_Strict):
    id: str = Field(min_length=1)
    description: str = ""
    # When the rule applies to a request.
    when: Literal["always", "has_image", "private"]
    # What a model needs to stay eligible. Exactly one of the two.
    require_tag: Optional[str] = None
    require: Optional[Literal["fits_context"]] = None
    # True: the rule also holds on the paths that skip routing (an explicit model
    # name, the bypass switch) and on every fallback to the default model.
    always_enforced: bool = False

    @model_validator(mode="after")
    def _one_requirement(self) -> "Rule":
        if (self.require_tag is None) == (self.require is None):
            raise ValueError(f"rule {self.id!r}: set exactly one of require_tag or require")
        return self


class Rules(_Strict):
    version: Union[int, str]
    rules: list[Rule] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> "Rules":
        ids = [r.id for r in self.rules]
        if len(ids) != len(set(ids)):
            raise ValueError("rule ids must be unique")
        return self


# --- policy ------------------------------------------------------------------

class ScoreTableCfg(_Strict):
    # File path (JSON or CSV; relative paths resolve against the config dir) or
    # an http(s) URL that returns JSON.
    source: str
    refresh_seconds: float = Field(default=300, gt=0)


class ClassifierCfg(_Strict):
    enabled: bool = True
    # OpenAI-style base URL, e.g. http://localhost:11434/v1 for Ollama.
    # Empty means "call the model through the LiteLLM proxy".
    base_url: Optional[str] = None
    api_key_env: Optional[str] = None  # name of the env var holding the endpoint's key
    model: str = Field(min_length=1)
    # Through LiteLLM only: models tried in order when `model` fails (for example a
    # free-tier rate limit). They must be as local as `model`: private text is sent
    # to the classifier only when `local` is true.
    fallback_models: list[str] = Field(default_factory=list)
    # True only when the classifier runs on FloLabs-controlled hardware. Private
    # requests are never sent to a classifier that is not local (NFR-8).
    local: bool = False
    timeout_ms: int = Field(default=1000, gt=0)  # NFR-3
    max_output_tokens: int = Field(default=32, gt=0)
    token_limit_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    max_input_tokens: int = Field(default=2000, gt=0)
    history_turns: int = Field(default=3, ge=0)
    temperature: Optional[float] = 0.0
    # Appended to the rubric, e.g. "/no_think" to turn Qwen3 thinking off.
    system_suffix: str = ""
    # Extra request fields, e.g. {"chat_template_kwargs": {"enable_thinking": false}}.
    extra_body: dict[str, Any] = Field(default_factory=dict)
    # How many classifier calls may be in flight at once. Others wait their turn
    # inside timeout_ms, instead of piling onto a server that serves one at a time.
    max_concurrency: int = Field(default=1, ge=1)
    # Labels kept in memory, keyed by a hash of the classifier input. 0 turns it off.
    cache_size: int = Field(default=2048, ge=0)
    # Share of max_input_tokens given to a clipped copy of the first system
    # message, which often says what the task is. 0 leaves it out.
    system_context_tokens: int = Field(default=300, ge=0)
    # Ask for token log-probabilities and compute the chance the task is harder
    # than the easiest level, instead of trusting the stated confidence.
    use_logprobs: bool = False
    top_logprobs: int = Field(default=5, ge=1, le=20)
    # With log-probabilities: treated as harder when p_hard is at or above this.
    hard_threshold: float = Field(default=0.3, ge=0, le=1)
    # Put the difficulty decision rule in the rubric.
    difficulty_rule: bool = True
    # Let the classifier name a second plausible task type, and answer "other"
    # when nothing on the list fits.
    alt_task_type: bool = True
    allow_other: bool = True


class RouteLLMCfg(_Strict):
    enabled: bool = False
    checkpoint: str = "routellm/bert_gpt4_augmented"
    timeout_ms: int = Field(default=150, gt=0)


class JEVCfg(_Strict):
    enabled: bool = False
    # Pass-through path on the LiteLLM proxy.
    path: str = "/jev/v1/tier"
    timeout_ms: int = Field(default=300, gt=0)
    text_field: str = "input"
    tier_field: str = "tier"
    confidence_field: str = "confidence"


class SignalsCfg(_Strict):
    routellm: RouteLLMCfg = Field(default_factory=RouteLLMCfg)
    jev: JEVCfg = Field(default_factory=JEVCfg)


class PinningCfg(_Strict):
    ttl_hours: float = Field(default=24, gt=0)
    max_conversations: int = Field(default=50_000, gt=0)


class TokensCfg(_Strict):
    # Token counts are estimated, not tokenised. Each character class has its own
    # ratio, because tokenisers spend far more tokens per character on some
    # scripts than on English (see features.estimate_tokens).
    chars_per_token: float = Field(default=4.0, gt=0)        # Latin text, spaces, ASCII punctuation
    cjk_chars_per_token: float = Field(default=1.0, gt=0)    # CJK, kana, hangul, emoji and other symbols
    non_latin_chars_per_token: float = Field(default=2.0, gt=0)  # other letters: Arabic, Devanagari, Cyrillic...
    digit_chars_per_token: float = Field(default=1.0, gt=0)  # many tokenisers split numbers digit by digit
    per_message_overhead: int = Field(default=4, ge=0)
    image_tokens: int = Field(default=1000, ge=0)
    # File and audio parts carry no text to estimate: a conservative count per part.
    file_tokens: int = Field(default=4000, ge=0)
    audio_tokens: int = Field(default=2000, ge=0)
    # Output room reserved when the request sets no max_tokens.
    default_max_output_tokens: int = Field(default=1024, ge=0)


class ShadowCfg(_Strict):
    sample_rate: float = Field(default=0.0, ge=0, le=1)
    retention_days: float = Field(default=90, gt=0)
    max_response_chars: int = Field(default=20_000, gt=0)


class AlertsCfg(_Strict):
    fallback_window: int = Field(default=100, gt=0)
    fallback_min_requests: int = Field(default=20, gt=0)
    fallback_rate_threshold: float = Field(default=0.2, ge=0, le=1)
    repeat_after_seconds: float = Field(default=300, ge=0)


class LiteLLMCfg(_Strict):
    banned_versions: list[str] = Field(default_factory=lambda: ["1.82.7", "1.82.8"])  # NFR-6


class RequestsCfg(_Strict):
    # Reject malformed requests with a 400 before any classifier or model call.
    check: bool = True
    # Content part types a message may carry: the Chat Completions set.
    content_part_types: list[str] = Field(
        default_factory=lambda: ["text", "image_url", "input_audio", "file", "refusal"], min_length=1
    )


AltTaskRule = Literal["both", "primary"]
# How the lookup chooses among models that clear the bar: "cheapest" (then higher pass
# rate) or "best" (highest pass rate, then cheaper).
Pick = Literal["cheapest", "best"]


class ModeCfg(_Strict):
    """One routing mode: overrides of the routing knobs. Unset fields keep the base policy's value.

    Only knobs that trade answer quality against cost belong here. Hard rules,
    privacy, the task list, the classifier endpoint and everything else stay the
    same in every mode.
    """
    quality_bar: Optional[float] = Field(default=None, ge=0, le=1)
    # Replaces the base mapping as a whole ({} drops every per-task bar).
    quality_bar_overrides: Optional[dict[str, float]] = None
    min_items: Optional[int] = Field(default=None, ge=0)
    alt_task_rule: Optional[AltTaskRule] = None
    confidence_threshold: Optional[float] = Field(default=None, ge=0, le=1)
    hard_threshold: Optional[float] = Field(default=None, ge=0, le=1)  # classifier.hard_threshold
    app_label_difficulty: Optional[str] = None
    pick: Optional[Pick] = None

    @model_validator(mode="after")
    def _bars(self) -> "ModeCfg":
        for task, bar in (self.quality_bar_overrides or {}).items():
            if not 0 <= bar <= 1:
                raise ValueError(f"quality_bar_overrides[{task!r}] must be between 0 and 1")
        return self


class Policy(_Strict):
    version: Union[int, str]
    # The routing mode used when a request names none (metadata.mode), and the
    # modes a request may name. Each mode overrides some routing knobs; with no
    # `modes`, the only mode is `mode` itself and it changes nothing.
    mode: str = Field(default="balanced", min_length=1)
    modes: dict[str, ModeCfg] = Field(default_factory=dict)
    # Other names a request may use for a mode, e.g. {normal: balanced}.
    mode_aliases: dict[str, str] = Field(default_factory=dict)
    # Among models that clear the bar: "cheapest" or "best" (highest pass rate).
    pick: Pick = "cheapest"
    default_model: str = Field(min_length=1)
    bypass: bool = False  # FR-21
    quality_bar: float = Field(ge=0, le=1)
    quality_bar_overrides: dict[str, float] = Field(default_factory=dict)  # per task type
    staleness_days: float = Field(default=30, gt=0)
    # A score row measured on fewer items than this is not routable, like a stale
    # one: a thin benchmark passes weak models by luck. 0 turns the check off.
    min_items: int = Field(default=0, ge=0)
    # Longest fallback list sent to LiteLLM: runner-up, default model, then the
    # strongest other allowed models.
    max_fallbacks: int = Field(default=4, ge=0)
    # When the classifier names a second plausible task type: "both" picks the
    # cheapest model that passes the bar in both cells; "primary" ignores it.
    alt_task_rule: AltTaskRule = "both"
    # When the classifier answers "other" (no task type fits): "default_model"
    # sends the request to the default model; "all_tasks" picks the cheapest
    # model whose mean pass rate over every task at that difficulty meets the
    # mean bar, so a request nobody can place still costs what its difficulty needs.
    other_task_route: Literal["default_model", "all_tasks"] = "default_model"
    confidence_threshold: float = Field(ge=0, le=1)
    difficulties: list[str] = Field(default_factory=lambda: ["easy", "hard"], min_length=1)  # easiest first
    # Difficulty used when the app sends a task type but no difficulty.
    app_label_difficulty: str = "hard"
    task_types: dict[str, str] = Field(min_length=1)  # name -> one-line description
    require_metadata_app: bool = True
    score_table: ScoreTableCfg
    classifier: ClassifierCfg
    signals: SignalsCfg = Field(default_factory=SignalsCfg)
    pinning: PinningCfg = Field(default_factory=PinningCfg)
    tokens: TokensCfg = Field(default_factory=TokensCfg)
    shadow: ShadowCfg = Field(default_factory=ShadowCfg)
    alerts: AlertsCfg = Field(default_factory=AlertsCfg)
    litellm: LiteLLMCfg = Field(default_factory=LiteLLMCfg)
    requests: RequestsCfg = Field(default_factory=RequestsCfg)

    @model_validator(mode="after")
    def _consistent(self) -> "Policy":
        if len(self.difficulties) != len(set(self.difficulties)):
            raise ValueError("difficulties must be unique")
        if self.app_label_difficulty not in self.difficulties:
            raise ValueError("app_label_difficulty must be one of difficulties")
        for task, bar in self.quality_bar_overrides.items():
            if not 0 <= bar <= 1:
                raise ValueError(f"quality_bar_overrides[{task!r}] must be between 0 and 1")
        if self.modes and self.mode not in self.modes:
            raise ValueError(f"mode {self.mode!r} is not one of modes {sorted(self.modes)}")
        for alias, target in self.mode_aliases.items():
            if target not in self.mode_names:
                raise ValueError(f"mode_aliases[{alias!r}] names unknown mode {target!r}")
        for name, mode in self.modes.items():
            if mode.app_label_difficulty is not None and mode.app_label_difficulty not in self.difficulties:
                raise ValueError(f"modes[{name!r}].app_label_difficulty must be one of difficulties")
        return self

    @property
    def mode_names(self) -> list[str]:
        return list(self.modes) if self.modes else [self.mode]

    def for_mode(self, name: str) -> "Policy":
        """The effective policy for one mode: this policy with the mode's overrides applied."""
        if name not in self.mode_names:
            raise KeyError(name)
        mode = self.modes.get(name)
        changes = {"mode": name}
        if mode is not None:
            changes.update({
                key: value for key, value in mode.model_dump(exclude={"hard_threshold"}).items() if value is not None
            })
            if mode.hard_threshold is not None:
                changes["classifier"] = self.classifier.model_copy(update={"hard_threshold": mode.hard_threshold})
        return self.model_copy(update=changes)

    def quality_bar_for(self, task_type: str) -> float:
        return self.quality_bar_overrides.get(task_type, self.quality_bar)

    def harder(self, difficulty: str) -> str:
        """One level up, or the same level when already at the hardest (FR-15)."""
        index = self.difficulties.index(difficulty)
        return self.difficulties[min(index + 1, len(self.difficulties) - 1)]


# --- loading -----------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    rules: Rules
    policy: Policy
    pool: Pool
    config_dir: Path
    _modes: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def versions(self) -> dict[str, Any]:
        return {"rules": self.rules.version, "policy": self.policy.version, "pool": self.pool.version}

    def for_mode(self, name: str) -> "Config":
        """This config with the policy of one routing mode. Raises KeyError for an unknown mode."""
        if name == self.policy.mode and name not in self.policy.modes:
            return self
        cached = self._modes.get(name)
        if cached is None:
            cached = replace(self, policy=self.policy.for_mode(name), _modes={})
            self._modes[name] = cached
        return cached

    def model(self, name: str) -> Optional[ModelSpec]:
        for spec in self.pool.models:
            if spec.name == name:
                return spec
        return None


FILES = ("rules.yaml", "policy.yaml", "pool.yaml")


def _read_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"missing config file: {path}") from exc
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a YAML mapping")
    return data


def load_config(config_dir: Path, classifier_overrides: Optional[Mapping[str, Any]] = None) -> Config:
    """Read and validate the three files. `classifier_overrides` (from the environment,
    see Settings) replace fields of `policy.classifier` and are re-applied on every load."""
    config_dir = Path(config_dir)
    try:
        rules = Rules.model_validate(_read_yaml(config_dir / "rules.yaml"))
        policy = Policy.model_validate(_read_yaml(config_dir / "policy.yaml"))
        pool = Pool.model_validate(_read_yaml(config_dir / "pool.yaml"))
        if classifier_overrides:
            classifier = ClassifierCfg.model_validate({**policy.classifier.model_dump(), **classifier_overrides})
            policy = policy.model_copy(update={"classifier": classifier})
    except ValidationError as exc:
        raise ConfigError(f"invalid config in {config_dir}: {exc}") from exc
    if policy.default_model not in {m.name for m in pool.models}:
        raise ConfigError(f"default_model {policy.default_model!r} is not in pool.yaml")
    config = Config(rules=rules, policy=policy, pool=pool, config_dir=config_dir)
    for name in policy.mode_names:  # build every mode now, so a bad mode fails the load
        config.for_mode(name)
    return config


class ConfigStore:
    """Holds the current config and reloads it when a file changes."""

    def __init__(
        self,
        config_dir: Path,
        check_seconds: float = 2.0,
        on_error: Optional[Callable[[str], None]] = None,
        classifier_overrides: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.check_seconds = check_seconds
        self._on_error = on_error
        self._classifier_overrides = dict(classifier_overrides or {})
        self._config = load_config(self.config_dir, self._classifier_overrides)  # fail fast at startup
        self._stamp = self._read_stamp()
        self._next_check = time.monotonic() + check_seconds
        self.last_error: Optional[str] = None

    def _read_stamp(self) -> tuple:
        stamp = []
        for name in FILES:
            try:
                st = (self.config_dir / name).stat()
                stamp.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamp.append(None)
        return tuple(stamp)

    def get(self) -> Config:
        now = time.monotonic()
        if now >= self._next_check:
            self._next_check = now + self.check_seconds
            stamp = self._read_stamp()
            if stamp != self._stamp:
                self._stamp = stamp
                self.reload()
        return self._config

    def reload(self) -> bool:
        try:
            self._config = load_config(self.config_dir, self._classifier_overrides)
        except ConfigError as exc:
            self.last_error = str(exc)
            logger.error("config reload failed, keeping the last good config: %s", exc)
            if self._on_error:
                self._on_error(str(exc))
            return False
        self.last_error = None
        logger.info("config reloaded: %s", self._config.versions)
        return True
