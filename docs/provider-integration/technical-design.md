# Provider Integration Architecture and Technical Design

Revision 2.1, 2026-09-19. Status: implementation specification proposed for T1 review. Local decisions L1-L8 below are concrete review candidates, not approved code changes. Live mechanisms B1-B7 remain unresolved. This is a local module design, not a second deployment or a public API specification.

Read the [requirements](requirements.md) first. Sections below combine the former module contract, data flow, and backend contract so there is one technical reference. Use synthetic fakes for local work; do not invent a live service contract.

## Local module contract

Status: **Proposed; review in T1 before implementation**. Updated 2026-09-18.
This is implementation guidance outside the PRD, not a requirement to deploy a second service.

### Small module boundary

Use the existing FastAPI/Pydantic/Python conventions. Keep orchestration independent of provider SDK specifics. Begin with one real adapter under mocked transport and one fake; do not build a plugin marketplace, dynamic provider loader, or database catalog.

Proposed responsibilities:

| Component | Responsibility |
| --- | --- |
| Trusted-context boundary | Verify service caller/context through the agreed backend mechanism; fail closed when unavailable |
| CredentialReader | Resolve only the scoped, current permitted version; fake locally until B1-B4 are agreed |
| ProviderAdapter | Validate access, generate text, transcribe audio where supported, map errors, extract usage |
| Orchestrator | Enforce configuration, use one request-scoped secret/client, combine text/audio, close resources, return safe results |
| Route mapping | Preserve approved transport and existing fields; contains no key lookup policy or provider SDK logic |

Operation responsibilities (exact internal signatures are specified in L2 below):

- `validate_access(context, credential, model, operation) -> ValidationResult`
- `generate_text(context, credential, model, text) -> GenerationResult`
- `transcribe_audio(context, credential, model, audio) -> TranscriptionResult`
- `supported_operations() -> declared capabilities`

Do not pass credentials between network services through this abstraction by assumption. It describes internal request-local calls. Live credential access uses the separate backend contract.

### Data and errors

Secret-bearing types must exclude the key from serialization, repr, equality diagnostics, exceptions, and test reports. Safe result types contain actual result, request ID, provider/model, nullable usage, optional sanitized provider request ID, and outcome.

Proposed internal error categories:

| Code | Meaning | Handling |
| --- | --- | --- |
| INVALID_INPUT | Missing, malformed, oversized, or unsupported input | Reject before provider execution |
| ACCESS_DENIED | Untrusted caller or scope/provider/version mismatch | Fail before secret/provider access where possible |
| NOT_CONFIGURED | Missing provider configuration or credential | No fallback |
| CREDENTIAL_UNAVAILABLE | Disabled, deleted, pending-for-invocation, or unresolvable state | No fallback; do not disclose record existence to an untrusted caller |
| CREDENTIAL_REJECTED | Provider definitively rejects authentication | Do not retry as transient |
| CAPABILITY_DENIED | Model/operation not allowed for this credential | Distinguish from malformed key |
| UNSUPPORTED_OPERATION | Adapter does not implement provider/model/operation | No provider substitution |
| RATE_LIMITED / QUOTA_EXCEEDED | Provider usage restriction | Preserve distinction; no automatic source change |
| PROVIDER_TIMEOUT / PROVIDER_UNAVAILABLE | Upstream problem or inconclusive validation | Indeterminate validation, not "invalid key" |
| INTERNAL_ERROR | Unexpected local failure | Generic response, sanitized metadata only |

B6 approves HTTP statuses and exact wire shape; do not invent a public API from these internal codes. D-2 (2026-11-13) proposes a mapping in "Lead decisions D-1 to D-6" below; it awaits the backend owner's agreement.

### Validation design

Validate access only when the backend requests it; not a billable synthetic probe before every inference. Keep definitive rejection separate from an inconclusive check. An operation check establishes only the checked capability/model at that moment, not eternal key validity or all-model access.

L6 specifies the proposed OpenAI checks for T1 acceptance; T3 verifies the installed SDK and implements them with mocked transport. Later providers need their own reviewed checks. Each validation targets one capability, not both automatically. Backend/UI owners handle cost disclosure. No scheduler, persistence, activation, or hidden retries are added here.

### Execution safeguards

- Configuration restricts models/operations/destinations; the backend's authorized choice must match it.
- Reuse connections only if isolation is proven; never reuse a client retaining another request's key.
- No cross-request response cache, shared global key in the new path, or echo-on-error.
- If the first step of an audio+text pipeline fails, fail the operation; do not quietly return partial success.
- Capture usage per actual provider operation when available. Do not fabricate audio token counts or double-count generation.
- Close resources on success, failure, timeout, and cancellation. Do not claim cancellation undoes an upstream charge.
- Start with no automatic application-level retries. Review/disable SDK default retries where necessary. Any later retry policy requires an explicit bounded, duplicate-cost-aware decision.
- Enforce limits before unbounded reads/provider calls; test framework temporary-file behavior as well as application memory.
- Fake credentials/transports are injected only by tests/local approved harnesses, never selected by untrusted request fields.

### Implementation map

The L1 file map below is the proposed implementation layout. Keep new internal types separate from the existing public `schemas.py`. No dependency installation or public route change is authorized by this document.

## M1 implementation specification — review L1-L8 together

These decisions fill the multimodal-owned design. T1 records accept/amend/reject for each L ID in the review record. After acceptance, implement them in T2-T4; do not reopen settled choices without evidence of a conflict. They do not select a real backend schema or authenticate a real caller.

### L1 — Architecture and file ownership

```text
Existing public routes (unchanged/unconnected during M1)

Test harness / future approved backend bridge
    -> handler -> ContextVerifier -> VerifiedContext
               -> input/config checks and capacity gate
               -> CredentialReader.admit (exact scope/version/state)
               -> request-local ProviderSession
                    -> transcription when audio exists
                    -> generation
               -> safe result + operation usage -> caller

Separate validation handler
    -> same guard/admission (pending allowed only here)
    -> one synthetic capability probe -> version-bound validation result

Fakes live only in tests; the unconfigured runtime denies access.
```

| Proposed path | Responsibility / primary task |
| --- | --- |
| `services/provider_integration/__init__.py` | Public internal entry points; no I/O at import; does not import adapters or provider SDKs; core owner; T2 |
| `services/provider_integration/types.py` | Internal immutable request/result types, secret holder, enums; T2 |
| `services/provider_integration/ports.py` | ContextVerifier, CredentialReader, ProviderAdapter and ProviderSession protocols; T2 |
| `services/provider_integration/errors.py` | Safe failure codes/messages; T2 |
| `services/provider_integration/config.py` | Explicit immutable model/destination/limit configuration; T2 |
| `services/provider_integration/orchestrator.py` | Admission, ordering, deadlines, cleanup and safe result composition; T2 |
| `services/provider_integration/adapters/__init__.py` | Adapter package initialization; adapter owner; T3 |
| `services/provider_integration/adapters/openai.py` | Only OpenAI SDK-dependent behavior; T3 |
| `services/provider_integration/handler.py` | Internal input normalization and legacy-success projection; T4 |
| `services/provider_integration/wiring.py` | Explicit dependency injection; deny-all unconfigured verifier/reader; T4 |
| `tests/provider_integration/fakes.py` | Synthetic verifier, atomic in-memory reader, scripted provider and clock; T2 |
| `tests/provider_integration/test_*.py` | Dedicated offline tests listed in acceptance plan; T2-T4. Validation is split (C2, 2026-10-16): `test_validation.py` covers core/orchestration validation behavior (T2.3); `test_openai_validation.py` covers OpenAI probes and provider outcome mapping (T3.2) |

