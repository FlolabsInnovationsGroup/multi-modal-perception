"""The client API: OpenAI Chat Completions on POST /v1/chat/completions.

The nine request-handling steps of the SRS run here: check the key, read the
routing fields, decide (hard rules, pin, label, lookup), forward to LiteLLM,
return the response unchanged, write one decision record.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
import uuid
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from ..config import AUTO, Config, Policy
from ..decision_log import new_record
from ..engine import Decision, emergency_decision
from ..suggest import rank_models
from ..features import MODEL_LIST_FIELDS, RequestFeatures, extract_features
from ..request_checks import check_request, check_suggest_request
from ..upstream import StreamSniffer, passthrough_headers, response_cost, served_model

router = APIRouter()
logger = logging.getLogger(__name__)


def openai_error(
    status: int,
    message: str,
    *,
    error_type: str = "invalid_request_error",
    code: Optional[str] = None,
    param: Optional[str] = None,
    headers: Optional[dict[str, str]] = None,
) -> JSONResponse:
    """An error in the shape OpenAI clients already know how to read."""
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": error_type, "param": param, "code": code}},
        headers=headers,
    )


def authenticate(request: Request) -> tuple[Optional[str], Optional[str], Optional[JSONResponse]]:
    """Check the caller's key (NFR-7). Returns (key, app, error)."""
    settings = request.app.state.florouter.settings
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    if settings.auth_disabled:
        return (token or None), None, None
    if scheme.lower() != "bearer" or not token:
        return None, None, openai_error(
            401, "Missing API key. Send 'Authorization: Bearer <app key>'.",
            error_type="authentication_error", code="missing_api_key",
        )
    app = settings.app_for_key(token)
    if app is None:
        return None, None, openai_error(
            401, "Invalid API key.", error_type="authentication_error", code="invalid_api_key",
        )
    return token, app, None


def resolve_mode(requested: Optional[str], policy: Policy) -> Optional[str]:
    """The mode a request runs in: the one it names (any case, or an alias), else the policy's. None if unknown."""
    if not requested:
        return policy.mode
    wanted = requested.lower()
    for alias, target in policy.mode_aliases.items():
        if alias.lower() == wanted:
            return target
    for name in policy.mode_names:
        if name.lower() == wanted:
            return name
    return None


def invalid_mode(policy: Policy) -> JSONResponse:
    return openai_error(
        400, f"Unknown routing mode. Valid modes: {', '.join([*policy.mode_names, *policy.mode_aliases])}.",
        code="invalid_mode", param="metadata.mode",
    )


def _usage_tokens(usage: Any) -> tuple[Optional[int], Optional[int]]:
    if not isinstance(usage, dict):
        return None, None
    return usage.get("prompt_tokens"), usage.get("completion_tokens")


def _complete_record(
    record: dict[str, Any],
    decision: Decision,
    *,
    status: int,
    upstream_headers: httpx.Headers,
    reported_model: Optional[str],
    usage: Any,
) -> None:
    """Fill in what is only known once LiteLLM has answered."""
    candidates = [decision.model, *decision.fallbacks]
    served = served_model(upstream_headers, reported_model, candidates) if status < 400 else None
    attempted = upstream_headers.get("x-litellm-attempted-fallbacks")
    if attempted is not None and attempted.isdigit() and int(attempted) > 0:
        fallback_used: Optional[bool] = True
    elif served is not None:
        fallback_used = served in candidates and served != decision.model
    else:
        fallback_used = None
    tokens_in, tokens_out = _usage_tokens(usage)
    record.update(
        status=status,
        served_model=served,
        fallback_used=fallback_used,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=response_cost(upstream_headers),
        litellm_call_id=upstream_headers.get("x-litellm-call-id"),
    )


def _response_headers(
    upstream_headers: httpx.Headers, decision: Decision, served: Optional[str], request_id: str
) -> dict[str, str]:
    headers = passthrough_headers(upstream_headers)
    headers["x-florouter-model"] = served or decision.model or ""
    headers["x-florouter-cause"] = decision.cause
    headers["x-florouter-request-id"] = request_id
    # The label behind the choice, so a client (the /ui page) can show why.
    for name, value in (("task-type", decision.task_type), ("difficulty", decision.difficulty)):
        if value:
            headers[f"x-florouter-{name}"] = value
    return headers


@router.get("/v1/models")
async def list_models(request: Request):
    """`auto` plus the routable pool, so OpenAI clients can list what to ask for."""
    _, _, error = authenticate(request)
    if error:
        return error
    config: Config = request.app.state.florouter.config_store.get()
    names = [AUTO] + [m.name for m in config.pool.models]
    return {"object": "list", "data": [{"id": n, "object": "model", "owned_by": "florouter"} for n in names]}


