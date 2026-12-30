# Provider Integration Review Record

Prepared 2026-09-18; local implementation-specification revision 2.1 added 2026-09-19; coordination corrections C1-C3 recorded 2026-10-16; T1 acceptance of L1-L8 recorded 2026-10-23. Status: **L1-L8 accepted by the lead (Mani); Indra's PRD acceptance and backend B1-B7 approval pending**. The previous Notion publication is not yet synchronized with revision 2.1.
Source: [Indra's Notion review](https://app.notion.com/p/flolabsrd/Requirements-for-Providers-Integration-Feature-3a7a1576955180b9b848e94c2e5f9d30).
Reviewed page text and its All discussions panel; substantive comments and edit entries were dated August 15 and September 6, 2026. The original review page and its comments were not edited or resolved. The later approved publication uses the separate V2 review page.

Repository comparison baseline: `211c1092551143b5b34412c1ec1604899450469d`.
Original PRD and plan are preserved in [archive](../archive/provider-integration-v1/README.md). The later approved consolidation removed the confirmed redundant research copy and retained the canonical research in the archive.

## Main comparison

The original PRD combined feature requirements, a full AWS platform design, authentication/tenancy, credential administration, UI, API/data schemas, tests, operations, and rollout. The Notion page still retained substantial old text, but review comments explicitly rejected much of that as either implementation detail or another team's responsibility. Therefore merely copying the edited body would leave contradictions.

Revision 2 begins with the problem and behavior requirements. It assigns multimodal the provider module, scoped key reading, access validation, and model interaction; separates backend/UI/platform ownership; and moves necessary technical detail into focused supporting documents. It does not assume that removing a paragraph removes the underlying security risk.

## Comment and edit resolution

Quoted anchors below identify the review location; feedback is otherwise paraphrased. Related mechanical edits are grouped, not treated as new requirements.

| # | Review anchor / feedback | Revision response |
| --- | --- | --- |
| R01 | Product/title and document-control table: this is a feature, independent of provider/implementation | Feature Requirements title; no production topology, provider order, scale, or compliance claim in PRD |
| R02 | Executive-summary Cognito and architecture bullets do not belong | Remove technology prescriptions; backend contract records missing mechanisms |
| R03 | Problem statement: multimodal only reads/validates backend-stored keys and interacts with models | PRD purpose and ownership table; scoped reader contract |
| R04 | Invite-only org/workspace goal belongs to FloBrain | Remove auth/tenancy build from plan and AGENTS |
| R05 | Modular provider goal and "later" wording mix requirements with planning | PI-01 provider-independent goal; provider sequence only in plan |
| R06 | Non-goal listing Anthropic/Gemini/Azure implementation timing belongs in plan | Provider rollout moved to plan; no automatic universal-provider claim |
| R07 | Users/authorization: no user differentiator in multimodal | Remove application role matrix; replace with team responsibility matrix; retain service caller/binding verification |
| R08 | Start with requirements after the problem; preceding material unnecessary | Short PRD opens with purpose, boundaries, and behavior; baseline moved to plan |
| R09 | Section 6.1 onboarding not our responsibility | FloBrain owns user onboarding/auth/authorization; no Cognito or invitation tasks |
| R10 | VAL-01 deleted; VAL-02 unclear; deleted-content comment rejects provider architecture as requirement | PI-03 describes validation outcome, not a fixed provider call; module contract explains illustrative checks |
| R11 | VAL-03 UI/validation-cost statement removed from requirements | No UI task; provider check cost reviewed in B5 and enablement checklist, not dismissed as cost-free |
| R12 | VAL-05: capability, safe result category, provider request ID unclear | Plain-language glossary and safe output contract define each |
| R13 | VAL-06 "schedule": are scheduler requirements available? | No scheduler is assumed; explicit validation returns indeterminate on transient failure; backend may request another attempt |
| R14 | Rotation wording changed to register a new API-key value; remove Secrets Manager-specific wording | PI-05 describes behavior; backend stores/activates, multimodal validates exact candidate version; B4 confirms consistency contract |
| R15 | DEL-04/05 deleted: no recovery work | Recovery excluded from multimodal scope and plan; no recovery service/job |
| R16 | DEL-06 deleted: RDS backup statement is not a feature requirement | Remove fixed backup/retention prescriptions; owners define actual policy |
| R17 | POL-02 deleted: workspace configuration is FloBrain work | Backend selects permitted provider/model/source; multimodal checks supported binding |
| R18 | POL-03 unclear | PI-02/04: selected model/operation must match authorized backend configuration, not arbitrary caller choice |
| R19 | POL-05 deleted; POL-06 deleted as implementation solution | Model seed and Azure sequencing not PRD requirements; provider details belong in task plans/configuration |
| R20 | Customer-managed vs platform-managed requests unclear | Glossary: customer's provider account versus platform's; backend explicitly chooses; no fallback |
| R21 | SRC-05 future fallback paragraph deleted | No future fallback roadmap requirement; retained explicit no-fallback outcome PI-06 |
| R22 | INV-01 deleted: exact endpoint is implementation, not requirement | No mandated workspace v1 URL; B6 agrees existing-caller compatibility before route changes |
| R23 | INV-02 authentication and INV-03 deletion: FloBrain authenticates users | Backend owns end-user auth/policy; multimodal still verifies service caller and credential binding, not a duplicate role system |
| R24 | "Write-only credential routes": which routes? | Originally add/replace key submission APIs, not readback. These are backend-owned; no such public route is assigned to multimodal |
| R25 | "shape": what shape? | Replace with explicit request fields, data types, required values, and size/format limits; logical fields in backend contract |
| R26 | "public application": what application? | Replace ambiguous term with FloBrain backend, multimodal service, or user interface according to responsibility |
| R27 | Section 7 UX: not our responsibility | Remove screen specifications; backend/frontend receive integration outcomes, not implementation assignments here |
| R28 | Sections 8 target architecture and 9 data model do not belong in requirements | Small data-flow/contract docs outside PRD; no invented production schema; old AWS design superseded |
| R29 | Sections 10 public API and 11 adapter contract do not belong in requirements | Separate backend and module contracts; exact public route/schema remains B6 |
| R30 | Sections 15 operations plan and 16 approval gates do not belong | Delivery plan outside PRD; approval gates in AGENTS; operations checklist separate |
| R31 | Section 17 test/acceptance plan does not belong | Separate test plan and traceability; PRD retains only required behavior |
| R32 | Section 19 rollout metrics and 21 deferred roadmap do not belong | Remove from PRD; no inherited numeric SLO commitment; plan/release checklist define later decisions |
| R33 | Mechanical edits: Product -> Feature; API key wording; validation/rotation headings | Consistent feature/API-key terminology; define credential and rotation once |

## Answers in everyday language

- Validation asks whether the selected key can perform the requested operation, not merely whether it looks like a key. A provider outage means "could not check", not "bad key".
- A capability is an operation such as text generation or audio transcription. Passing one operation's check does not prove access to all models.
- A tiny fixed prompt or non-sensitive audio fixture is an example of a possible access check. It is not customer content, and it is not mandatory for every provider; the provider engineer proposes the actual check.
- Safe categories make errors actionable without exposing the provider's raw error or key. Provider request IDs are optional support references, not credentials.
- Backend-authenticated configuration answers "which account, key, model, and operation are allowed?" Multimodal must still reject a swapped credential reference rather than blindly trusting IDs.

## Material conflicts and remaining decisions

The old PRD mandated Secrets Manager-only values and a separate private broker. The review describes backend-stored keys and a modular service. The user approved removing the old architecture as this team's prerequisite; this does **not** select plaintext database storage or an unrestricted read API. B1-B3 remain unresolved.

The page retains rotation/disablement wording alongside the broader "read and validate only" responsibility comment. Revision 2 makes a proposed division explicit: backend persists and activates, multimodal validates and respects current state. B4 and T1 must confirm it with the backend/lead.

The original retained operational/retention/SLO language is not assumed approved merely because it remained on the page. The shortened PRD removes those platform commitments; technical limits and release criteria require explicit team agreement.

## Acceptance of the revision

- Requesting user approved preparation of this package on 2026-09-18.
- Indra's acceptance of the rewritten PRD: pending.
- Backend approval of B1-B7: pending.
- The subsequent user approval authorizes documentation consolidation and publication under Notion V2. It does not authorize feature code, deployment, Git writes, or Discord posting.

## ADR-006 — Scope and backend ownership

Date: 2026-09-18.
Status: **Scope revision approved by the requesting user; detailed contracts proposed.**

### Evidence

Indra Araujo's Notion review (August 15 / September 6, 2026) assigns user authentication and backend storage responsibilities to FloBrain, limits multimodal to reading/validating API keys and model interaction, and asks for provider-independent feature requirements.

On 2026-09-18 the requesting user approved the proposed documentation-only revision and explicitly requested CODEX instead of CLAUDE. This records that approval, not a new approval from Indra or the backend team.

### Decision

- This repository delivers a modular provider-integration feature, not a full identity/tenancy/credential-management/cloud platform.
- FloBrain owns user authorization and protected credential lifecycle persistence; multimodal consumes an agreed scoped credential-access contract.
- Multimodal owns validation and provider interaction, safe errors/usage, request isolation, no secret leakage, and no silent fallback.
- Requirements stay in the short PRD. Contracts, tests, operations, and provider sequence live in separate documents.
- Retain AGENTS and use CODEX as the explicit coding handoff guide.
- Supersede ADR-001 through ADR-005 and the prior all-platform plan/design as authorities for this feature. Their useful security outcomes are restated in the current PRD rather than inherited implicitly.

### Not decided at the original scope decision

Actual storage, direct database versus mediated access, decryption, service authentication, exact wire schemas, lifecycle admission consistency, limits, and route migration. B1-B7 require joint approval. No plaintext database design is approved.

Revision 2.1 below now supplies proposed local limits and simulated admission semantics for M1. It does not resolve the corresponding live B decisions or alter this historical scope approval.

### Consequences

The team can review a small local module and then build/test with synthetic fakes without first building Cognito/RDS/ECS. Live integration remains blocked until its trust boundary is defined and verified.

Supersession does not remove a deployed security control: the prior target architecture was not implemented in this repository. It must not be used as permission to weaken real backend/platform controls.

## Consolidation decision and provenance

On 2026-09-18 the requesting user approved combining the current documentation into nine active feature documents, keeping five root guides, moving history into one archive, removing the confirmed redundant research copy, and publishing the current package to Notion V2. Requirements PI-01–PI-12, test cases TC-01–TC-14, and review responses R01–R33 retain their IDs. This is an organization/handoff change, not a new architecture approval.

Source checkpoint: `d73ab6779d5a6a267cd042e1208be9af80b2d932` on `Mani's_First_Multi_Model_Branch`. Consolidation changes are local until separately committed/pushed. The previous verification report at that commit describes the previous layout; its 32-file/68-link counts are historical, not current evidence.

### File migration map

| Previous document(s) | Canonical destination |
| --- | --- |
| docs/README | [Start here](README.md) |
| Legacy-named BYOK PRD | [Requirements](requirements.md) |
| PLAN + team responsibility matrix | [Delivery plan](delivery-plan.md) |
| Module contract + data flow + backend contract | [Technical design](technical-design.md) |
| Threat checklist + provider review + operations | [Security and operations](security-and-operations.md) |
| Test plan + traceability matrix | [Acceptance tests](acceptance-tests.md) |
| Indra resolution + ADR-006 + documentation verification | This review record |
| Implementation start prompt | [Codex start prompt](codex-start-prompt.md) |
| Discord announcement | [Team announcement](team-announcement.md) |
| Original PRD/plan, AWS design, ADR-001–005, research | [Historical archive](../archive/provider-integration-v1/README.md) |

Merged source files are removed rather than left as competing copies. Their previous content is recoverable at the source checkpoint. Historical document bodies are preserved except for relocated navigation links. The duplicate research body was identical after removing the canonical historical banner and normalizing line endings.

### Documentation verification

Local checks completed on 2026-09-18:

| Check | Actual result |
| --- | --- |
| File read-back | 24 of 24 consolidated files match intended content before this evidence entry |
| Package layout | Nine active feature documents, five root guides, ten historical files |
| Local Markdown links | 83 checked; zero broken |
| Fenced blocks | Zero unbalanced files |
| Stable IDs | 12 PI requirements, 14 TC cases, 33 R review responses retained |
| Historical preservation | All nine historical source bodies match after navigation-link/line-ending normalization |
| Stale active path scan | Only the intentional previous-index name in the migration table |
| Discord message bodies | 1,162 / 1,508 / 1,279 characters; each below 2,000 |
| Git whitespace | `git diff --check` exit 0 |
| Application/config/dependency changes | `git diff --name-only -- '*.py' '*.txt' '*.toml' '*.yaml' '*.yml' '*.json'` returned no files |
| Staged changes | `git diff --cached --name-only` returned no files |

Methods: read every output file and compare against the intended text; resolve every relative Markdown link with PowerShell Test-Path; count fenced blocks and stable ID rows; compare historical bodies ignoring relocated Markdown link targets. Git reported the existing global-ignore access warning and LF-to-CRLF notices; settings were not changed.

Feature tests remain not run; feature code is unchanged. The earlier Downloads folder was absent. No dependency installation, real provider call, Git write, deployment, or Discord posting was performed.

### Notion publication — 2026-09-19

The user explicitly approved replacing the ten temporary V2 child pages. All ten were moved to Notion Trash (recoverable); the parent V2 page, V1, original PRD review, Indra's comments, task properties, and sharing permissions were preserved.

The update connector rejected its documented page-ID parameter, and an initial browser paste duplicated text. The replacement uses complete native Notion pages created directly from the local Markdown. Tables are native tables; the full Codex prompt is a code block. This changes presentation/navigation, not requirement wording.

The first 13 published content pages were fetched back: five root guides, one history overview, and seven feature documents. There were no publication placeholders. All 12 PI requirement IDs and all 14 TC test IDs were present. The 5,079-character Codex prompt block matched the local source exactly; Notion changed only its code-language label from text to plain text. Content-line checks found no omissions after accounting for Notion's list/link rendering.

The Start Here page and this review record are published last so they can link the completed package. Notion is a review mirror; the repository remains authoritative. Relative source references not yet available as Notion links are shown as repository paths with navigation back to the V2 index. Historical bodies remain in the repository archive and V1 rather than being duplicated into the active review flow.

No feature code or live security test is implied by publication. T1 review remains pending; local implementation begins only after its task approval.

## Revision 2.1 — Multimodal implementation specification

Date: 2026-09-19. The user requested complete documentation for the multimodal team's independently buildable part and explicitly approved the proposed documentation-only update. Authority granted: edit local documentation, specify the design/tasks/tests, align handoff materials, and verify consistency. Not granted: implementation, installations, live credentials, Git writes or a new Notion publication. This is not Indra's acceptance of the new technical choices.

### What changed and why

The prior package described responsibilities and conceptual interfaces but deferred internal types, a concrete limit profile, probe methods and implementation-sized task cards. Revision 2.1 fills those local gaps in the existing nine documents, while keeping the PRD short. Architecture is prominent in the technical-design title and diagrams. B1-B7 remain genuine external integration decisions rather than fabricated production facts.

Trade-offs: retain existing OpenAI models/API family for the first slice; use standard-library testing and explicit dependency injection; choose a conservative local profile with no retries/redirects; leave existing public routes disconnected from the new module during M1. This reduces scope and permits independent local completion, but does not secure the legacy routes or prove live authorization. The response-size cap and SDK version preflight are explicit work, not assertions that existing tooling already meets them.

### T1 decision sheet — fill during review

Originally all statuses were proposed / pending. Accept or amend each row; record reviewer, date, accepted revision and conditions. Do not tick the whole table just because this documentation task was approved. Team names/contacts remain for the lead to assign.

| ID | Review decision | Status / evidence |
| --- | --- | --- |
| L1 | Component architecture, file map, module ownership; no new deployed broker | Accepted as written; Mani (lead); 2026-10-23 |
| L2 | Exact internal types, failure envelopes, operations and secret handling | Accepted as written; Mani (lead); 2026-10-23 |
| L3 | Fake verifier/reader, lifecycle state table and atomic admission tests | Accepted as written; Mani (lead); 2026-10-23 |
| L4 | Text/audio composition, legacy-success mapping and no-spooling live boundary | Accepted as written; Mani (lead); 2026-10-23 |
| L5 | Numerical local limit profile, deadlines, capacity, zero retries and bounded responses | Accepted as written; Mani (lead); 2026-10-23 |
| L6 | OpenAI-first models/API calls, probes, usage/error mapping and SDK preflight | Accepted as written; Mani (lead); 2026-10-23 |
| L7 | Offline test harness and deny-all default; no M1 public wiring | Accepted as written; Mani (lead); 2026-10-23 |
| L8 | M1 evidence/handoff definition and separation from live completion | Accepted as written; Mani (lead); 2026-10-23 |

Acceptance entry template: `L ID(s); reviewer; date; revision; accepted/amended/rejected; amendment/conditions; affected PI/TC IDs; evidence; task owner`. T1 exits only after the affected documents are reconciled with accepted amendments. Implementation begins with a separately approved T2.1 plan.

**T1 acceptance entry (recorded 2026-10-23):** L1-L8; reviewer Mani (lead), selected in a structured answer to the requesting AI session; 2026-10-23; revision 2.1 including coordination corrections C1-C3 (2026-10-16); **accepted as written, no amendments**; affected PI-01-PI-12, TC-01-TC-14 (local portions); evidence: this record and the delivery-plan approval row; task owners: core track (T2.1-T2.3, T4.1-T4.2) Mani; adapter track (T3.1-T3.2) the teammate on `Sumukhi_First_Multi_Model_Branch` (lead to record the name).

Conditions and open items recorded with this acceptance:

- **Python exception:** T2.1 tests may run on the installed Python 3.13.14 using the standard library only, with no installations. This is an approved deviation from the 3.11/3.12 convention. Results must be re-run on 3.11/3.12 before M1 sign-off.
- **Not decided in this entry:**
  - separate acceptance of the TC expectation tables (T1 checklist item 3);
  - a named backend/integration contact;
  - any B1-B7 answer.

  These remain open. They do not block T2.1, whose entry criterion is L1-L8 acceptance.

  **Update (2026-10-23):** Mani accepted the TC expectation tables and named Indra Araujo (backend team lead) as the backend/integration contact. The B1-B7 questions were drafted the same day for Mani to send; no answers have been received yet.
- **Not Indra's or the backend team's approval.** Indra's acceptance of the rewritten PRD and backend approval of B1-B7 remain pending.
- T2.1 still needs its own approved edit plan. No Git write, installation or real credential is authorized by this entry.

### Publication and sharing

Revision 2.1 is local and uncommitted. The Notion V2 page still shows the previous consolidated package. The revised Discord messages are drafts to send only after this revision is shared and its Notion publication verified. No historical file, original Indra comment, task property or Notion page was changed by this revision. Repository changes from the previous consolidation remain intact.

### Revision 2.1 verification

Checks executed on 2026-09-19 after drafting:

| Check | Result |
| --- | --- |
| Package structure | 24 Markdown documents total: nine active, five root, ten archive; no extra competing file |
| Relative Markdown links | 86 resolved with PowerShell Test-Path; zero broken |
| Markdown fences and trailing whitespace | Checked every document including untracked files; zero issues |
| Stable IDs | 12 PI requirements, 14 TC cases, 33 R feedback responses retained |
| Implementation specificity | Eight L decisions and seven T2.1-T4.2 cards; all proposed/pending, not marked passed |
| PRD length | 1,228 whitespace-delimited words; detailed implementation remains outside PRD |
| Discord draft bodies | 1,209 / 1,480 / 1,348 characters; all below 2,000 |
| Git whitespace | git diff --check reported no whitespace errors; explicit Markdown checks also cover untracked files |
| Application/dependency changes | git diff --name-only over Python, txt, toml, yaml, yml and json files returned none; repository file listing shows no new implementation/test files |
| Git staging | git diff --cached --name-only returned none |
| Provider facts | Opened current official API/SDK/model/error references; recorded SDK-major-version mismatch and preserved existing model/API family; no live calls |
| Consistency review | Corrected ambiguous validation failures, 401 and quota classification, async context-manager signatures, old deferred-probe wording, and publication status |

Only nine active feature documents and root README/CODEX were edited in this task. Existing consolidation deletions/relocations remain pre-existing changes; no additional files were deleted. The initial patch-validation failures made no changes and were corrected before applying the updates. Git continued to report the existing global-ignore permission warning and line-ending notices; no settings were changed.

Feature tests remain not run; there is no implementation in this task. No production security claim follows from these documentation checks. Notion, Discord, Git history, dependencies and credentials were unchanged.

## Coordination corrections C1-C3 — 2026-10-16

Source: the requesting user (core/integration owner) asked for these corrections and, on 2026-10-16, approved this bounded documentation-only update. Not granted: code, Git writes, installations, Notion republication or Discord posting. This is **not** T1 acceptance. The L1-L8 decision sheet above remains Pending, and these entries are not Indra's or the backend team's approval.

| ID | Decision recorded | Documents reconciled |
| --- | --- | --- |
| C1 | T3 may run alongside T2.2/T2.3 once T1 is accepted and a T2.1 checkpoint has been implemented, tested and reviewed. T2 and T3 must both pass review, and be combined, before T4. Shared-interface changes need agreement from both owners before either branch relies on them. T2/T4 evidence is recorded separately from T3 evidence. | Delivery plan (T3/T4 entry, T3.1/T4.1 cards, parallel-tracks section, file ownership), acceptance layers, Codex start prompt, Discord Message 2 draft |
| C2 | `test_validation.py` covers core/orchestration validation (T2.3). `test_openai_validation.py` covers adapter probes and provider outcomes (T3.2). Every earlier TC-04 assertion is kept in one of the two rows. TC-01 through TC-14 are unchanged as case IDs. | Delivery plan T2.3/T3.2 cards, acceptance TC-04 rows, technical-design L1 file map |
| C3 | After replacement, a request bound to the old credential version is denied at admission and never silently upgraded. This corrects backend-boundary wording that conflicted with L3 and TC-06. | Technical design backend boundary (lifecycle coordination) |

L1 file-map clarifications added in the same pass: an `adapters/__init__.py` row owned by the adapter track, and a note that the core package `__init__.py` does not import adapters or provider SDKs. Both restate L1's existing rule that only the adapter imports OpenAI; they add no new design.

Observed branch state, recorded as fact rather than acceptance: on 2026-10-16, without fetching, remote commit `df613b0` on `origin/Sumukhi_First_Multi_Model_Branch` contains a pre-checkpoint T3.1 adapter draft with temporary local types. It also adds a core-owned `services/provider_integration/__init__.py` that imports the adapter. The two owners must reconcile this before integration. No file on that branch was edited.

### C1-C3 verification

| Check | Result |
| --- | --- |
| Files edited | Five active feature documents (delivery plan, technical design, acceptance tests, Codex start prompt, team announcement) plus this record; no root guide, archive or code file |
| Relative Markdown links | 86 checked across 26 repository Markdown files; zero broken |
| Fences / trailing whitespace | Zero issues |
| Stable IDs | 12 PI, 14 TC, 33 R retained |
| Stale wording scan | No remaining "T2 passes"/"T3 passes" entry criteria or "use the new active version" wording; `test_validation.py` is referenced only as the core file |
| Discord draft bodies | 1,209 / 1,586 / 1,348 characters; all below 2,000 |
| Codex prompt block | 6,684 characters measured by script; the Notion copy now differs from the local prompt (Notion already showed an earlier revision) |
| Git | `git diff --check` exit 0; no Python/txt/toml/yaml/yml/json changes; nothing staged; no untracked files |

Feature tests remain not run, and no implementation exists on this branch. Git reported LF-to-CRLF notices only; no settings were changed.

## T2.1 interface clarifications — 2026-10-23

**Decision.** The lead (Mani) approved the T2.1 edit plan, including three interface details that L2 left implicit. They are recorded in the technical design under "T2.1 interface clarifications":
1. Session steps return `StepOutput` / `ProbeOutcome`.
2. Sessions raise `ProviderOperationError(code, usage)`.
3. `call_evidence` is opaque.

The design also lists the invariants the types now enforce, all derived from accepted L2/L5/L6.

**Effect.** These are the shared-checkpoint contract for the adapter track. The adapter owner has not yet reviewed them. They should be agreed before the T3 rework relies on them (C1); any change needs agreement from both owners.

**Not decided here.** T2.1 review acceptance, sharing the checkpoint (commit/push), Indra's acceptance and backend B1-B7 all remain pending. Implementation evidence is in the delivery plan and acceptance tests.

**Update (2026-10-23):** Mani accepted T2.1, and it was shared as commit `8227c8e` on `origin/Mani's_First_Multi_Model_Branch`.

## T2.2 reader denial-code mapping — 2026-10-23

**Decision.** The lead (Mani) approved the T2.2 plan, including how the fake credential reader maps denials to codes:

| Situation | Code |
| --- | --- |
| Missing or inactive record/version, pending for invoke, old version after rotation, store outage | `CREDENTIAL_UNAVAILABLE` |
| Provider or source mismatch, target outside the context, expired or unverified context | `ACCESS_DENIED` |
| Target not permitted for the credential | `CAPABILITY_DENIED` |

This is recorded in technical design L3.

**Effect.** It is the conformance expectation for a future real reader. It does not decide the live backend's own codes or behavior (B1/B4/B6).

**Update (2026-10-23):** Mani accepted T2.2 (uncommitted at the time of recording).

## T2.3 orchestrator decisions D1-D5 — 2026-10-23

**Decision.** The lead (Mani) approved the T2.3 plan with decisions D1-D5:

| Decision | Rule |
| --- | --- |
| D1 | Usage for attempted steps only |
| D2 | Timeout code mapping |
| D3 | A cleanup failure keeps the result |
| D4 | Only provider-raised `CREDENTIAL_REJECTED`/`CAPABILITY_DENIED` are `rejected`; local denials are `indeterminate` |
| D5 | Loop-monotonic deadlines plus an injected UTC clock |

The exact rules, including the L4 transcript stripping that matches existing code, are recorded under "T2.3 orchestrator decisions" in the technical design.

**Effect.** The orchestrator consumes the T2.1 interface unchanged. The adapter owner should confirm D1/D4 (how a session reports failures and usage) before the T3 rework.

**Update (2026-10-23):** Mani accepted T2.3. The core track T2 is complete locally; T4 waits for T3.

## T3 takeover — 2026-10-23

**Decision.** The lead (Mani) took over T3.1-T3.2 on 2026-10-23 because the adapter owner is unavailable.

**What it means**
- **Her work is reused with credit.** The draft `f7fde62` on `origin/Sumukhi_First_Multi_Model_Branch` will be brought in by a separately approved cherry-pick that keeps her authorship.
- **Her branch is untouched.**
- **The plan still holds.** The shared plan and the adapter-track guardrails stay in force; only the owner changes. T3 and T4 are completed on `Mani's_First_Multi_Model_Branch`.

**Consequence.** There is no independent reviewer for the remaining work. This is a recorded risk, especially for the credential-handling adapter. Mitigations and the M1 review condition are in the delivery plan (Parallel tracks section).

**Not decided here.**
- Environment setup (install approval).
- The cherry-pick (Git approval).
- The T3.1 and T3.2 plans.

## T3.1 decisions A1-A6 — 2026-10-23

**Decision.** The lead (Mani) approved the T3.1 plan with:

| Decision | Rule |
| --- | --- |
| A1 | Keep `gpt-4o-mini` / `gpt-4o-mini-transcribe` as configuration only for M1. Record the upstream shutdowns (2027-01-14 / 2027-02-26). Model replacement is a pre-M2 lead decision |
| A2 | **Amends accepted L6:** HTTP 403 maps to `ACCESS_DENIED` (validation: indeterminate) instead of `CAPABILITY_DENIED` / rejected, because the current guide uses 403 for unsupported regions |
| A3 | Opening a session fails closed with `NOT_CONFIGURED` while openai/httpx/httpcore DEBUG logging is enabled |
| A4 | Environment-derived organization/project are cleared after client construction; tests check the headers are absent |
| A5 | The adapter's `transport` parameter is a test-only seam; wiring never sets it (T4.1 to test) |
| A6 | `validate_access` stays `UNSUPPORTED_OPERATION` until T3.2 |

Evidence is in the delivery plan and acceptance tests (T3.1).

**Update (2026-10-23):** Mani accepted T3.1 (no independent reviewer). The T3.2 plan is still to be approved.

## T3.2 decisions B1-B6 — 2026-10-23

**Decision.** The lead (Mani) approved the T3.2 plan with B1-B6:

| Decision | Rule |
| --- | --- |
| B1 | An oversized response → `PROVIDER_RESPONSE_INVALID` |
| B2 | Identity encoding forced; compressed responses refused |
| B3 | A request to an unapproved destination is blocked → `INTERNAL_ERROR` |
| B4 | Organization/project headers removed at the transport |
| B5 | Probe request contents (no system prompt; `input.wav`) |
| B6 | Probe failures returned as `ProbeOutcome` |

The rules are recorded in technical design L6 and the evidence in the delivery plan and acceptance tests (T3.2).

**Update (2026-10-23):** Mani accepted T3.2 (no independent reviewer), so T3 is complete. Under the T3 takeover note, T2 and T3 are now combined on one branch; T4.1 needs its own approved plan.

## T4.1 decisions C1-C6 — 2026-10-23

**Decision.** The lead (Mani) approved the T4.1 plan with:

| Decision | Rule |
| --- | --- |
| C1 | Untrusted mapping inputs with exact field allowlists |
| C2 | Parse → bounded verify → defensive re-check → orchestrator, with the deadline counted from handler entry |
| C3 | Empty audio means no audio |
| C4 | Lazy legacy projection limited to `result`/`model`/`file_type` |
| C5 | Handler and wiring are not exported; wiring is the only (lazy) adapter importer |
| C6 | Only the deny-all and explicit builders exist |

The exact rules are in technical design L7. One accepted T2.1 test scan was narrowed so that `wiring.py` may reference adapters, and a stricter lazy-import test was added. This follows L1's composition rule; it is not a relaxation for other modules.

**Update (2026-10-23):** Mani accepted T4.1 (no independent reviewer). The T4.2 plan is still to be approved.

## T4.2 decisions E1-E5 and AI code review — 2026-10-23

**Decisions.** The lead (Mani) approved T4.2 with:

| Decision | Rule |
| --- | --- |
| E1 | Leakage watch via log capture, warnings, the asyncio exception handler and an audit hook that records file writes only while a scenario is active |
| E2 | Clean-env subprocess import probe; `main.py` is never imported because it calls `load_dotenv()`; routes are checked statically |
| E3 | Overlap is forced with barriers inside the mock transport |
| E4 | M1 sign-off only after the lead's review of T4.2, with open items listed |
| E5 | One AI code review, findings reported without fixes |

**Findings recorded.**
- The SDK reads several module-client environment variables at import, including the credential-like `AZURE_OPENAI_AD_TOKEN`; none of OpenAI's key/base URL/org/project are read. This is pinned by test and listed as a residual risk.
- The AI review (high effort, `services/provider_integration`) reported these findings, none fixed:

| # | Severity / angle | Location | Finding |
| --- | --- | --- | --- |
| R1 | Correctness (highest) | `orchestrator.py:186-187`, `225-226` | Capacity release runs after `await self._close(stack)` in the same `finally`. A cancellation that arrives during cleanup skips the release, so the shared gate permanently loses a slot; after 8 such events every request returns `CAPACITY_EXCEEDED` |
| R2 | Altitude | `adapters/openai.py:278` (guard flags) | Guard outcomes are reported through per-session mutable flags, while the SDK already chains the `GuardViolation` as `APIConnectionError.__cause__`. Overlapping requests in one session could misclassify |
| R3 | Correctness | `errors.py:81` | `ProviderIntegrationError` / `ProviderOperationError` cannot be pickled or copied, because the default `__reduce__` passes the message where an `ErrorCode` is required |
| R4 | Correctness | `orchestrator.py:231` | A naive injected `utc_now` makes `invoke`/`validate` raise `ValueError` instead of returning a safe result |
| R5 | Correctness (low) | `adapters/openai.py:267` | httpx timeouts are per phase. Used directly, a session is not bounded to `remaining_seconds`; only the orchestrator's outer deadline bounds the total |
| R6 | Reuse | `types.py:398`, `orchestrator.py:65`, `adapters/openai.py:80` | The rejection-code set is defined three times |
| R7 | Reuse | `handler.py:83` | `_utf8_length` duplicates `orchestrator.py:80` |
| R8 | Reuse | `adapters/openai.py:442` | Positive-number validation re-implements the config helpers |
| R9 | Efficiency | `adapters/openai.py:386` | The constant silent WAV is regenerated for every audio probe |

**Not decided here (at the time).**
- Triage and fix plan for R1-R9 (since decided: F1 below).
- T4.2 acceptance.
- M1 sign-off.
- Commit/push of T4.1-T4.2.

## Review fix F1 (R1-R4) — 2026-10-23

**Decision.** The lead (Mani) approved fixing R1-R4 test-first and keeping R5-R9 as recorded follow-ups:

| Finding | Fix |
| --- | --- |
| R1 | Shielded cleanup that releases capacity after the session/lease close |
| R2 | Guard outcome carried by `GuardViolation.kind` and read from the exception cause chain; no transport state |
| R3 | `__reduce__` on both safe error classes |
| R4 | Clock validated at construction; bad readings fail safe without substituting another clock |

**Evidence.** Red-then-green, reverse and regression mutants, full suite 194/194 in `.venv`. Details are in the delivery plan and acceptance tests (F1).

**Update (2026-10-23):** Mani accepted T4.2 and F1 (no independent reviewer); committed locally, not pushed.

**Not decided here.**
- M1 sign-off.
- Scheduling R5-R9.
- Push.

## Backend answers received — 2026-11-06 (partial)

**Source.** Text titled "FloBrain Backend — Responses to Mani's Questions (B1–B7)", pasted by Mani on 2026-11-06. The author and date are not stated in the text. It covers B1 and B2 question 6, then stops; B2 questions 7-8, B3-B7 and the model-replacement question were not received.

**Recorded answers (current backend state, as reported; not verified against backend code):**

| Question | Reported answer |
| --- | --- |
| B1.1 Storage | Environment variable only (`MULTIMODAL_API_KEY`). No encrypted column, secrets manager or KMS. Known production-hardening gap |
| B1.2 Direct read or endpoint | Adapter reads the environment variable directly. No credential endpoint exists. The endpoint direction is agreed but must be designed and built by the backend before M2: **backend blocker** |
| B1.3 Per-request scoping | No. One global platform key, with no scoping or versions. The design does not exist yet |
| B1.4 Delivery and handling | Sent as `Authorization: Bearer` over plain HTTP to the multimodal service; no mTLS and no handling rules. Reported as a security gap to close with HTTPS before going live |
| B1.5 Signalling | None. An empty key means the request is sent without the header; no credential states exist. Mapping to "credential unavailable" is accepted as the safe default until signalling is built |
| B2.6 Identifying the credential | Nothing exists: one global key, with no scope, reference or version IDs. The binding is to be designed as part of M2 planning. The proposed ID format is a reasonable starting point |

**Checked against this repository (`origin/main` at `1d875b8`, read-only).** `main.py` and `api/*` contain no check of any `Authorization` header or `MULTIMODAL_API_KEY`. The service authenticates to OpenAI with `OPENAI_API_KEY` from the ECS task definition.

**Open points to clarify:**
- B1 was asked about provider keys, but the answer describes `MULTIMODAL_API_KEY`, which reads as a backend-to-multimodal service key. Whether FloBrain stores any customer provider keys today, and who will build that store, remains to be confirmed.
- If the header is meant to protect the service, the current `main` does not enforce it.
- An owner and target date are needed for the credential endpoint and binding design.

**Effect.** T5 stays blocked. Nothing in M1 changes: the fail-closed reader and verifier boundaries already assume these mechanisms are absent. No backend mechanism was invented or assumed from these answers.

## Repository integrity incident — 2026-11-06

**Verified.**
- GitHub's activity log, read on 2026-11-06, shows the accounts `rkazumovi` and `diogosella` force-pushing this branch nine times, from 2026-09-26 to about 2026-10-26, and force-pushing many other branches. No force-push on this branch is listed after the 2026-10-30 cleanup. Commit metadata such as committer names is not evidence of who pushed.
- The first force-push sequence replaced local commit `2bdc6d2` with `d22a4c4`. That copy added a text file posing as a font, an auto-run `.vscode/tasks.json`, other `.vscode` files, other `public/fonts` files and `.gitignore` changes. Local commit `e797d35` was later replaced with `5192099`, which changed the fake font and dropped the commit message body.
- The cleanup commit `eb581cd` removed the fake font and the auto-run settings. It left the other planted `.vscode` and `public/fonts` files and the `.gitignore` changes.
- `origin/main` at `1d875b8` contains none of the identified malicious files.
- On this PC, the auto-run file was in the working tree from about 2026-10-02 to 2026-10-16. Node.js was not on the PATH when checked on 2026-11-06, and neither VS Code nor Cursor had a workspace record for this folder.

**Inference, not proven.** The pattern matches public descriptions of PolinRider. The two accounts may belong to attackers or to infected developers. The checks above suggest the payload did not run on this PC, but they cannot prove it. Node could have been installed and removed, and newer variants may not match these signatures.

**Repair.** Branch `provider-integration-clean` was built from `origin/main` by replaying the real commits without the planted paths and with `main`'s `.gitignore`. The resulting tree matched `origin/main` merged with the old branch minus the planted paths. Commit hashes changed, so older evidence in these documents cites the old hashes. Merge commits were flattened.

| Old commit | Clean commit | Subject |
| --- | --- | --- |
| `2ff9f5e` | `5d970c0` | commit |
| `211c109` | Not replayed | merge commit, flattened |
| `d73ab67` | `df44b7e` | yes |
| `2bdc6d2` | `334769c` | Yes |
| `c8d7e92` | Not replayed | merge commit, flattened |
| `6da6900` | Not replayed | merge commit, flattened |
| `0a30c3c` | Not replayed | merge commit, flattened |
| `a13d32d (local original 8227c8e)` | `689f9ac` | T2.1: provider-integration types, ports, errors and config |
| `e240bd2` | `794ef5a` | T2.2-T2.3: admission fakes and provider-integration orchestrator |
| `9e62cd6` | `6d8575c` | Docs: record T3 takeover and Python 3.12 environment |
| `6050f9b` | `c78db1e` | T3.1: add OpenAI adapter with mocked tests |
| `23bd8b5` | `983759a` | T3.1-T3.2: OpenAI adapter on shared ports, guarded transport and probes |
| `31e0e29` | `d8c9899` | T4.1-T4.2 and review fix F1: handler, wiring, M1 suites and R1-R4 fixes |
| `5192099 (local original e797d35)` | `522a1c6` | Docs: record TC-table acceptance and backend contact for B1-B7 |
| `eb581cd` | Not replayed | cleanup commit, not needed |

**Still open.** An organization owner must review the two accounts' access, tokens, keys, apps and webhooks, and block force-pushes. The other branches still need their owners' review. The old branch stays frozen as evidence. Nothing here establishes production readiness, and M1 is not signed off.

## Backend answers received — 2026-11-13 (B1-B7 and model question)

**Source.** PDF titled "FloBrain Backend — Responses to Mani's Questions (B1–B7)", shared by Mani on 2026-11-13. It states no author or date. It repeats the 2026-11-06 answers for B1 and B2 question 6 and adds the rest. The service address it quotes is deliberately not recorded here. Answers are reported, not verified against backend code.

**Reported answers.**

| Question | Reported answer |
| --- | --- |
| B2.7 Model/operation permissions | Backend `model_registry` app (`AIModel` with supported input types and capabilities) is the right owner. No credential-to-model link exists yet; backend team to own it |
| B2.8 Key sources in scope | **Platform-managed only.** No customer key infrastructure exists |
| B3.9 Service authentication | Today a static `Authorization: Bearer` key over plain HTTP: no signing, expiry or request ID. Backend to add at least a short-lived signed token carrying the binding, allowed models/operations, expiry and request ID (M2 backend work) |
| B3.10 Skew, replay, network | None today. Service is on a public address over plain HTTP. Private networking is a deployment decision for the infrastructure/deployment manager |
| B3.11 Generic denial | Agreed: one non-revealing "access denied", no echoed IDs. Backend's own error shape is `{error, details}` |
| B4.12 Version states | None exist. Active, pending, disabled, deleted and expired to be designed by backend; activation likely a backend admin action |
| B4.13 Old version after rotation | Cannot confirm yet. Agreed policy: deny old-version requests, never silently upgrade |
| B4.14 Atomic state and version read | Not possible today; to be a requirement of the credential store |
| B4.15 In-flight requests | Agreed: a request past key fetch completes on the version it was given |
| B4.16 Stale validation results | Agreed: backend will reject results for versions that no longer match |
| B5.17 When to validate | Proposed: on submit and on rotation; scheduled checks later |
| B5.18 Cost and rate limits | Product/engineering manager decides. Proposed starting limit: 1 call per credential per rotation, scheduled re-checks no more than every 24 h |
| B5.19 Inconclusive results | Agreed: `indeterminate` stored as a result state, never treated as invalid |
| B5.20 Stored result | Status, short reason, checked-at time, exact version, provider request ID; new backend table needed |
| B6.21 Routes and errors | Proposed: `POST /invoke` (JSON), `POST /transcribe` (multipart), `POST /synthesize` (returns audio). Standard HTTP statuses (400, 401/403, 429, 503, 500) with body `{error_code, message}`; no provider details or key fragments |
| B6.22 Existing callers | Backend's only `/process` caller is `MultimodalLLMAdapter.generate()` (multipart `text_input` and optional image). No backend code calls `/openAI`; its callers must be confirmed on the multimodal side. Keep `/process` until the new path is verified in staging |
| B6.23 Usage in responses | Yes. Backend reads `result`, `model`, `file_type`, `total_tokens`; asks to add `provider_request_id` |
| B6.24 Rollback | Backend flag `USE_CREDENTIALED_LLM` switches between old and new paths. No silent fallback: when the new path is on and fails, it fails |
| B7.25 Concurrency and timeouts | No backend concurrency limit (Gunicorn workers). Backend adapter timeout is 60 s, below our 90 s invocation deadline; must be aligned before go-live |
| B7.26 Upload size | Nobody enforces it before parsing today. Gateway/Nginx limit is an infrastructure task; backend adds a serializer check as second line |
| B7.27 Logging and support | Backend logs request ID, provider, model, error code, latency, total tokens; never key fragments, full prompts or audio. Retention set by infrastructure. Backend owns Django-side errors; multimodal owns provider-adapter errors |
| Models | Backend `model_registry` owns model choice; multimodal should not hard-code model names and should receive the model per request. Backend team lead **Ofon** will confirm replacements with product before the deprecation dates |

**Checked against this repository.** `origin/main` (`1d875b8`) exposes `/health`, `/process` and `/openAI` with no `Authorization` check, and returns `total_tokens` from the OpenAI call. M1 already carries `provider_request_id` inside `UsageEntry`, but the legacy projection (`result`, `model`, `file_type`) omits it.

**Decisions needed (none made here).**

| ID | Decision | Why |
| --- | --- | --- |
| D-1 | Scope of M2: platform-managed keys only, or customer-provided keys as well | B2.8 says platform-managed only, but the requirements glossary allows both and Mani describes M2 as integrating users' keys. Changes the binding, validation and threat model |
| D-2 | Error body: `{error_code, message}` with HTTP statuses (B6.21) versus the backend's `{error, details}` (B3.11) versus M1's `InvocationResult` with allowlisted `error_code` | The backend gave two shapes; the wire contract must name one |
| D-3 | Timeouts: raise the backend's 60 s adapter timeout, or lower our 90 s invocation deadline | A request can be abandoned by the caller while the service still runs it |
| D-4 | New routes `/invoke` and `/transcribe`, and whether `/synthesize` (text-to-speech) is in scope at all | Text-to-speech is not in the current requirements; OpenAI's current TTS models shut down 2027-01-06 |
| D-5 | Model selection: backend sends the model per request; multimodal still enforces its approved target allowlist | Security invariant: no unapproved model or destination. The allowlist must gain the replacement models before the shutdown dates |
| D-6 | Backend owner and dates: the PDF names Ofon as backend team lead, while this plan lists Indra Araujo as contact; no target dates are given | T5 needs a named owner and an interface spec with dates |

**Effect.** T5 stays blocked: the credential endpoint, binding, signed token, version states and validation storage are agreed in principle but not built or specified. The agreed policies (generic denial, version denial, in-flight completion, stale validation rejection, indeterminate results, no silent fallback, logging limits) match M1's fail-closed design, so nothing in M1 changes. Existing live risks, plain HTTP on a public address and no service authentication on `main`, belong to the deployment owner and are separate from M2. No backend mechanism was invented or assumed from these answers.

## Lead decisions on the backend answers — 2026-11-13

Decided by the lead (Mani) in conversation on 2026-11-13. These settle the open points D-1 to D-6 above on the multimodal side; the backend owner's agreement is still needed.

| ID | Decision | Effect |
| --- | --- | --- |
| D-1 | Users' own (customer-managed) keys are in scope as well as platform-managed keys | Backend must build customer key submission and storage; module already supports both sources without substitution |
| D-2 | Lead accepted the recommendation: HTTP status plus `{error_code, message, request_id}` for new endpoints; existing routes unchanged | Mapping in the technical design, to agree with Ofon |
| D-3 | Overall invocation limit 60 seconds | Card T4.3 |
| D-4 | `/invoke` and `/transcribe` are in scope. `/synthesize` was first included, then **deferred to future work** by Mani later on 2026-11-13: not part of this feature or its pull request | Routes wait for service authentication. The T3.3 synthesis design is kept as a draft for future work; S-1 to S-7 not decided |
| D-5 | Option A: backend chooses the model, the service double-checks it against its approved list | Card T4.4 |
| D-6 | Ofon is the only backend owner; Indra Araujo has left the company | Contacts updated |

## Repository integrity update — 2026-11-13

- **2026-11-06 audit of all 22 branches:** 20 were tampered with; `main` and `security/add-security-scan` showed no malware. GitHub's activity log showed 146 force-pushes from 2026-09-26 to about 2026-10-26: `rkazumovi` 118, `diogosella` 26, `mohamed-elrokapy` 2. A fourth fake font, `public/fonts/fa-solid-700.otf`, was found in history.
- **Correction:** `mohamed-elrokapy` pushed the 2026-10-30 cleanup and the 2026-11-10 history rewrite, so it appears to be the account running the cleanup, not an attacker. Its two earlier force-pushes may also have been cleanup work. Only `rkazumovi` and `diogosella` still need review by the organization owner.
- **2026-11-10 rewrite:** all 20 affected branches were rebuilt without the malicious files in their history. Their latest commits still carry the 20 planted `.vscode` and `public/fonts` files. The provider code on the rewritten remote branch matches `provider-integration-clean`.
- **2026-11-13:** Mani deleted the old local branch and works on `provider-integration-clean`; 194/194 tests passed there, with no planted files on disk. Old infected objects remain inside the local Git store (stash and history log) as inert evidence.
- **Still open:** the organization owner's review of the two accounts and a force-push block; removing the planted files from the other branches with their owners.

## Backend response to the P-1 interface proposal — 2026-11-15

**Source.** Page "M2 Backend Response: Answers and What's Built", dated 2026-11-15, from Ofon (FloBrain backend), shared by Mani on 2026-11-17. Reported, not verified against backend code; the page cites `manage.py check`, not tests.

**Reported built (backend `keys` app and updated `MultimodalLLMAdapter`).**

| Item | Reported |
| --- | --- |
| B-1 Token | ES256 JWT from `keys/token_service.py`; claims `iss`, `aud`, `iat`, `nbf`, `exp` (90 s), `jti` (UUID4), `kind`, five-field `binding`, `targets`; signing key from environment |
| B-2 Credential endpoint | `POST /internal/credentials/resolve`; verifies the token and state, single use per `jti` and kind, decrypts and returns the key within 5 s; caller authenticated with a shared service secret |
| B-3 Storage | `ProviderCredential` and `CredentialVersion`; states active, pending, disabled, deleted, expired; AES-256-GCM encryption; old version refused once a new one is active |
| B-4 Users' keys | `POST /api/keys/` (stored encrypted as pending, never returned), `GET /api/keys/`, `DELETE /api/keys/{id}/` (disables all versions) |
| B-5 Validation | `CredentialValidation` stores status, reason code, time, version, provider request ID and request ID |
| B-6 Models | `model_registry` seeded with `gpt-4o-mini` and `gpt-4o-mini-transcribe` |
| B-7 Caller | `USE_CREDENTIALED_LLM=true` switches `/process` to `/invoke`; token per request; 60 s timeout; `provider_request_id` stored; no silent fallback |

**Answers.** O-1 ES256 (agreed). O-2 protected JWKS at `/internal/jwks/` with `kid` (agreed; rotation steps given). O-3 90 s and 30 s (agreed). O-4 interim shared bearer secret to the resolve and JWKS endpoints, mutual TLS later (interim). O-5 images not needed for M2; `/invoke` sends text only (confirmed). O-6 `/transcribe` transcribes then replies, no transcript returned (agreed). O-7 no usage in error bodies; reconcile from `provider_request_id` (agreed). O-8 users' keys built. O-9 HTTPS and private networking belong to the infrastructure owner; no name or date yet (open). O-10 replacement models added at least 4 weeks before each shutdown, reminders 2026-12-14 and 2027-01-26, Mani notified (tracked). O-11 B-1 to B-3 done, staging after deploy and environment setup (done).

**Urgent item.** The backend acknowledged the unauthenticated public HTTP service, is escalating private networking to the infrastructure owner, and asks multimodal to enforce `MULTIMODAL_API_KEY` on the current routes as a short-term guard. That change touches `main`, which deploys to production, so it needs its own task and approvals.

**Clarifications needed (multimodal review, 2026-11-17).**

| ID | Point | Why it matters |
| --- | --- | --- |
| C-1 | The rotation steps switch the signing key and drop the old public key at the same moment, with "wait 90 s" after the switch | Tokens signed just before the switch fail verification, and tokens with the new `kid` fail until multimodal re-fetches. Proposed: publish the new public key first, switch signing, remove the old key after 90 s; multimodal re-fetches once on an unknown `kid` |
| C-2 | Stale validation results are described as refused "at the credential endpoint (409)" | The proposal meant the backend refuses to store a result for a version that changed. Confirm both rules |
| C-3 | Exact `iss` and `aud` strings, and the exact `kind` and `targets` formats | Multimodal must match them exactly |
| C-4 | Exact JSON of a successful resolve response, with a synthetic example | Needed to build the reader and contract tests |
| C-5 | How a pending user key becomes active after a `valid` result, and who does it | Invocation accepts only active versions |
| C-6 | Whether company (platform) keys are stored as `ProviderCredential` with source `platform`, and how tokens name them | Both sources are in scope (D-1) |
| C-7 | Test evidence for the backend items, beyond `manage.py check` | Joint tests should start from tested components |

**Effect.** Backend dependencies for T5 are reported in place. T5 can be planned now against synthetic tokens and a fake credential endpoint that follow this contract. It needs approval for the PyJWT and `cryptography` dependencies. Nothing live starts until HTTPS and private networking exist (O-9) and the clarifications are answered.

## T5 decisions and approvals — 2026-11-18

- **Packages.** Mani approved PyJWT 2.15.1, cryptography 50.0.2, cffi 2.1.1 and pycparser 3.12 (checked against PyPI release dates and OSV on 2026-11-18).
- **Scope.** Mani asked for all buildable multimodal-side work to be finished without further prompts, followed by a plain-language report. Push, pull requests, merges, deployment, AWS changes and real keys remained excluded.
- **T5-D1.** The route reads the binding from the token after full verification; the handler is unchanged and re-verifies it.
- **T5-D2.** `VerifiedContext` gained `credential_token`, a redacted `SecretValue` excluded from repr and equality, so the reader can present the token to the backend.
- **T5-D3.** `/transcribe` parses multipart bodies in memory with the installed `python-multipart`; the framework's disk spooling is never used.
- **T5-D4.** The short-term key check exempts `/invoke`, `/transcribe` and `/validate`, which verify the backend's signed token instead.
- **Independent review.** Independent security review on 2026-11-18 found no high-severity issue; its six confirmed findings (non-finite time claims, body read before reuse/kind check, deep-JSON 500, environment TLS settings, stale JWKS during outages, JWK use and duplicate kids) were fixed with tests, and the secret-in-exception-context note was fixed. Per-process replay scope is recorded as a backend dependency

## M1 sign-off — 2026-11-18

**Decision.** Signed off by Mani (lead, owner and reviewer) on 2026-11-18 at commit `918d7e4` on `provider-integration-clean`; 275/275 offline tests on Python 3.12.10. No independent human reviewer; R5-R9 kept as low-severity follow-ups. This is not live or production readiness.

**Basis.** Every other item on the M1 checklist (acceptance tests) was already met: T1-T4.2 and fix F1 accepted, all fourteen local test cases covered, no credential cross-use, fallback, stored content or leakage in tested paths, the adapter exercised over a mocked transport, import safety, and the backend handoff documented. The sign-off also covers the later local work at the same commit: T4.3-T4.6, T5.1-T5.5 and the merged short-term service key check.

**Not implied.** The feature is not live, not tested against a real backend or provider, and not production-ready. M2 (T6 staging and T7 release) remains.

## Security package update — 2026-11-18

**Finding.** GitHub reported five Dependabot alerts on `main` (python-multipart 0.0.27: one high, three low; python-dotenv 1.0.1: one moderate). An OSV check of the installed packages also found Starlette 0.36.3 (pulled in by FastAPI 0.109.2) with three high, three moderate and one low advisory, mostly about crafted uploads and forms overloading the service. Mani's account cannot open the Dependabot page, so the alerts were reproduced independently.

**Decision.** Mani approved a trial in a throwaway environment and then the upgrade: fastapi 0.162.0, starlette 1.10.0, uvicorn 0.54.0, pydantic 2.14.2, python-dotenv 1.2.4, python-multipart 0.0.33, requests>=2.34.2, and the indirect annotated-doc 0.0.5 and typing-inspection 0.4.4 (pinned to releases at least two weeks old). All had no known OSV vulnerability on 2026-11-18.

**Evidence.** Trial and project environments: provider suite 275/275, service key check 12/12, new old-route smoke tests (`tests/test_legacy_routes.py`) passing with the same results as before the upgrade; `pip check` clean.

**Not done.** Push, pull request and merge to `main` (a production deployment) need separate approval.

## Backend answers to C-1 to C-8 — 2026-11-22

**Source.** Page "M2 Backend Response", updated 2026-11-22, from Ofon (FloBrain backend), shared by Mani on 2026-11-25. Reported, not verified against backend code.

| ID | Answer |
| --- | --- |
| C-1 Key rotation | Confirmed: publish the new key under a new `kid`, switch signing, wait 90 s, remove the old key. Multimodal re-fetches JWKS on an unknown `kid` (already built) |
| C-2 Stale validation results | Enforced: the result is stored against the exact version; `PENDING -> ACTIVE` only if that version is still the latest non-deleted one, checked in a database transaction |
| C-3 Issuer and audience | `iss = "flobrain-backend"`, `aud = "multimodal-perception"`, fixed constants on the backend (match the proposal) |
| C-4 Resolve reply | Exactly `binding`, `state`, `permitted_targets`, `key`, with `Cache-Control: no-store`. **`credential_version` is a number (for example `1`)**; `scope_id` is a user UUID or `"platform"`; `credential_ref` is a UUID |
| C-5 Activation | New backend endpoint `POST /api/keys/{credential_id}/validate/`: the backend issues a validate token, calls multimodal `/validate`, stores the result and activates the version when `valid` (subject to C-2) |
| C-6 Company keys | `credential_source = "platform"` with `scope_id = "platform"`; the resolve endpoint checks the source against the stored value before decrypting |
| C-7 Backend tests | Pending, in Ofon's current sprint; results to be shared |
| C-8 Single use | Enforced across all backend instances by a database unique constraint on `(jti, kind)`; replay returns 403 |

**Also reported.** The backend already sends `Authorization: Bearer {MULTIMODAL_API_KEY}` on every `/process` call, so the short-term key check can be switched on once the secret exists in AWS. Infrastructure requests (HTTPS, private network, secrets, gateway upload limit, log retention) were escalated by Ofon to the infrastructure owner. The staging URL and approved-model confirmation follow once HTTPS exists.

**Finding (multimodal review, 2026-11-25).** The T5 code represents the credential version as an identifier string, as in the proposal. With Ofon's numeric `credential_version`, the token checker refuses the binding (`ACCESS_DENIED`), so every real request would fail closed. No key could be misused, but staging would fail on the first call. Proposed fix T5.6: accept a positive whole-number version in the token and the resolve reply, convert it to one canonical internal form, and refuse other types. **Approved by Mani and implemented on 2026-11-25** (evidence in the delivery plan); the `/validate` reply now returns the version as a number.

## T5.7 route rename — 2026-12-08

**Finding (multimodal review, 2026-12-08).** Pull request #24 (speech routes, merged into `main` on 2026-12-08) serves `POST /transcribe` with the company OpenAI key. The short-term key check skipped `/transcribe` because the provider route of that name verifies the backend's signed token (T5-D4). With both on one branch, the speech route answered without the service key; a test confirmed it. Neither route is live: every deploy on `main` has failed so far.

**Decision.** Mani chose on 2026-12-08 to move the provider routes under `/provider/` rather than rename the speech routes. Reason: the skip list should name paths no other feature can take by accident. Renaming the speech routes would fix this clash but keep generic names in the skip list.

- **T5-D5.** Replaces the path names in T5-D4 and B6.21/D-4: the provider routes are `/provider/invoke`, `/provider/transcribe` and `/provider/validate`, and the key check skips exactly these three. Request and response formats are unchanged.
- **Approvals.** Mani approved the local Git steps on 2026-12-08 (branch switches, merging `main` into `fix/service-key-guard`, merging that branch into `provider-integration-clean`, local commits). Push not approved.

**Effect on the backend.** The paths agreed on 2026-11-15 (B6) and the validate call in C-5 use `/invoke`, `/transcribe` and `/validate`; they need to change to the new paths. Pending Ofon's agreement.

**Open before the key check is switched on.** The backend reported sending `Authorization: Bearer {MULTIMODAL_API_KEY}` on every `/process` call (2026-11-22). Whether it also does so on `/openAI` and the speech routes must be confirmed, and its value must match the secret Arsema created, or those calls will be refused.

**Correction.** The delivery plan's 2026-11-20 entry said merging #22 deployed it to production. The deploy failed (it still targeted ECS); the service runs on EC2.

## FloRouter connection approach — 2026-12-18

**Context.** On 2026-12-18 Mani merged FloRouter and FloBench (#30, Ahsan) and then this feature (#31) into `main`, on purpose: the two are meant to work together. Both merges started the deploy workflow; both stopped at the AWS login (OIDC) step, so the EC2 server is unchanged (`d9730f8`). The two features sit side by side and are not connected: FloRouter chooses the model and sends every call through its LiteLLM proxy, which holds company keys; this feature fetches the exact customer or platform key for one request from the backend.

**Decision (Mani, 2026-12-18).**

- **R-D1. FloRouter picks, multimodal runs.** For a request on a customer's own key, the backend first asks FloRouter's existing `POST /v1/route/suggest` which model to use (no key involved), keeps the best suggestion that the credential's `permitted_targets` allow, issues a token for exactly that target and calls `/provider/invoke`. Platform-key requests may keep using FloRouter's `/v1/chat/completions`.
- **Rejected: FloRouter executes with the customer's key.** The key would pass through FloRouter and the LiteLLM proxy (spend tracking and logging), and LiteLLM fallbacks would switch models without asking, against the security invariants in `AGENTS.md`.

**Open before any work starts (to be decided by Mani with Ahsan and Ofon).**

| ID | Question | Proposed answer |
| --- | --- | --- |
| R-O1 | Model overlap: FloRouter's pool has Groq, Cohere and Gemini models; this feature supports OpenAI only | Ahsan adds the approved OpenAI models to FloRouter's pool and scores them with FloBench; one agreed name mapping (`openai/<model>` in FloRouter, `<model>` here) |
| R-O2 | `/v1/route/suggest` labels a prompt by sending it to the classifier, a company-paid model | For customer-key requests the backend sends `task_type` (and `difficulty`) instead of the messages, so no user text leaves for routing |
| R-O3 | Fallbacks | No silent fallback for customer-key requests: a failed call returns an error; the backend may retry openly with a new token for another permitted target |
| R-O4 | Hosting | FloRouter is not deployed anywhere; where and how is for infrastructure, after the first multimodal deploy |

**Not affected.** Today's multimodal code, the first deploy and the backend fixes already requested. FloRouter's shadow-eval sampling stores prompt text, but only on `/v1/chat/completions`, which customer-key requests do not use under R-D1.

## T8.3 model replacements — 2026-12-18

**Sources.** Checked on 2026-12-18 (documentation only; no API call): [deprecations](https://developers.openai.com/api/docs/deprecations), [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna), [GPT-Transcribe](https://developers.openai.com/api/docs/models/gpt-transcribe), [Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create/), [Create speech](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create), [reasoning guide](https://developers.openai.com/api/docs/guides/reasoning).

**Findings.**

- `gpt-4o-mini` shuts down 2027-01-14; the recommended replacement is `gpt-6-luna`, which supports Chat Completions, costs $0.10 / $0.50 per million input / output tokens and reasons by default (`medium`). `max_tokens` is deprecated in favour of `max_completion_tokens`.
- `gpt-4o-mini-transcribe` shuts down 2027-02-26; `gpt-transcribe` supports the same `v1/audio/transcriptions` endpoint ($0.0045 per minute).
- **The whole Speech API (`v1/audio/speech`) shuts down 2027-01-06**, not only `gpt-4o-mini-tts`. The replacement, `gpt-realtime-2.1-mini`, runs on the Realtime API, so `/synthesize` needs to be rebuilt; a model name change is not enough.
- If nothing changed, the old chat code would not raise an error on 2027-01-14: it catches every exception and answers "Perception system temporarily unavailable. Echoing input: ..." with status 200.

**Decision (Mani, 2026-12-18).** Approved chat model `gpt-6-luna` with reasoning switched off (`reasoning_effort` `none`, the closest match to `gpt-4o-mini`), and `max_completion_tokens`. Approved transcription model `gpt-transcribe`. These are the names for T8 (FloRouter writes `openai/gpt-6-luna`). Evidence in the delivery plan.

**Open.** A real call to confirm `gpt-6-luna` accepts the settings (infrastructure, with the company key; never here). `/synthesize` before 2027-01-06: owner of the speech routes to decide. The server setting `PROVIDER_APPROVED_TARGETS` becomes `generate_text:gpt-6-luna,transcribe_audio:gpt-transcribe`.

## T8.1 easy parts — 2026-12-19

**Asked by the lead (2026-12-19):** do the parts of T8.1 that need no provider key, in this repository, instead of waiting for Ahsan.

- **R-O2 is answered by the code.** `/v1/route/suggest` accepts `task_type` without `messages` and then calls no model (`florouter/api/chat.py`). Nothing to ask Ahsan.
- **Suggest contract written down** in the technical design ("FloRouter `/v1/route/suggest` contract"), with a stability rule: changes need the backend owner and the lead to agree.
- **R-O1, first half:** `openai/gpt-6-luna` added to `florouter/config/pool.yaml` (pool version 3), tagged `vision`, context window 1,050,000 (OpenAI model page, checked 2026-12-19), last in the list. It shows as `not_scored` and is never picked until FloBench scores it.
- **R-O1, second half, open:** the FloBench run needs the company OpenAI key and costs money. Proposal: run it with `FLOBENCH_REASONING_EFFORT=none`, which is how this service calls the model, after an `estimate` and with a `--max-usd` cap, each step approved by the lead. The judge model (`openai/gpt-4o-mini`) must not be the model under test and shuts down on 2027-01-14.
- **Judge replaced (lead, 2026-12-19):** `openai/gpt-6.1-terra`, run with `reasoning_effort` `none`; outside FloRouter's pool, so it never grades its own model. No FloBench item uses the judge yet.

## T8.5 `/synthesize` on the Realtime API — 2026-12-19

**Decided by the lead (2026-12-19):** rebuild the company-key `/synthesize` route on the Realtime API (option A of the speech synthesis design) rather than `gpt-audio-1.5` over Chat Completions, which is about three times the price and not OpenAI's named replacement.

- **S-1 approved:** `websockets==15.0.1` added to `requirements.txt`.
- **S-2 approved, loosened:** a word-overlap read-back check (half the words, both directions; texts under three words skipped), adjustable with `OPENAI_TTS_READBACK_MIN_OVERLAP`. A strict check would refuse "$5" spoken as "five dollars".
- **S-3:** voice stays `alloy`, so FloBrain sounds the same; `marin` or `cedar` are OpenAI's recommendations if that changes.
- **S-4:** the route's existing 16 kHz mono WAV.
- **Open:** S-5 (OpenAI does not state Realtime data retention); one real call before 2027-01-06, with a working company key; the route's owner (ignatiusdork) to review. Customer-key synthesis stays deferred (D-4).

## Code review fixes — 2026-12-20

**Decided by the lead (2026-12-20):** fix this service's findings from the code review of `main` (94c43d4) in one change: exact OpenAI SDK pin (`openai==1.109.1`), `.env` loaded first, chat failures logged by type, long `/synthesize` text spoken in parts, a read-back check that tolerates spoken numbers and scripts without spaces, and a 25 MB upload cap on `/process` and `/openAI`.

- **Kept:** chat failures on the old routes still answer 200 with the echo text. Changing that to an error status changes what FloBrain receives, so it waits for the backend owner.
- **Not accepted:** "`httpx` is missing" — the OpenAI SDK depends on it.
- **Passed to owners:** FloRouter score staleness, compose keys and the FloRouter list (Ahsan); CI, rollback and a deeper health check (deploy workflow, Arsema).

## `total_tokens` on the old routes — 2026-12-25

**Decided by the lead (2026-12-25):** `/process` and `/openAI` return `total_tokens` next to `result`, `model` and `file_type`. The field was built in September and lost in a merge (6a45011), so FloBrain would have recorded 0 tokens for every chat.

- **Correction:** the B6 check above says `main` returned `total_tokens`. The service counted it, but the reply never contained it.

## Chat failures are errors, and the memory routes — 2026-12-29

**Asked for by Ahsan (2026-12-29), who also wrote the change, on branch `M4_ASH`. The lead and the backend owner have not approved it: their decision, with name and date, is needed here before a merge, because a merge deploys to production.**

- **Chat failures:** `/process` and `/openAI` answer 504 on a timeout, 503 when OpenAI cannot be reached, is down or limits the rate, and 502 otherwise, with a fixed sentence. This replaces the 200 answer that repeated the whole prompt, which was kept on 2026-12-20 until FloBrain could take it. FloBrain `main` (`d024335c`) turns every error status into its own error in `brain/llm/multimodal_adapter.py`. Other callers of these routes are not known here: the owner should confirm there are none before this is released.
- **Memory routes:** six routes under `/memory/`, behind the service key, using the company OpenAI key. Nothing is stored. See `docs/memory/README.md`.
- **Open:** one real call to confirm the model accepts the strict JSON schemas; the quality of real answers.

## Memory: access and search, and the review of pull request 42 — 2026-12-30

**Asked for by Ahsan (2026-12-30), on branch `M4_M2_ASH`; the lead has not approved the wider scope yet.**

- **Seat M2's part of memory is added as a library** (`memory/access`, `memory/records`, `memory/search`, ChatGPT and Claude readers). No route, no table, no new package. `AGENTS.md` leaves users and permissions to the FloBrain backend, and that stays so: this service never calls this code. FloBrain has to take it over before it has any effect.
- **Fixed from the review of pull request 42:** secrets are kept out of ranking; the check of space names and descriptions can no longer be passed with padding; `require_review: false` is refused; a long import returns what is finished after 10 minutes; a request the model refuses is not repeated; the real-model check recognises a wrong key; the route list test covers the memory routes; the guide says that the connection must be protected first.
- **Still open from that review:** the approval of the new `/process` and `/openAI` errors; HTTPS or a private network; one run with the real model; whether health details may be summarised without the user's yes (Ahsan kept it as it is, the privacy owner decides).
- **Decisions about M2** are listed in `docs/memory/access-and-search.md`. Two differ from the memory documents and need the lead: what deleting a memory covers, and who may add a team memory by hand.
- **Fixed after a second review by AI agents the same day.** The main points: passwords under a bold label (`**Password:** ...`) went to the AI; the keyword search found nothing for ordinary questions; a large table could hide a user's own memories from the search by meaning; one unusable text stopped the search index for everybody; words from deleted chats stayed in suggestions and in team memories; a long tool message made a chat too large to import; a key that stopped working cost the finished part of an import.
- **Needed on the server before the memory routes are connected:** `--timeout-graceful-shutdown 30` in the start command. Without it, a running import keeps the whole service offline during a deployment.