Only the adapter imports OpenAI. No import reads `OPENAI_API_KEY`, creates a client, loads dotenv, performs network I/O, or registers routes. Provider registry is a small explicit mapping injected at composition, not a discovery framework. Shared configuration and capacity counters contain no keys/content. Do not alter MiniCPM or build provider stubs for future brands.

### L2 — Exact internal contract

Use Python 3.11/3.12 standard-library dataclasses/enums/protocols and existing Pydantic conventions for safe boundaries. Reject unknown fields where parsing is used. These are in-process types, NOT a new public JSON API. No client can construct a trusted context merely by supplying these fields.

| Type | Fields and rules |
| --- | --- |
| `Binding` | `scope_id`, `credential_ref`, `credential_version`, `credential_source` (`customer` or `platform`), `provider`; exact equality, never case-fold opaque IDs |
| `VerifiedContext` | Binding plus `request_id`, `kind` (`invoke` or `validate`), `allowed_targets` (immutable pairs of operation/model), `expires_at` (UTC); only returned by the injected verifier after verification |
| `Target` | `operation` (`generate_text` or `transcribe_audio`), `model`; must exactly match both context and configured capabilities |
| `InvocationInput` | `text` string (empty allowed only with nonempty audio), `audio` optional in-memory bytes, `audio_format` required when audio exists (`wav`, `mp3`, `m4a`, `webm`, `mp4`, `mpeg`, `mpga`); caller filename discarded |
| `InvocationRequest` | Input plus generation Target and optional transcription Target; text-only forbids an unused transcription target; nonempty audio requires both targets |
| `ValidationRequest` | Exactly one Target, no customer text/audio; context kind must be validate |
| `CredentialLease` | Binding, `state`, request-local secret holder, permitted targets, opaque admission ID; async context-managed and never serializable |
| `UsageEntry` | `operation`, `model`, nullable nonnegative `input_tokens`, `output_tokens`, `total_tokens`, `audio_seconds`; optional sanitized `provider_request_id`; copy only provider-reported values, never calculate an invoice or sum unlike units |
| `InvocationResult` | `request_id`, `provider`, generation `model`, `file_type` (`text` or `audio`), `outcome` (`success` or `error`), nullable `result`, nullable `error_code`, `usage` tuple |
| `ValidationResult` | `request_id`, Binding (internal only), Target, UTC `checked_at`, `status` (`valid`, `rejected`, `indeterminate`), nullable `reason_code`, usage tuple; no provider response text |
| `BoundaryFailure` | Locally generated `request_id`, `outcome=error`, `result=null`, allowlisted `error_code`, empty usage; no reflection of unverified scope/provider/model values |

IDs/model names must be nonempty ASCII `[A-Za-z0-9._:-]`, at most 128 characters; generated local request IDs are UUIDs. This is a proposed internal representation, not a requirement that a backend change its identifiers: B2's bridge must use a reviewed opaque mapping if its format differs. Check context expiry before admission; the real authority, clock tolerance and replay mechanism are B3. Exact request targets must be included in the context; never trust an input field named `authorized`.

Success has a nonempty result and no error code; failure has null result and one allowlisted code. An empty/whitespace provider generation, refusal without usable content, or malformed response is `PROVIDER_RESPONSE_INVALID`, never a successful echo. A timeout of the overall operation is `OPERATION_TIMEOUT`; local saturation is `CAPACITY_EXCEEDED`. These three codes extend the earlier error table. No HTTP status is implied. Safe user messages come from a fixed code-to-message map; don't interpolate IDs, filenames, exception text or model output into errors.

Parsing or verifier failure returns BoundaryFailure (INVALID_INPUT or ACCESS_DENIED), without reflecting untrusted metadata. Once context and request are verified, invocation failures use InvocationResult; validation failures before a definitive provider access decision are indeterminate, including unavailable reader/state, capacity and local timeout. A reader outage is CREDENTIAL_UNAVAILABLE; a returned binding mismatch is ACCESS_DENIED. Only L6's definitive provider rejections produce validation status rejected. No-call results have empty usage; each attempted provider operation has an entry with null unreported quantities, retaining earlier completed-step usage. Malformed usage quantities become null rather than failing an otherwise valid content response; negative numbers are not accepted.

Internal signatures: verify, invoke, validate, process and session operations are async. `admit` and `open_session` are factories returning async context managers, used with `async with` (not awaited separately). Capability lookup, configuration validation and legacy_success are synchronous.

```text
ContextVerifier.verify(call_evidence, requested_binding, kind, targets) -> VerifiedContext
CredentialReader.admit(context, targets) -> async context manager yielding CredentialLease
ProviderAdapter.supported_operations() -> immutable configured operation/model pairs
ProviderAdapter.open_session(lease, config) -> async context manager yielding ProviderSession
ProviderSession.generate_text(target, text, remaining_seconds) -> text + UsageEntry
ProviderSession.transcribe_audio(target, audio, format, remaining_seconds) -> transcript + UsageEntry
ProviderSession.validate_access(target, remaining_seconds) -> ValidationResult data
Orchestrator.invoke(verified_context, request) -> InvocationResult
Orchestrator.validate(verified_context, request) -> ValidationResult
Handler.process(call_evidence, requested_binding, request) -> InvocationResult or BoundaryFailure
Handler.validate(call_evidence, requested_binding, request) -> ValidationResult or BoundaryFailure
legacy_success(result) -> PerceptionOutput (success only; errors cannot be projected)
```

Verifier/reader/session infrastructure failures become safe errors; cancellation is propagated after cleanup, not swallowed as a normal result. Sessions never activate/update/delete a credential. The secret holder has constant redacted repr/str, identity-based equality, and denies serialization/copy/pickle. Plaintext extraction is private to the adapter session. Avoid retaining raw SDK exceptions as causes or result fields; capture only allowlisted classifications then discard them. Drop a returned provider request ID if it fails the ID rule or contains the exact in-flight key. Reject any outgoing result containing the exact key as `INTERNAL_ERROR`; this is defense in depth, not a guarantee against every encoded disclosure.

#### T2.1 interface clarifications (2026-10-23)

These fill details that L2 left implicit. The lead approved them in the T2.1 edit plan on 2026-10-23. They are implemented in `services/provider_integration/` and are the shared-checkpoint contract for the adapter track; agree any change with both owners first (C1).

- **Session return types.**
  - `ProviderSession.generate_text` / `transcribe_audio` return `StepOutput(text, usage)`. Transcription text may be empty; the orchestrator applies L2/L4 to empty generation.
  - `validate_access` returns `ProbeOutcome(status, reason_code, usage)`. The orchestrator adds request ID, binding, target and `checked_at` to build `ValidationResult`.