@router.post("/v1/route/suggest")
async def suggest_models(request: Request):
    """Every pool model in the order the router would select it in the requested mode, with the reason.

    Body: `task_type` (or `metadata.task_type`), optional `difficulty`, optional `mode` (or
    `metadata.mode`), optional `limit` (return only the first N), and optionally the request
    itself (`messages`, `metadata.private`, images) so hard rules apply to it. With messages
    and no task_type, the router's classifier labels the request as it would in chat; that
    is the only model call this endpoint makes. The answer names the mode and label used.
    """
    caller_key, _, error = authenticate(request)
    if error:
        return error
    state = request.app.state.florouter
    try:
        body = await request.json()
    except ValueError:
        return openai_error(400, "Request body is not valid JSON.", code="invalid_json")
    if not isinstance(body, dict):
        return openai_error(400, "Request body must be a JSON object.", code="invalid_json")
    config: Config = state.config_store.get()
    problem = check_suggest_request(body, config.policy.requests)
    if problem:
        return openai_error(400, problem.message, code=problem.code, param=problem.param)
    meta = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    requested_mode = body.get("mode") if body.get("mode") is not None else meta.get("mode")
    requested_mode = str(requested_mode).strip() if requested_mode is not None else None
    mode = resolve_mode(requested_mode, config.policy)
    if mode is None:
        return invalid_mode(config.policy)
    config = config.for_mode(mode)
    policy = config.policy
    limit = body.get("limit")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        return openai_error(400, "'limit' must be a positive integer.", code="invalid_limit", param="limit")
    feats = extract_features({**body, "model": AUTO}, policy.tokens)
    task = str(body.get("task_type") or meta.get("task_type") or "").strip().lower()
    label: dict[str, Any] = {"label_source": "app", "confidence": None}
    if task:
        difficulty = str(body.get("difficulty") or meta.get("difficulty") or policy.app_label_difficulty).strip().lower()
        if difficulty not in policy.difficulties:
            return openai_error(400, f"'difficulty' must be one of {policy.difficulties}.", code="invalid_difficulty")
    elif isinstance(body.get("messages"), list):
        # Label the prompt as chat would, so a UI can suggest models for typed text.
        labelled, failure = await state.engine.label(feats, body["messages"], config, caller_key)
        if failure:
            return openai_error(
                503, f"The classifier could not label this prompt ({failure}). Send 'task_type' instead.",
                error_type="upstream_error", code="classifier_failed",
            )
        task, difficulty = labelled.task_type, labelled.difficulty
        label = {"label_source": "classifier", "confidence": labelled.confidence}
    else:
        return openai_error(400, "'task_type' or 'messages' is required.", code="missing_task_type")
    ranked = rank_models(state.scores.table, config, task, difficulty, feats)
    if limit is not None:
        ranked["suggestions"] = ranked["suggestions"][:limit]
    return {"mode": mode, **label, **ranked}


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    state = request.app.state.florouter
    started = time.perf_counter()
    request_id = uuid.uuid4().hex

    # Step 2: check the caller's key and read the routing fields.
    caller_key, key_app, error = authenticate(request)
    if error:
        return error

    raw = await request.body()
    try:
        body = json.loads(raw)
    except ValueError:
        return openai_error(400, "Request body is not valid JSON.", code="invalid_json")
    if not isinstance(body, dict):
        return openai_error(400, "Request body must be a JSON object.", code="invalid_json")

    config: Config = state.config_store.get()
    policy = config.policy

    # A request no model can answer is refused here, before any classifier or model call,
    # and before the routing fields are read, so a malformed body is a 400, never a 500.
    problem = check_request(body, policy.requests)
    if problem:
        return openai_error(400, problem.message, code=problem.code, param=problem.param)

    feats: RequestFeatures = extract_features(body, policy.tokens)
    if not feats.model:
        return openai_error(400, "'model' is required: 'auto' to route, or a model name.", code="missing_model")

    app = feats.app
    if app and key_app and app != key_app:
        return openai_error(
            403, f"metadata.app is '{app}' but this key belongs to '{key_app}'.",
            error_type="permission_error", code="app_mismatch",
        )
    if app is None and not policy.require_metadata_app:
        app = key_app
    if app is None:
        return openai_error(400, "'metadata.app' is required: the calling app's name.", code="missing_app")
    # Pins and everything else keyed on the app use the resolved (authenticated) app.
    feats = dataclasses.replace(feats, app=app)

    # The routing mode: the base policy with that mode's overrides, for this request only.
    mode = resolve_mode(feats.mode, policy)
    if mode is None:
        return invalid_mode(policy)
    config = config.for_mode(mode)
    policy = config.policy

    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    record = new_record(request_id)
    record.update(
        app=app,
        conversation_id=feats.conversation_id,
        stream=feats.stream,
        private=feats.private,
        config_versions=config.versions,
        mode=mode,
    )

    # Steps 3 to 6. Any failure in here ends on the default model, never an error.
    try:
        decision = await state.engine.decide(feats, messages, config, state.scores.table, caller_key)
    except Exception as exc:  # noqa: BLE001 - routing must not fail a request (NFR-4)
        logger.exception("routing failed, using the default model")
        decision = emergency_decision(feats, config, exc, state.scores.table)

    routing_ms = round((time.perf_counter() - started) * 1000, 3)
    record.update(
        cause=decision.cause,
        detail=decision.detail,
        rule_hits=decision.rule_hits,
        task_type=decision.task_type,
        difficulty=decision.difficulty,
        confidence=decision.confidence,
        label_source=decision.label_source,
        signals=decision.signals,
        classifier=decision.classifier,
        chosen_model=decision.model,
        runner_up=decision.runner_up,
        routing_ms=routing_ms,
    )

    def total_ms() -> float:
        return round((time.perf_counter() - started) * 1000, 3)

    # A hard rule left no model: return an error that names the rule, call no model.
    if decision.refused:
        record.update(status=400, total_ms=total_ms())
        await state.decision_log.write(record)
        return openai_error(
            400, decision.refusal, code="hard_rule_refused",
            headers={"x-florouter-cause": decision.cause, "x-florouter-request-id": request_id},
        )

    # Step 7: forward to LiteLLM with the chosen model and its fallbacks.
    if decision.forward_as_sent:
        payload = raw
    else:
        outgoing = dict(body)
        outgoing["model"] = decision.model
        for name in MODEL_LIST_FIELDS:  # only models the hard rules allow may be fallbacks
            outgoing.pop(name, None)
        if decision.client_model_lists is not None:
            # A named model whose client-supplied fallbacks the rules cut down.
            outgoing.update({name: kept for name, kept in decision.client_model_lists.items() if kept})
        elif decision.fallbacks:
            outgoing["fallbacks"] = decision.fallbacks
        payload = json.dumps(outgoing).encode("utf-8")

    sampled = state.shadow.should_sample(feats.private, policy.shadow)

    async def finish(response_text: Optional[str]) -> None:
        """Step 9: write the one decision record for this request."""
        record["total_ms"] = total_ms()
        if decision.cause in {"routed", "pinned"}:
            state.alerts.observe_fallback(bool(record["fallback_used"]), policy.alerts)
        await state.decision_log.write(record)
        if sampled and record["status"] == 200:
            await state.shadow.store(record, messages, response_text)

    async def unreachable(exc: Exception) -> JSONResponse:
        timed_out = isinstance(exc, httpx.TimeoutException)
        record.update(status=504 if timed_out else 502, total_ms=total_ms())
        record["detail"] = ",".join(filter(None, [record["detail"], "litellm_unreachable"]))
        await state.decision_log.write(record)
        logger.error("LiteLLM proxy call failed: %s: %s", type(exc).__name__, exc)
        return openai_error(
            record["status"],
            "FloRouter could not get an answer from the LiteLLM proxy.",
            error_type="upstream_error",
            code="litellm_timeout" if timed_out else "litellm_unreachable",
            headers={"x-florouter-cause": decision.cause, "x-florouter-request-id": request_id},
        )

    # Step 8: LiteLLM calls the provider; the response goes back unchanged.
    if feats.stream:
        try:
            upstream = await state.upstream.open_stream(payload, caller_key, request_id)
        except httpx.HTTPError as exc:
            return await unreachable(exc)
        state.note_litellm_version(upstream.headers.get("x-litellm-version"))
        sniffer = StreamSniffer(capture_text=sampled, max_chars=policy.shadow.max_response_chars)
        early_served = (
            served_model(upstream.headers, None, [decision.model, *decision.fallbacks])
            if upstream.status_code < 400 else None
        )

        async def finish_stream() -> None:
            try:
                await upstream.aclose()
            finally:
                _complete_record(
                    record, decision, status=upstream.status_code, upstream_headers=upstream.headers,
                    reported_model=sniffer.model, usage=sniffer.usage,
                )
                await finish(sniffer.text)

        async def relay():
            clean = False
            try:
                async for chunk in upstream.aiter_raw():
                    sniffer.feed(chunk)
                    yield chunk
                clean = True
            finally:
                # The record is written by its own task, so a client that goes away (even
                # right after the last chunk) cannot cancel it: exactly one record either way.
                task = state.spawn(finish_stream())
                if clean:
                    await asyncio.shield(task)

        return StreamingResponse(
            relay(),
            status_code=upstream.status_code,
            headers=_response_headers(upstream.headers, decision, early_served, request_id),
            media_type=upstream.headers.get("content-type"),
        )

    try:
        upstream = await state.upstream.post(payload, caller_key, request_id)
    except httpx.HTTPError as exc:
        return await unreachable(exc)

    state.note_litellm_version(upstream.headers.get("x-litellm-version"))
    content = upstream.content
    reported_model: Optional[str] = None
    usage: Any = None
    response_text: Optional[str] = None
    try:
        parsed = json.loads(content)
        if isinstance(parsed, dict):
            reported_model = parsed.get("model") if isinstance(parsed.get("model"), str) else None
            usage = parsed.get("usage")
            if sampled:
                response_text = parsed["choices"][0]["message"].get("content")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        pass

    _complete_record(
        record, decision, status=upstream.status_code, upstream_headers=upstream.headers,
        reported_model=reported_model, usage=usage,
    )
    return Response(
        content=content,
        status_code=upstream.status_code,
        headers=_response_headers(upstream.headers, decision, record["served_model"], request_id),
        media_type=upstream.headers.get("content-type"),
        background=BackgroundTask(finish, response_text),
    )