- **Session failures.** A session raises `ProviderOperationError(code, usage)` for an attempted provider step, so the attempted step's usage is retained. Other ports raise `ProviderIntegrationError(code)`. Both expose only the fixed message for their code, and they hide chained exceptions (`__cause__`/`__context__` read as `None`). Still raise them `from None`.
- **Call evidence.** `call_evidence` is an opaque `object` that only the `ContextVerifier` interprets.
- **Enforced invariants**, derived from L2/L5/L6:
  - **Validation status vs reason.** `valid` has no reason. `rejected` requires `CREDENTIAL_REJECTED` or `CAPABILITY_DENIED`. `indeterminate` requires any other code.
  - **Boundary failures.** `BoundaryFailure` accepts only `INVALID_INPUT` / `ACCESS_DENIED` and a locally generated UUID.
  - **Content and secrets out of repr.** Text, audio, result and step text are excluded from `repr`.
  - **Exact enum instances.** Enum fields require enum instances, not raw strings, and opaque IDs are never case-folded.
  - **Fixed limits.** `LimitProfile` requires `max_retries == 0` and `follow_redirects is False`, and rejects deadlines that are inconsistent with each other.
  - **Data-only provider config.** `ProviderConfig` holds an `https` destination without credentials, query or fragment. It is data only; no provider values are built into the core.
  - **Plaintext access.** `SecretValue.reveal_for_session()` is the only plaintext accessor. Only a `ProviderSession` implementation may call it.

#### T2.3 orchestrator decisions (approved 2026-10-23)

Implemented in `services/provider_integration/orchestrator.py`.

**Order of operations**
1. Checks before any reader call:
   - context kind, expiry and targets → `ACCESS_DENIED`
   - provider or adapter missing → `NOT_CONFIGURED`
   - target not supported by the config and the adapter → `UNSUPPORTED_OPERATION`
   - text/audio over the byte limits → `INVALID_INPUT`
2. The shared non-queuing capacity gate → `CAPACITY_EXCEEDED`.
3. Admission.
4. Lease re-check → `ACCESS_DENIED` / `CREDENTIAL_UNAVAILABLE` / `CAPABILITY_DENIED`.
5. One session per request.
6. Transcription, then generation, or exactly one probe.
7. Bounded cleanup of session and lease, and capacity release, on every exit. Cancellation propagates after cleanup.

**Decisions D1-D5**
- **D1 (usage):** a `ProviderOperationError`, a per-step timeout or an unexpected exception is an attempted step and adds a usage entry (null quantities if unreported). A plain `ProviderIntegrationError` from a session adds none. Usage for the wrong operation/model is replaced with null usage, and request IDs containing the key are dropped.
- **D2 (timeout codes):** per-step timeout → `PROVIDER_TIMEOUT`; overall deadline → `OPERATION_TIMEOUT`; admission timeout or failure → `CREDENTIAL_UNAVAILABLE`; session open timeout → `PROVIDER_UNAVAILABLE`. Each step receives `min(call limit, remaining overall time)`.
- **D3 (cleanup failure):** a cleanup failure or timeout after a result keeps the result. The error is suppressed and never retained; capacity is released.
- **D4 (validation outcomes):** a probe raising `CREDENTIAL_REJECTED`/`CAPABILITY_DENIED` is `rejected`; any other failure is `indeterminate`. Local, pre-provider denials are never `rejected`: a local `CAPABILITY_DENIED` is reported as `indeterminate` with reason `ACCESS_DENIED`.
- **D5 (clocks):** deadlines use the event loop's monotonic clock. `started_at` (loop time at handler entry) lets T4.1 include verification in the budget. Context expiry and `checked_at` use the injected UTC clock.
- **Review fix F1 (2026-10-23).**
  - R1: D3's cleanup is now shielded and releases capacity only after the session and lease close, even if the caller is cancelled during cleanup.
  - R4: the injected clock is validated at construction; a bad reading during a request fails safe (`INTERNAL_ERROR` / `indeterminate`), and `checked_at` then uses the last good reading from the same clock.

**L4 composition**
- Matches the current `/process` code: the instruction is the stripped text, or `reply to the audio` when there is no text.
- The transcript is stripped (as `services/openai_service.py` does). Both present → `instruction + "\n\nAudio transcript:\n" + transcript`; empty transcript → the instruction alone.
- Size checks: the transcript is checked before stripping, the prompt after composition, and the output after stripping.


Invocation accepts only `active`. Validation accepts `active` or `pending`. `disabled`, `deleted`, `expired`, unknown state, absent record or mismatched binding always deny. A replacement is a separate version; the module never searches for another version.

The fake reader stores synthetic records indexed by scope/ref/version. Under one async lock it checks full binding, context expiry, targets, state and the active-version pointer, then records an admission and returns that exact snapshot. A test-only rotate/disable operation uses the same lock. A request admitted before a change may finish its entire audio+text pipeline; a later admission using an old version fails, rather than silently upgrading. Validation results retain the checked version even if replacement/deletion happens meanwhile. The simulated backend fixture discards stale results; multimodal does not implement backend persistence or activation.

The fake verifier uses explicit test registrations for evidence handles and returns prepared contexts; unknown or expired handles fail. This is a test double, not authentication. Fake keys use only `test-provider-key-...` values; fake transports capture call arguments in test memory, never dump them on assertion failure. Orchestrator checks lease binding/state/targets again to catch a broken reader. Test B4 timing with barriers/events, not sleep-based race guesses. One admission covers one invocation/validation; release on all exits.

**T2.2 reader denial-code mapping (approved with the T2.2 plan on 2026-10-23).** Implemented by `tests/provider_integration/fakes.py`; a real reader should conform:

| Situation | Code |
| --- | --- |
| Missing record or version, disabled, deleted, expired, pending for invoke, old version after rotation | `CREDENTIAL_UNAVAILABLE` (does not reveal whether a record exists) |
| Provider or source mismatch, target outside the context, expired or non-verified context | `ACCESS_DENIED` |
| Target not permitted for the credential | `CAPABILITY_DENIED` |
| Store outage | `CREDENTIAL_UNAVAILABLE` |

Fake lifecycle semantics:

- Invocation requires state `active` **and** the current active-version pointer.
- `rotate` activates a pending version and disables the previous active one.
- Every admission returns a new `SecretValue` (no caching).
- The simulated backend's `backend_accepts` refuses a validation result whose exact version is no longer pending/active or whose provider/source differ.

### L4 — Text/audio compatibility and content handling

Normalize submitted text with `.strip()`. Empty audio bytes count as no audio. Reject missing content before reader access. With audio and no text, use the existing instruction `reply to the audio`. Transcribe before generating; assemble `instruction + "\n\nAudio transcript:\n" + transcript` when both are nonempty. Preserve existing empty-transcript behavior: use the instruction alone (successful transcription with no speech is not an exception). Do not generate when transcription fails. Generation output is stripped; an empty output fails as specified in L2.

Successful legacy projection includes only `result`, generation `model`, and `file_type` (`audio` whenever nonempty audio was supplied). Provider/usage/correlation fields remain in the internal result for the later backend bridge; don't silently extend the existing public schema. Record per-step usage; if generation fails after successful transcription, return an error with the known transcription usage, not partial successful content. Transcript is never a separate response field.

M1 accepts bytes already supplied by a trusted local test harness, with no files persisted. Generate a safe upload filename such as `input.wav` from the validated format. Extension/MIME is not proof that audio is decodable; provider rejection becomes safe `INVALID_INPUT`. Do not add a media decoder dependency. Input size is checked before copying into streams. A live HTTP bridge must enforce size before multipart parsing/spooling and have memory-only bounded handling; closing/deleting a spool after use does not meet non-persistence. Existing FastAPI upload routes are NOT evidence this is solved. T4 documents this constraint without connecting the new module to those routes.

### L5 — Reviewable local operating profile

These are proposed conservative engineering limits for M1, not provider limits, service SLOs or approved production quotas. T1 accepts/amends them together; B5/B7 reconcile live budgets before T5/T6. Use immutable injected configuration, not user overrides. Reject missing/invalid configuration instead of inventing defaults in a request.

| Setting | Proposed value / action |
| --- | --- |
| Raw text input | 65,536 UTF-8 bytes maximum, checked before stripping; over limit -> INVALID_INPUT |
| Combined generated prompt / transcript | 131,072 UTF-8 bytes each maximum; over limit -> INVALID_INPUT; never truncate silently |
| Audio | 10,485,760 bytes maximum; formats L2; over limit -> INVALID_INPUT |
| Returned generation | 65,536 UTF-8 bytes maximum; larger -> PROVIDER_RESPONSE_INVALID |
| Total provider response body | 1,048,576 bytes per operation, counted while receiving before SDK deserialization; excess aborts safely |
| Overall invocation | 60 seconds from handler entry including verification/admission; OPERATION_TIMEOUT on expiry (D-3, implemented by T4.3 on 2026-11-13; was 90) |
| Overall validation | 20 seconds including verification/admission; indeterminate with OPERATION_TIMEOUT on expiry |
| Verify and admit | Each at most 5 seconds, also bounded by remaining overall deadline; denial/unavailability on failure |
| Provider calls | Generation at most 30 seconds, transcription at most 30 (was 60 before D-3), validation at most 15; always min with remaining overall deadline |
| Connections / cleanup | Connect at most 5 seconds; bounded cleanup at most 2 seconds, release capacity even on cleanup failure |
| Concurrency | Shared per-process gate of 8 invocations/validations total; no waiting queue; ninth -> CAPACITY_EXCEEDED before credential access |
| Retries / redirects | Zero application retries; SDK max_retries=0; redirects disabled; never retry an entire combined pipeline |
| Text generation settings | Existing first-slice defaults: max_tokens=256, temperature=0.4; existing fixed system prompt passed explicitly in configuration. Since 2026-12-31 the live routes take the limit from `OPENAI_MAX_TOKENS` (default 1024) |

Apply total deadline using a monotonic clock after initial context-expiry verification. No sleep-based tests of the full 90 seconds: inject clock/barriers and use small test-only deadlines. Eight is a local resource guard, not tenant fairness or a fleet-wide quota. Those remain B7. Byte limits do not prove model context-window compatibility; provider token-limit errors are safely mapped, with no truncation or model switch.

### L6 — First OpenAI adapter specification

Proposed first slice retains existing API families and model names: generation `gpt-4o-mini` through Chat Completions, transcription `gpt-4o-mini-transcribe` through audio transcriptions. These are explicit deployment configuration entries, not fallback values and not a guarantee every account has access. Support exactly these two targets initially; new models/providers require reviewed capability entries and tests. D-5 (2026-11-13): the backend chooses the model per request from its registry, and the service runs it only if it is also an approved target here; replacement models are added here before the provider shutdown dates.

Create one AsyncOpenAI session per lease, with the explicit key, fixed `https://api.openai.com/v1/` destination, no environment-key fallback, max_retries=0, explicit operation timeout and owned transport. Do not inherit arbitrary base URL, proxy, organization/project headers, custom auth headers or verbose SDK logging from the caller/environment. Use TLS verification and no redirects. B1/B3/B7 must review any real environment routing needs; fail configuration rather than override silently. The transport must enforce L5's response byte cap before buffering; use the already-installed HTTP transport's streaming boundary, with fake transport tests. If the installed SDK cannot satisfy this without a dependency change, stop for the specific change approval.

Generation sends the existing system prompt and composed user prompt, non-streaming, max_tokens=256, temperature=0.4 and store=false (amended by T8.3 on 2026-12-18: the limit is sent as `max_completion_tokens`, with `reasoning_effort` `none`; amended on 2026-12-31: the live routes take the limit from `OPENAI_MAX_TOKENS`, default 1024). Transcription sends the bounded memory stream with generated filename, selected model and response_format=json, non-streaming. No remote file upload API, background jobs, tools or conversation persistence are added. `store=false` is not a provider zero-retention promise. Current reference marks max_tokens deprecated; this slice retains the repository's parameter for compatibility with its existing model/API family. If the installed SDK/model cannot support the reviewed request, seek a compatibility decision rather than silently migrating it.

Validation uses exactly one selected capability, never both implicitly. Text probe: fixed `Reply with OK.`, max_tokens=8, temperature=0, store=false; a structurally valid nonempty text response proves access, not exact wording. Audio probe: one-second mono 16-kHz, 16-bit PCM silent WAV generated in memory with standard-library wave/io; a successful transcription object with a text string (including empty string) proves endpoint access. No customer media, prerecorded voice, downloaded fixture or local audio file. Validation sends only this fixture to the selected model; no list-models call is accepted as proof of operation access. Each validation can consume quota. Live approval and backend disclosure/rate controls remain B5.

**T3.2 implementation decisions (approved 2026-10-23).**

| Decision | Rule |
| --- | --- |
| B1 | Responses over `max_response_body_bytes` (raw bytes, counted while streaming, error bodies included, per request) → `PROVIDER_RESPONSE_INVALID` |
| B2 | `Accept-Encoding: identity` is forced, and any other `Content-Encoding` is refused before reading |
| B3 | A request outside the configured destination's scheme/host/port/path prefix is blocked before sending → `INTERNAL_ERROR` |
| B4 | Organization/project headers are removed at the transport, on top of A4 |
| B5 | The text probe has no system prompt; the audio probe uploads `input.wav` |
| B6 | Probe failures are returned as `ProbeOutcome`: `rejected` only for `CREDENTIAL_REJECTED` / `CAPABILITY_DENIED` |

The production inner transport is `httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0)`, because httpx's transport defaults to `trust_env=True` independently of the client. **Review fix F1 (R2, 2026-10-23):** guard outcomes travel on `GuardViolation.kind` and are recovered from the SDK exception's cause chain; the transport holds no per-request outcome state.

| Provider/transport evidence | Invocation code | Validation outcome |
| --- | --- | --- |
| 401 with allowlisted invalid_api_key code | CREDENTIAL_REJECTED | rejected |
| Other 401 (may include account/IP restrictions) | ACCESS_DENIED | indeterminate; do not call key invalid from status alone |
| 403 access denied (amended by A2, 2026-10-23) | ACCESS_DENIED | indeterminate; the current guide uses 403 for unsupported country/region, which is not a key or model rejection |
| 404 model_not_found for configured target | CAPABILITY_DENIED | rejected for target; existence and permission are not distinguished |
| 429 with quota/billing code listed below | QUOTA_EXCEEDED | indeterminate |
| Other 429 | RATE_LIMITED | indeterminate |
| Timeout | PROVIDER_TIMEOUT | indeterminate |
| Connection failure / 408 / 5xx | PROVIDER_UNAVAILABLE | indeterminate |
| 400/413/422 input failure | INVALID_INPUT | indeterminate (fixture/config problem, not invalid key) |
| Other status, redirect, malformed success | PROVIDER_RESPONSE_INVALID | indeterminate |

Unknown local exceptions are INTERNAL_ERROR. Never classify by searching raw exception messages. Read only status and bounded allowlisted provider code/type; never retain raw body. Quota/billing code allowlist: insufficient_quota, credit_balance_exhausted, organization_spend_limit_exceeded, project_spend_limit_exceeded, organization_usage_limit_exceeded; legacy type insufficient_quota also maps to QUOTA_EXCEEDED. Unknown 429 remains RATE_LIMITED without claiming a billing diagnosis. Null/missing usage is null, not zero; map Chat prompt/completion tokens to input/output and transcription's reported token/duration fields when present. Preserve each operation/model separately; no derived total across calls. Captured upstream request IDs must pass L2 filtering.

Official sources checked 2026-09-19 (documentation only; no API call): [GPT-4o mini](https://developers.openai.com/api/docs/models/gpt-4o-mini), [Chat Completions request fields](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create), [transcriptions](https://developers.openai.com/api/reference/python/resources/audio/subresources/transcriptions/methods/create), [Python SDK](https://developers.openai.com/api/reference/python), [error codes](https://developers.openai.com/api/docs/guides/error-codes). These support API family/fields, transcription JSON, configurable retries/timeouts, and error distinctions; local limits/probes are our proposals, not provider recommendations.

**Re-check on 2026-10-23 (T3.1, documentation only; no API call).** [Deprecations](https://developers.openai.com/api/docs/deprecations):

- GPT-4o mini (`gpt-4o-mini-2024-07-18`) shuts down **2027-01-14** (recommended replacement `gpt-6-luna`).
- `gpt-4o-mini-transcribe` shuts down **2027-02-26** (recommended `gpt-transcribe` or `gpt-live-transcribe`).
- The model page marks `gpt-4o-mini` Deprecated.

**T8.3 (2026-12-18):** the lead chose `gpt-6-luna` (with `reasoning_effort` `none` and `max_completion_tokens`) and `gpt-transcribe`; see the review record.

**A1:** M1 keeps these names as configuration values only. The adapter has no built-in model and nothing is silently migrated. Choosing replacement models is a lead decision before M2, with a fresh check. Replacements may need different request fields.

Other findings:

- Chat Completions still accepts `max_tokens` (marked deprecated in favour of `max_completion_tokens`), and `store`/`temperature` are unchanged.
- Transcriptions still accept `response_format=json` for `gpt-4o-mini-transcribe`.
- The [error-codes guide](https://developers.openai.com/api/docs/guides/error-codes) lists the 429 quota codes in the allowlist and adds `slow_down` (rate limit).
- The guide no longer prints the `invalid_api_key` code string. The conservative rule stays: only 401 + `invalid_api_key` is a rejection; any other 401 is indeterminate.
- The guide documents 403 for an unsupported country/region, hence **A2** below.

Important version boundary: requirements currently permit openai>=1,<2, while current online SDK documentation can describe later releases. T3 must record the installed Python/OpenAI/transport versions and inspect their actual public signatures/source read-only before coding. Do not copy a new transport package name from current docs or upgrade silently. If unavailable, request environment approval; mocked tests alone do not prove live account/model access. Recheck official model availability/deprecations before live enablement.

### L7 — Offline execution and wiring

Use standard-library unittest/IsolatedAsyncioTestCase and unittest.mock; use installed transport mocking only if present. Tests deny real socket/network creation and instantiate only explicit synthetic dependencies. No `.env` loading, real credential lookup, GPU tests, downloads or paid calls. Verify import with OPENAI_API_KEY unset in a subprocess whose environment omits secrets; do not print environment values. M1's example is an in-process test harness, not a runnable public demo server.

Unconfigured wiring has deny-all verifier/reader and no enabled provider; attempts fail before secret/provider access. No `mode=fake` request parameter or production env flag selects fakes. Test harness imports fakes from tests only. Legacy `services/openai_service.py`, `api/process.py`, `api/openAI.py` and `main.py` remain unchanged in M1, so existing risks remain explicitly documented and no claim of production protection is made. T5/T6 separately replace/wire the real path after B1-B7 approval and test that no legacy route bypasses it. Rollback disables BYOK; it never sends a BYOK request through the old singleton.

**T4.1 handler and wiring decisions (approved 2026-10-23).**

| Decision | Rule |
| --- | --- |
| C1 | `Handler.process`/`validate` take the requested binding and request as untrusted plain mappings with exact fields. Binding: `scope_id, credential_ref, credential_version, credential_source, provider`. Invoke: `text, audio, audio_format, generation_model, transcription_model`. Validate: `operation, model`. String fields must be exact `str`, and enum values must match exactly. Anything else → `BoundaryFailure(INVALID_INPUT)` before the verifier runs. Raw text/audio sizes are checked here, before stripping |
| C2 | Order: parse → verify bounded by `min(verify_timeout, remaining)` → defensive re-check (same binding, same kind, targets allowed) → orchestrator with `started_at` = handler entry. Any verifier denial, timeout, exception or mismatch → `BoundaryFailure(ACCESS_DENIED)`, with nothing reflected |
| C3 | Empty audio = no audio (`audio_format`/`transcription_model` ignored), matching `/process`. Audio settings without an `audio` field → `INVALID_INPUT` |
| C4 | `legacy_success` imports `schemas.PerceptionOutput` lazily and returns only `result`/`model`/`file_type`; anything but a success raises `TypeError` |
| C5 | The package `__init__` exports neither the handler nor wiring. `wiring.py` is the only core module that references adapters, and only lazily inside `build_handler` (tested) |
| C6 | `build_unconfigured()` (deny-all verifier/reader, no providers) and `build_handler(verifier, reader, providers, limits)` (OpenAI only; adapter limits from L5; never the test transport) are the only builders. No globals or environment reads |

### L8 — Review and handoff definition

M1 is complete only with an accepted L1-L8 record, all T2-T4 task evidence, the local TC cases passing, a runnable offline test command, reviewed changes, zero unresolved high/critical isolation or disclosure issues, and a backend handoff documenting B1-B7. Names of human reviewers/owners must be supplied by the team, not AI.

Handoff consists of this internal contract and version, the fake reader/verifier conformance tests, result/error examples, compatibility projection, limit profile, installed SDK versions, known legacy exposure/spooling risks, and local test evidence. B1-B7 then determine adapters at the boundary; do not redesign core behavior casually or label the live feature finished. The backend need not adopt our Python classes or identifier format on its wire API.

Synthetic example: test verifier admits scope `scope-A`, ref `credential-A`, version `v1`, source `customer`, provider `openai`, kind invoke, target generate_text/gpt-4o-mini. For text `Hello`, the scripted provider returns `Synthetic answer`; output is success with result `Synthetic answer`, model `gpt-4o-mini`, file_type text, empty/nullable usage as reported. Changing scope to `scope-B` must produce ACCESS_DENIED with null result, zero provider calls and no key in output. Validation of pending `v2` returns the same version without changing active `v1`. These examples contain no actual credentials or authorization tokens.

## Data flow and trust boundaries

Status: proposed technical flow for team review, 2026-09-18.
Replaces the earlier all-platform broker flow. No AWS topology is selected.

### Current code

Caller -> unauthenticated FastAPI route -> global OpenAI client/environment key -> provider.
Generation also uses a prompt-only response cache and echoes input on failure. Both routes return result/model/file_type and, since 2026-12-25, total_tokens; since 2026-12-30 also prompt_tokens and completion_tokens. This is a baseline to change, not a safe BYOK design.

### Target logical flow

```text
User -> FloBrain backend (user authentication, authorization, credential selection)
                    |
                    | authenticated service request + bound scope/reference + content
                    v
          Multimodal request boundary
                    |
                    +-> CredentialReader -> backend-managed protected storage/interface
                    |      exact permitted version/state; request-local secret
                    v
           Selected provider adapter -> approved provider endpoint
                    |
                    v
          result + safe metadata -> FloBrain backend -> User
```

The reader protocol and service authentication are unresolved B1-B3, not implied by the arrows. An internal function boundary does not require another deployed service. Backend-managed storage may contain an encrypted credential or a secure reference; no plaintext database design is authorized.

### Invocation order

1. Verify the backend caller/context; validate input limits and selected supported provider/model/operation.
2. Resolve the exact scoped credential/version through the approved reader. Verify returned ownership/provider/state against trusted context.
3. Apply the agreed admission/state consistency rule immediately before provider use; B4 must cover races, not only sequential checks.
4. Create request-local provider execution. Transcribe audio if requested, then generate the response with that authorized configuration.
5. Return actual result plus safe metadata/usage. On failure return a normalized error, not an echo or another key/provider.
6. Close clients/streams and release secret/content references on every exit path. Never cache across requests.

### Validation path

Backend selects a candidate version -> authenticated validation request -> scoped reader permits that pending version only for validation -> adapter checks specified capability with approved synthetic data -> version-bound validation result -> backend decides whether to activate.

Validation does not save keys, grant ownership, register users, activate replacements, or start a scheduler. No separate customer write-only credential route is created in this repository.

### Boundaries to verify

| Boundary | Owner/control | Evidence |
| --- | --- | --- |
| User -> backend | Backend user auth and authorization; not implemented here | Backend contract approval |
| Backend -> multimodal | Authenticated caller, fresh bound context, no bypass through old routes | TC-02, TC-14 |
| Multimodal -> credential source | Least-privilege exact lookup, protected retrieval, state/version consistency | TC-02, TC-05, TC-06, TC-13 |
| Adapter -> provider | Approved destination/configuration, bounded execution, request-scoped secret | TC-07, TC-09, TC-12 |
| Runtime -> diagnostics | Allowlisted metadata only; no raw bodies/headers/exceptions | TC-08, TC-11 |

Multimodal stores no credential values or interaction content. FloBrain owns lifecycle metadata and its retention policy; the platform owner owns logging retention and deployment. Provider-side data handling requires separate verification.

## Backend integration boundary

Status: **Proposed contract; live integration blocked**. Updated 2026-09-18.
Basis: PRD PI-02, PI-03, PI-05, PI-07, PI-08, PI-12.

Indra's review says multimodal reads and validates API keys from storage populated by FloBrain and uses them for provider calls. The storage schema, retrieval protocol, and service identity mechanism have not been supplied. This document specifies the information and guarantees needed; it does not assert an existing endpoint, table, cloud service, or plaintext database design.

### Ownership

FloBrain authenticates users, authorizes their requested operation, selects the permitted credential/source, stores protected keys, manages lifecycle state, and persists accepted validation results. Multimodal authenticates the calling service, validates request/context binding, reads only the permitted key version, checks provider access when asked, invokes the model, and returns safe results.

Multimodal must not expose key-management or key-readback APIs to end users. It must not implement user-role logic independently of FloBrain. A private network or a field saying "authorized" is not service authentication.

### Required logical inputs

These are conceptual names for review, **not a published HTTP schema**.

| Field / information | Required guarantee |
| --- | --- |
| request_id | Bounded correlation ID generated or validated by the service; no secrets embedded |
| authorization_context | Authenticated backend authority bound to scope, credential, provider, permitted operation, and freshness |
| ownership_scope | Opaque backend-defined customer/workspace scope; exact schema remains B2 |
| credential_reference + version | Exact backend-selected record/version; an identifier is not an authorization capability by itself |
| credential_source | Explicit customer-managed or platform-managed selection if both are supported; never inferred from failure |
| provider + model + operation | Approved supported configuration, including transcription model when needed |
| input | Validated text/audio for invocation; validation uses approved synthetic input only |
| operation_kind | Invocation or validation; validation of a pending version does not authorize model use for a customer request |

Do not accept endpoint overrides, arbitrary authentication headers, role claims, or a plaintext API-key field from a public processing caller.

### Credential reader boundary

For approved local work, define a replaceable `CredentialReader` interface with a synthetic fake. It accepts verified operation context and a credential reference; it returns the exact scoped version/state/provider and a secret-bearing request-local value or a safe error. Secret-bearing objects must not serialize or appear in repr/logging.

The live reader may require database access or a backend-mediated interface; B1 decides this from the actual FloBrain implementation. Do not invent SQL, connection strings, URLs, or decryption keys. Direct database access, if selected, must use least-privilege scoped reads and the backend-approved decryption mechanism. Never treat encrypted database contents as permission to decrypt any tenant's record.

The service verifies returned scope/provider/version/state against trusted context. The reader must not enumerate credentials or automatically select a previous or platform key. A failure returns a safe failure, not an empty value that triggers environment-key fallback.

### Validation and lifecycle coordination

1. Backend registers a candidate and requests validation of that exact version.
2. Multimodal performs the approved provider-specific access check, with no customer content.
3. It returns version-bound `valid`, `rejected`, or `indeterminate`, plus a safe reason, check time, operation/model, and provider request ID if safely available.
4. Backend persists the result and alone decides atomic activation. It must reject stale results for a changed/deleted candidate.
5. Failed candidate validation leaves active selection unchanged. Multimodal never performs activation, deletion, recovery, or provider-account revocation.
6. Runtime retrieves/rechecks current permitted state for each operation; no cross-request secret cache.

No automatic validation scheduler or queue is in this scope. The initial proposal is explicit backend-requested validation. Transient failure returns indeterminate; the backend can request another attempt under its rate/cost policy. A future scheduler needs its own requirements.

Disablement/rotation races require B4's agreed ordering point. Target behavior: operations admitted after disablement cannot acquire/use that credential. After replacement, the backend binds new requests to the new active version. A request still bound to the old version is denied at admission and is never silently upgraded to the new version (C3, 2026-10-16; consistent with L3 and TC-06). Already-admitted calls may finish. A naive "read status then use later" check cannot by itself guarantee this under races. Agree atomic admission/version checking or another tested coordination mechanism before live use.

### Outputs to FloBrain

Return a model result for invocation, or validation result for a validation operation, together with bounded request ID, provider/model, operation, safe outcome, and available usage. Provider usage is not the invoice. Missing usage is null/unavailable, not zero. Provider request IDs are optional, size-limited, and permitted only after adapter sanitization.

No secret, secret fragment, raw provider body on error, SDK object, authorization header, internal storage path, or decryption details may be returned. Success content is delivered to the caller transiently, not stored in this service.

### Decision register: backend owner and lead must complete

| ID | Question / required artifact | Blocking point | Status |
| --- | --- | --- | --- |
| B1 | Actual protected storage schema/interface; direct scoped DB read or backend-mediated retrieval; encryption/decryption and least-privilege access owner | Real credential-reader implementation | Reported built by backend 2026-11-15; verification pending joint tests |
| B2 | Source and schema of trusted scope/credential/provider binding; support for customer/platform sources; authorization policy ownership | Live request contract | Reported built 2026-11-15; `iss`/`aud` values and platform-key storage to confirm |
| B3 | Service authentication, request integrity, expiry/replay handling, network exposure, secret-free failure responses | Any externally reachable BYOK path | Reported built 2026-11-15; JWKS rotation overlap to fix; HTTPS and private network not yet owned |
| B4 | Lifecycle states, version identifiers, activation ownership, atomic admission/disable/rotation ordering, stale validation result handling | Live lifecycle correctness | Reported built 2026-11-15; activation of pending keys to confirm |
| B5 | When validation is requested; approved check per operation, rate/cost limits, timeout/retry budget, and result persistence | Live validation | Reported built 2026-11-15; stale-result rule to confirm |
| B6 | Existing consumers; exact route/transport and error status mapping; response compatibility, usage fields, migration and rollback | Exposed API changes / T5-T7; T4 uses reviewed local assumptions only | Agreed 2026-11-15 |
| B7 | Input/upload/concurrency limits; content-spooling and telemetry controls; approved metadata retention and support owner | Integration/release safety | Agreed 2026-11-15 except infrastructure items (O-9) |

For each decision record: owner, dated answer, reviewed specification link, approving people, and acceptance tests.

Backend contact for B1-B7: **Ofon (backend team lead), the only backend owner from 2026-11-13.** Indra Araujo, named on 2026-10-23, has left the company. Questions were drafted that day. A partial answer covering B1 and B2 question 6 was received on 2026-11-06, and answers to all of B1-B7 plus the model question on 2026-11-13 (see the review record). They describe the current state and agreed policies, not a built or specified interface, so all seven remain unresolved. On 2026-11-15 the backend answered the P-1 interface proposal and reported B-1 to B-7 built (review record); the register above reflects that, pending joint contract tests. No values, secrets, private dumps, or real customer payloads belong here.

### Lead decisions D-1 to D-6 (2026-11-13)

Decided by the lead (Mani). These are proposals to agree with the backend owner, not an agreed contract, and they do not unblock T5.

**D-1 Key sources.** Both `customer_managed` and `platform_managed` sources are in scope. The module already models both and never substitutes one for the other. Customer key submission, storage, ownership and lifecycle stay with the backend.

**D-2 Wire format for new endpoints.** Body `{"error_code": "...", "message": "...", "request_id": "..."}`. `error_code` is one of the module's allowlisted codes; `message` is a fixed safe sentence per code; nothing from the provider, the key or the caller's identifiers is echoed. Success responses keep `result`, `model` and `file_type`, and add `total_tokens`, `provider_request_id` and, since 2026-12-31, `prompt_tokens` and `completion_tokens`, which are null when the provider did not report them. Existing `/process` and `/openAI` keep their current format. Implemented as the pure mapping `http_contract.to_http` by T4.6 on 2026-11-13; no route uses it yet.

| `error_code` | HTTP status | Note |
| --- | --- | --- |
| `INVALID_INPUT`, `UNSUPPORTED_OPERATION` | 400 | Bad or unsupported input |
| `ACCESS_DENIED` (no or unreadable service token) | 401 | Same generic message as 403 |
| `ACCESS_DENIED` (any other denial), `CREDENTIAL_UNAVAILABLE`, `CREDENTIAL_REJECTED`, `CAPABILITY_DENIED` | 403 | No echoed IDs or record existence |
| `RATE_LIMITED`, `QUOTA_EXCEEDED`, `CAPACITY_EXCEEDED` | 429 | Code tells provider limit from local capacity |
| `NOT_CONFIGURED`, `PROVIDER_UNAVAILABLE` | 503 | |
| `PROVIDER_RESPONSE_INVALID` | 502 | Outside the backend's suggested list; proposed |
| `PROVIDER_TIMEOUT`, `OPERATION_TIMEOUT` | 504 | Outside the backend's suggested list; proposed |
| `INTERNAL_ERROR` | 500 | |

**D-3 Limits.** Overall invocation 60 seconds, equal to the backend's adapter timeout. Implemented by T4.3 on 2026-11-13: verify and admit 5 seconds each, generation and transcription calls 30 seconds each, all still capped by the remaining overall deadline. Validation stays 20 seconds.

**D-4 Endpoints.** Proposed `POST /invoke` (JSON, text generation) and `POST /transcribe` (multipart audio). `POST /synthesize` (text to audio bytes) is **deferred to future work** (lead, 2026-11-13) and is not part of this feature. No route is registered until service authentication (B3) exists. Speech synthesis: every model on OpenAI's speech endpoint (`tts-1`, `tts-1-hd`, `gpt-4o-mini-tts` and its snapshots) shuts down on 2027-01-06 (notice 2026-10-01). The recommended replacement, `gpt-realtime-2.1-mini`, works only through the Realtime API, not the speech endpoint (OpenAI text-to-speech guide and deprecations page, read 2026-11-13). Synthesis therefore needs its own design, and probably a dependency decision, before code. Draft design kept for future work: [speech synthesis design](speech-synthesis-design.md) (T3.3, 2026-11-13; decisions S-1 to S-7 not taken).

**D-5 Model choice.** The backend's `model_registry` chooses the model and the signed context names it. The service accepts it only if it is an approved target for that operation; otherwise `UNSUPPORTED_OPERATION` before the key is read, with no substitution (confirmed by T4.4 tests on 2026-11-13; no code change needed). Adding a replacement model is a reviewed configuration change on both sides.

**D-6 Owner.** Ofon is the only backend owner. No target dates have been given yet.

### Live connection as built (T5, 2026-11-18)

Local implementation of the P-1 contract as answered on 2026-11-15. Values the backend has not yet confirmed (C-3 `iss`/`aud`, C-4 resolve reply) are settings or strict parsing, never guesses.

**Settings (all required except `OPENAI_MAX_TOKENS`; otherwise the routes answer 503 `NOT_CONFIGURED` and never reach a key).**

| Variable | Meaning |
| --- | --- |
| `FLOBRAIN_BACKEND_URL` | Backend origin, `https://` only, no path |
| `MULTIMODAL_SERVICE_SECRET` | Shared service secret for the JWKS and resolve endpoints (interim, O-4); at least 32 characters |
| `CREDENTIAL_JWT_ISSUER`, `CREDENTIAL_JWT_AUDIENCE` | Exact `iss` and `aud` values (C-3) |
| `PROVIDER_APPROVED_TARGETS` | Approved models (D-5); since T8.3 (2026-12-18) `generate_text:gpt-6-luna,transcribe_audio:gpt-transcribe` |
| `OPENAI_MAX_TOKENS` | Optional. Longest answer in tokens, shared with the old routes. Default 1024 on these routes; allowed 1 to 16384, and any other value counts as not configured |

**Request flow.** The route takes exactly one `Authorization: Bearer` token, fully verifies it (ES256 only, issuer, audience, required claims, lifetime at most 90 s, skew 30 s) and checks that it is for this route's kind and not already used, before reading the body; at most 8 requests per process are in flight (429 `CAPACITY_EXCEEDED` beyond that); it then reads the body with a cap (JSON 512 KiB; multipart audio limit plus 256 KiB, parsed in memory). The handler verifies the token again and records its `jti` (per-process replay refusal), the orchestrator checks the approved targets, and the reader posts the token to `/internal/credentials/resolve` with the service secret. The reply must have exactly `binding`, `state`, `permitted_targets` and `key`, and its binding must equal the token's. In both, `credential_version` is a whole number from 1 (C-4, T5.6), kept internally as its decimal text; `scope_id` is a user UUID or `platform`. One provider operation runs; the key is discarded.

**Public keys.** JWKS is fetched from `/internal/jwks/` with the service secret, cached for 5 minutes, and re-fetched at most once every 10 seconds when an unknown `kid` appears. If a refresh fails, the last good keys stay usable for at most 10 minutes after the last successful fetch, then every token is refused. Only EC P-256 signing keys for ES256 are used; private key material, `use` other than `sig`, and documents with duplicate `kid`s are refused. Time claims must be finite numbers in order (`nbf` and `iat` before `exp`).

**Backend calls.** HTTPS to the configured host and the two agreed paths only, no redirects, no proxy, certificate or other environment settings (client and transport), identity encoding, 64 KiB reply cap, 4 s timeout, no retries. Reply bodies are never logged.

**Errors.** Missing, invalid or unverifiable token (including a JWKS outage): 401. Valid token that is reused or for another route: 403. Other denials, including a backend 401/403 or a binding mismatch: 403 `ACCESS_DENIED`. Backend 404/409/5xx, timeout or malformed reply: `CREDENTIAL_UNAVAILABLE` (403, same generic message). Bad bodies: 400 `INVALID_INPUT`. Validation results: 200 with `status`, `reason_code`, `checked_at`, `credential_version`, `provider_request_id`, `request_id`.

**Known limits.** Replay refusal here is per process; single use across workers and instances is enforced by the backend's resolve endpoint, confirmed on 2026-11-22 (C-8: `TokenReplayGuard` table with a unique `(jti, kind)` constraint shared by all backend instances). The route reads the binding from the token itself, so the handler's "requested equals verified" comparison is not a second, independent control.

**Route paths (T5.7, 2026-12-08).** The routes are served as `/provider/invoke`, `/provider/transcribe` and `/provider/validate`. They were `/invoke`, `/transcribe` and `/validate` until the speech feature on `main` (#24) took `POST /transcribe` for a route that uses the company OpenAI key. Request and response formats are unchanged. The backend's agreed paths (B6, C-5) need to change accordingly; pending Ofon's agreement.

**Coexistence with the short-term key check.** Branch `fix/service-key-guard` protects every other route with `MULTIMODAL_API_KEY`, including the speech routes, and skips exactly these three paths (T5-D4, T5-D5). Tests check that a skipped path is served only by `api/provider_routes.py` and that no two routes share a method and path.

### FloRouter `/v1/route/suggest` contract (T8, written 2026-12-19)

Written from FloRouter's code on `main` (`florouter/api/chat.py`, `florouter/suggest.py`), not from a separate specification. It is the interface the backend depends on under R-D1, so a change to any field below needs the backend owner and the lead to agree first (stability rule, lead, 2026-12-19).

**Request.** `POST /v1/route/suggest`, header `Authorization: Bearer <FloRouter app key>` (a FloRouter key, never a provider key). JSON body:

| Field | Required | Meaning |
| --- | --- | --- |
| `task_type` | Yes, for customer-key requests | One of `task_types` in `florouter/config/policy.yaml`, lower case. A value the score table does not know sends the pick to the default model |
| `difficulty` | No | One of `difficulties` (`easy`, `hard`); default `app_label_difficulty` (`hard`). Anything else: 400 `invalid_difficulty` |
| `mode` | No | A routing mode (`balanced` by default, `max`, ...). Unknown: 400 |
| `limit` | No | Positive integer: return only the first N suggestions. Otherwise 400 `invalid_limit` |
| `metadata.private` | No | When true, the hard rule `private_local_only` removes every model not tagged `local`. No pool model is `local` today, so every suggestion comes back `blocked` |
| `messages` | **Never, for customer-key requests** | With `messages` and no `task_type`, FloRouter sends the text to its classifier, a company-paid model (R-O2). With `task_type` present no model is called |

**Reply (200).** `mode`, `label_source` (`app` when `task_type` was sent), `confidence` (null), `task_type`, `difficulty`, `quality_bar`, `default_model`, `cause`, `pick`, `runner_up`, `note`, and `suggestions`: every pool model, each with `position`, `model` (LiteLLM name, for example `openai/gpt-6-luna`), `status` (`eligible`, `below_bar`, `thin`, `stale`, `not_scored` or `blocked`), `reason`, `pass_rate`, `n_items`, `cost_per_request_usd`, `latency_p50_ms`, `tested_at`, `tags` and `blocked_by`. Eligible models come first, in the order the router itself would pick them.

**Errors.** 401 `missing_api_key` / `invalid_api_key`; 400 `invalid_json`, `invalid_metadata` (`metadata` not an object), `missing_task_type`, `invalid_difficulty`, `invalid_limit` or `invalid_mode`; 503 `classifier_failed` only when `messages` were sent instead of `task_type`. Error bodies use OpenAI's `{"error": {...}}` shape.

**How the backend uses it (proposal for T8.2, not agreed).**

1. Send `task_type` and `difficulty`. No messages. Whether a request the user marked private may use their own OpenAI key at all is the backend owner's decision; FloRouter would block every model for it today.
2. Map each suggestion to this service's names: a name that starts with `openai/` becomes `<model>`; every other name is skipped, since this feature runs OpenAI keys only. Match the prefix, not the text anywhere: `groq/openai/gpt-oss-120b` is a Groq model.
3. Keep the first suggestion with status `eligible` whose model is in the credential's `permitted_targets` for `generate_text`.
4. If none is eligible (today `openai/gpt-6-luna` is `not_scored`), use the credential's approved default text model, `gpt-6-luna`. This choice is made before a token is issued and is logged, so it is not a silent switch.
5. Issue the token for exactly that one target and call `/provider/invoke`. If FloRouter is unreachable or answers with an error, do step 4; never send the request to a FloRouter chat route with a customer key.

**Checked offline.** `tests/provider_integration/test_florouter_flow.py` runs these five steps against the real FloRouter app and this service's `/provider/invoke` (synthetic keys and tokens, 2026-12-19).

**Not covered by suggest.** Hard rules that need the prompt (the context-window rule) cannot apply without messages; this service's own 64 KB limit still holds. FloRouter's chat route (`/v1/chat/completions`) forwards the client's `max_tokens` and no `reasoning_effort`, so a company-key request routed there to `openai/gpt-6-luna` would reason at OpenAI's default (`medium`), unlike this service (`none`).

### Handoff checklist

- [ ] Lead and backend owner agree B1-B7 and exact schemas/transport.
- [ ] Required permissions are scoped, reviewed, and separately approved before access.
- [ ] Denied/untrusted calls cannot reach the reader or provider.
- [ ] Cross-scope identifiers, stale authorization, and inactive versions are rejected.
- [ ] Pending validation cannot become normal invocation.
- [ ] Activation/disablement race tests cover the agreed consistency boundary.
- [ ] Logging, upload spooling, SDK failures, and backend outages do not expose secrets/content.
- [ ] Staging environment and any real-key use receive explicit approval.
