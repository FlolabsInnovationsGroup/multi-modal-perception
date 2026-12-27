"""build_context: one function builds the context for the main chat, rooms, the website chat and
buddies (guide p8 to p16, Memory changes p2 to p5 and p9).

For each question it sets the numbers itself: how many queries, which indexes and spaces, how
many rows, how much of the chat, how many rounds. The steps are budget, history, then up to three
rounds of plan, search, merge, model path, rerank, fit and "enough?", then package and log.

What always holds, whatever the stores and the model do:
  - one token ceiling covers the history, the file list, the items and any opened original;
  - one time budget covers the whole call, and every await on the port or the model is cut to it;
  - every step has a fallback that is logged, and none of them raises;
  - nothing above the model path, and nothing private_only on an external path, reaches a prompt;
  - what could not be read (`unread`) and what fits but may not be used (`withheld`) is in the package,
    so that nobody has to take "nothing found" for an answer;
  - the disclosure row is written for every package, or nothing is disclosed;
  - the log and the events hold ids, times, counts and codes, never text.
"""
from __future__ import annotations

import asyncio
import inspect
import time
from collections import Counter
from typing import Any, Callable, Iterable, Optional, Sequence

from .. import prompts, textutil
from ..contracts import (
    INDEXES, OMIT_REASONS, SPACES, AccessScope, CallResult, ChatRef, ContextItem, ContextPackage, FileRef, Hit,
    HistoryBlock, Original, MemoryPlan, MemoryPort, ModelInfo, Omitted, RetrievalLog, Router, StepLog, Turn, context_hash,
    keep_local, parse_data_class,
)
from ..settings import DEFAULTS, RetrievalSettings, Settings
from . import history as chat_history
from . import rerank, search
from .budget import MS_PER_S, Deadline, ceiling, covered, cut_to_tokens, enough, fit, tokens_of, window_of, within
from .router import NOT_SO_SURE, allowed_indexes, memory_refused
from .router import plan as plan_round
from .search import Candidate, RankedList

BEFORE_ROUNDS = 0                      # the round number of the steps that come before the first round
FIRST_ROUND = 1
REFUSAL_NO_BUDGET = "no_budget"
REFUSAL_MEMORY_OFF = "memory_off"
REFUSAL_NOT_DISCLOSED = "not_disclosed"
FALLBACK_FILES = "files"
FALLBACK_EVIDENCE = "evidence"
OMIT_BUDGET, OMIT_MODEL_PATH, OMIT_PRIVATE_ONLY, OMIT_IN_RECENT = "budget", "model_path", "private_only", "in_recent"
OMIT_CEILING = "over_ceiling"
assert {OMIT_BUDGET, OMIT_MODEL_PATH, OMIT_PRIVATE_ONLY, OMIT_IN_RECENT, OMIT_CEILING} <= set(OMIT_REASONS)
# What a fallback or a refusal means for the reader (codes of prompts.UNREAD). Not here: the fallbacks that
# only lower the quality, a plan or a ranking by rule and keywords without meaning, which the guide keeps
# in the log (p10, p18).
UNREAD_CODES = {chat_history.FALLBACK_HISTORY: "turns", chat_history.FALLBACK_SUMMARIES: "summaries",
                FALLBACK_FILES: "files", REFUSAL_NO_BUDGET: "no_room", REFUSAL_MEMORY_OFF: "memory_off"}

Key = tuple[str, str]


def _default_request_id(question: str, scope: AccessScope, chat: Optional[ChatRef]) -> str:
    """An id that is the same for the same request, so the same input gives the same package."""
    where = [chat.chat_kind, chat.chat_id, chat.turn_count] if chat else None
    return "ctx-" + context_hash([question, scope.reader, scope.user_id, scope.buddy_id, scope.room_id, where])


class _Request:
    """The state of one build_context call, and its steps in order."""

    def __init__(self, question: str, scope: AccessScope, model: ModelInfo, chat: Optional[ChatRef], *,
                 memory: MemoryPort, router: Optional[Router], cfg: RetrievalSettings, recent: Iterable[Turn],
                 request_id: Optional[str], clock: Callable[[], float], on_event: Optional[Callable[..., Any]],
                 debug: bool, time_limit_s: Optional[float]) -> None:
        self.asked_tokens = tokens_of(question)            # the answer gets all of it; the search a cut one
        self.question = textutil.start_and_end(question, cfg.question_max_chars)
        self.scope, self.model, self.chat = scope, model, chat
        self.memory = memory
        self.router = keep_local(router, model)
        self.cfg = cfg
        self.clock = clock
        self.on_event = on_event
        self.started = clock()
        budget_s = cfg.time_budget_ms / MS_PER_S
        self.deadline = Deadline(clock, budget_s if time_limit_s is None else min(budget_s, time_limit_s))
        self.parts = textutil.asked_parts(self.question, cfg.stopwords, cfg.request_cues, cfg.answer_wishes) + [
            text for text in textutil.loose_ends(self.question, cfg.stopwords, cfg.request_cues)
            if not textutil.only_tells(text) and not textutil.is_small_talk(text, cfg.small_talk, cfg.stopwords)]
        self.given = [t for t in recent if isinstance(t, Turn)]
        self.recent_ids = {t.id for t in self.given}
        self.log = RetrievalLog(request_id=request_id or _default_request_id(question, scope, chat),
                                reader=scope.reader, buddy_id=scope.buddy_id, purpose=scope.purpose)
        self.ceiling = 0
        self.history = HistoryBlock()
        self.files: list[FileRef] = []
        self.files_tokens = 0
        self.items: list[ContextItem] = []
        self.over_budget: set[Key] = set()                 # relevant rows the last fit had no room for
        self.left_out: dict[Key, str] = {}                 # rows this model path may not receive, and why
        self.blocked: list[Candidate] = []                 # the same rows, to see which fit the question
        self.files_omitted: Counter[str] = Counter()
        self.port_omitted: dict[str, dict[str, int]] = {}  # counts the port gave, the highest per index
        self.lists: list[RankedList] = []                  # every list of every round
        self.already_run: dict[search.SearchKey, int] = {}
        self.scores: dict[Key, rerank.Scored] = {}         # a candidate scored once keeps its score
        self.found: dict[str, set[str]] = {}
        self.plans: list[MemoryPlan] = []
        self.searches = 0
        self.reranked = 0
        self.debug: Optional[dict[str, Any]] = (
            {"question": question, "parts": list(self.parts), "rounds": []} if debug else None)

    # --- small helpers ------------------------------------------------------------------------

    def _work_left(self) -> float:
        """Seconds left for everything but the disclosure row, which keeps a reserve of its own."""
        return self.deadline.left() - self.cfg.package_reserve_ms / MS_PER_S

    def _ms(self, since: float) -> int:
        return int((self.clock() - since) * MS_PER_S)

    def _step(self, round_no: int, step: str, since: float, call: Optional[CallResult] = None, note: str = "") -> None:
        self.log.steps.append(StepLog(
            round=round_no, step=step, ms=self._ms(since), tokens_in=call.tokens_in if call else 0,
            tokens_out=call.tokens_out if call else 0, cost_usd=(call.cost_usd or 0.0) if call else 0.0,
            model=call.model if call else None, note=note))

    def _fallback(self, name: Optional[str]) -> None:
        if name and name not in self.log.fallbacks:
            self.log.fallbacks.append(name)

    def _emit(self, name: str, round_no: int, **payload: Any) -> None:
        """Tell the caller's listener, a plain function as in the rest of FloOrch. A listener that
        fails never breaks the call, and one that hands back something to wait for is not waited
        for: listening must not spend the time budget."""
        if self.on_event is None:
            return
        try:
            result = self.on_event(name, {"round": round_no, **payload})
            if inspect.iscoroutine(result):
                result.close()
        except Exception:
            pass

    def _allowed(self, narrow: Optional[frozenset[str]], recent_count: Optional[int]) -> list[str]:
        """What the rules allow, narrowed by the caller. The caller can never widen it."""
        allowed = allowed_indexes(self.scope, self.chat, self.cfg, recent_count=recent_count)
        return allowed if narrow is None else [index for index in allowed if index in narrow]

    # --- step 1: budget -------------------------------------------------------------------------

    def set_budget(self, ceiling_tokens: Optional[int], plan_id: Optional[str],
                   fixed_prompt_tokens: Optional[int]) -> bool:
        since = self.clock()
        budget = ceiling(self.model, self.scope, ceiling_tokens, plan_id=plan_id,
                         fixed_prompt_tokens=fixed_prompt_tokens, question_tokens=self.asked_tokens,
                         cfg=self.cfg)
        self.ceiling = budget.tokens
        self.log.ceiling_tokens, self.log.limited_by = budget.tokens, budget.limited_by
        if not budget.tokens:
            self.log.refusals.append(REFUSAL_NO_BUDGET)
        self._step(BEFORE_ROUNDS, "budget", since, note=budget.limited_by)
        self._emit("memory.budget", BEFORE_ROUNDS, ceiling=budget.tokens, limited_by=budget.limited_by)
        return budget.tokens > 0

    # --- step 2: history and the file list ----------------------------------------------------

    async def load_history(self, narrow: Optional[frozenset[str]]) -> None:
        since = self.clock()
        notes: list[str] = []
        self.history, files = await asyncio.gather(
            chat_history.assemble(self.chat, self.question, self.ceiling, memory=self.memory, scope=self.scope,
                                  model=self.model, cfg=self.cfg, timeout_s=self._work_left(), clock=self.clock,
                                  fallbacks=notes),
            self._read_files("documents" in self._allowed(narrow, None)))
        for note in notes:
            self._fallback(note)
        self.recent_ids |= self.history.recent_ids
        self._fit_files(files)
        self._step(BEFORE_ROUNDS, "history", since)
        self._emit("memory.history", BEFORE_ROUNDS, turns=len(self.history.recent),
                   summaries=len(self.history.summaries), tokens=self.history.tokens,
                   left_out=self.history.left_out, files=len(self.files), ms=self._ms(since))

    async def _read_files(self, wanted: bool) -> list[FileRef]:
        if not wanted:
            return []
        try:
            rows = await within(lambda: self.memory.files(self.chat, self.scope), self._work_left())
            return [f for f in rows if isinstance(f, FileRef) and isinstance(f.name, str)]
        except Exception:                 # the list of files is a help, never a reason to fail
            self._fallback(FALLBACK_FILES)
            return []

    def _fit_files(self, files: Sequence[FileRef]) -> None:
        """The one-line list of files, inside what the history left. A name is data like any other:
        a file above the model path is not named."""
        room = self.ceiling - self.history.tokens - self.cfg.item_overhead_tokens
        used = 0
        for ref in files:
            cost = tokens_of(f"{ref.name}, ")
            if parse_data_class(ref.data_class) > self.model.max_data_class:
                self.files_omitted[OMIT_MODEL_PATH] += 1
            elif used + cost > room:
                self.files_omitted[OMIT_BUDGET] += 1
            else:
                self.files.append(ref)
                used += cost
        self.files_tokens = used + self.cfg.item_overhead_tokens if self.files else 0

    # --- steps 3 to 9: the rounds -------------------------------------------------------------

    async def search_rounds(self, narrow: Optional[frozenset[str]]) -> None:
        if memory_refused(self.scope):
            self.log.refusals.append(REFUSAL_MEMORY_OFF)
        allowed = self._allowed(narrow, len(self.history.recent) + self.history.left_out)
        ask: Optional[str] = self.question
        for round_no in range(self.cfg.max_rounds):
            ask = await self._round(round_no, ask, allowed)
            if ask is None:
                break

    async def _round(self, round_no: int, ask: str, allowed: Sequence[str]) -> Optional[str]:
        """One round. Returns what the next round should ask for, or None when the search is over."""
        n = round_no + FIRST_ROUND
        plan = await self._plan(round_no, n, ask, allowed)
        if round_no == 0:
            self.log.rounds = n
            self.plans.append(plan)
        if not plan.indexes:
            return None
        outcome = await self._search(plan, n)
        if round_no > 0:
            if not outcome.ran:           # nothing new could be searched: the earlier rounds stand
                return None
            self.log.rounds = n
            self.plans.append(plan)
        merged = self._merge(plan, n)
        sendable, dropped = self._model_path(merged)
        scored = await self._rerank(sendable, n)
        kept = self._fit(self._ranked(sendable), n)
        covered_parts = covered(self.parts, kept, cfg=self.cfg)
        is_enough = enough(covered_parts, kept, cfg=self.cfg)
        self._debug_round(n, plan, outcome.lists, merged, dropped, scored, covered_parts, is_enough)
        if is_enough or n >= self.cfg.max_rounds or plan.note == NOT_SO_SURE and not kept:
            return None
        if self._work_left() * MS_PER_S < self.cfg.min_round_ms:
            self.log.out_of_time = True
            return None
        return " ".join(part for part, done in zip(self.parts, covered_parts) if not done) or self.question

    async def _plan(self, round_no: int, n: int, ask: str, allowed: Sequence[str]) -> MemoryPlan:
        since = self.clock()
        plan, call, fallback = await plan_round(ask, self.scope, self.chat, typed=self.question, router=self.router,
                                                cfg=self.cfg, round_no=round_no, allowed=allowed,
                                                recent=self.history.recent or self.given, timeout_s=self._work_left())
        self._fallback(fallback)
        self.log.plans.append(plan.to_log())
        self._step(n, "plan", since, call, note=fallback or plan.source)
        self._emit("memory.plan", n, source=plan.source, indexes=list(plan.indexes), spaces=list(plan.spaces),
                   queries=len(plan.queries), k=plan.k, fallback=fallback, ms=self._ms(since))
        return plan

    async def _search(self, plan: MemoryPlan, n: int) -> search.SearchOutcome:
        since = self.clock()
        outcome = await search.run(plan, self.scope, memory=self.memory, chat=self.chat, cfg=self.cfg,
                                   already_run=self.already_run, timeout_s=self._work_left())
        for name in outcome.fallbacks:
            self._fallback(name)
        for index, counts in outcome.omitted.items():
            search.highest(self.port_omitted, index, counts)
        self.lists += outcome.lists
        self.searches += outcome.ran
        self._step(n, "search", since, note=f"ran={outcome.ran} skipped={outcome.skipped} failed={outcome.failed}")
        self._emit("memory.search", n, ran=outcome.ran, skipped=outcome.skipped, failed=outcome.failed,
                   rows=sum(len(ranked.hits) for ranked in outcome.lists), ms=self._ms(since))
        return outcome

    def _merge(self, plan: MemoryPlan, n: int) -> list[Candidate]:
        since = self.clock()
        merged = search.rrf(self.lists, self.cfg.rrf_k, plan.weights)
        for candidate in merged:
            self.found.setdefault(candidate.hit.index, set()).add(candidate.hit.id)
        self._step(n, "merge", since)
        self._emit("memory.merge", n, lists=len(self.lists), candidates=len(merged))
        return merged

    def _blocked(self, hit: Hit) -> Optional[str]:
        """Why this model path may not receive a row, or None. Checked before any model sees its text,
        and the reranker is a model too (guide p12, rules 5 and 6)."""
        if hit.data_class > self.model.max_data_class:
            return OMIT_MODEL_PATH
        if hit.sensitivity == "private_only" and self.model.external:
            return OMIT_PRIVATE_ONLY
        source = hit.meta.get("source_message_id")
        said = isinstance(source, str) and source in self.recent_ids
        if said or (hit.index == "history" and hit.id in self.recent_ids):
            return OMIT_IN_RECENT
        return None

    def _model_path(self, merged: Sequence[Candidate]) -> tuple[list[Candidate], list[Key]]:
        """The candidates a model may see, and the rows newly left out. Each distinct row counts once."""
        sendable: list[Candidate] = []
        dropped: list[Key] = []
        for candidate in merged:
            reason = self.left_out.get(candidate.key) or self._blocked(candidate.hit)
            if reason is None:
                sendable.append(candidate)
            elif candidate.key not in self.left_out:
                self.left_out[candidate.key] = reason
                self.blocked.append(candidate)
                dropped.append(candidate.key)
        return sendable, dropped

    async def _rerank(self, sendable: Sequence[Candidate], n: int) -> list[rerank.Scored]:
        """Score what has no score yet, always against the question as typed."""
        since = self.clock()
        fresh = [c for c in sendable if c.key not in self.scores][:max(self.cfg.rerank_top, 0)]
        scored, call, fallback = await rerank.order(self.question, fresh, router=self.router, cfg=self.cfg,
                                                    timeout_s=self._work_left(), window=window_of(self.model, self.cfg))
        self._fallback(fallback)
        for one in scored:
            self.scores[one.key] = one
        self.reranked += len(scored)
        self._step(n, "rerank", since, call, note=fallback or "")
        self._emit("memory.rerank", n, sent=len(fresh), scored=len(scored), fallback=fallback, ms=self._ms(since))
        return scored

    def _ranked(self, sendable: Sequence[Candidate]) -> list[ContextItem]:
        """Every scored candidate as an item, in rank order. When no model gave a score the merge
        order stands; otherwise the best score comes first and a tie keeps the merge order."""
        scored = [(candidate, self.scores[candidate.key]) for candidate in sendable if candidate.key in self.scores]
        if any(one.by == rerank.BY_MODEL for _, one in scored):
            scored.sort(key=lambda pair: -pair[1].score)
        return [self._item(candidate.hit, one.score) for candidate, one in scored]

    def _item(self, hit: Hit, score: float) -> ContextItem:
        item = ContextItem(index=hit.index, id=hit.id, version=hit.version, text=hit.text, score=score,
                           data_class=hit.data_class, evidence_refs=hit.evidence_refs, cite=search.cite_of(hit),
                           stale=hit.meta.get("stale") is True, private=hit.sensitivity == "private_only",
                           meta=dict(hit.meta), trail=list(hit.trail))
        item.tokens = tokens_of(prompts.item_label(item)) + tokens_of(hit.text) + self.cfg.item_overhead_tokens
        return item

    def _fit(self, ranked: Sequence[ContextItem], n: int) -> list[ContextItem]:
        since = self.clock()
        result = fit(ranked, self.ceiling - self.history.tokens - self.files_tokens, self.parts, cfg=self.cfg)
        self.items = result.kept
        self.over_budget = {item.key for item in result.over_budget}
        self._step(n, "fit", since)
        self._emit("memory.fit", n, kept=len(result.kept), over_budget=len(result.over_budget),
                   tokens=result.tokens)
        return result.kept

    def _debug_round(self, n: int, plan: MemoryPlan, lists: Sequence[RankedList], merged: Sequence[Candidate],
                     dropped: Sequence[Key], scored: Sequence[rerank.Scored], covered_parts: Sequence[bool],
                     is_enough: bool) -> None:
        """Queries and texts, for a trace view. Only when the caller asked for it."""
        if self.debug is None:
            return
        self.debug["rounds"].append({
            "round": n,
            "plan": {**plan.to_log(), "queries": list(plan.queries)},
            "lists": [{"index": r.index, "query": r.query, "way": r.way, "ids": [h.id for h in r.hits]} for r in lists],
            "merged": [{"index": c.hit.index, "id": c.hit.id, "score": c.rrf} for c in merged],
            "dropped": [{"index": index, "id": id_, "reason": self.left_out[(index, id_)]} for index, id_ in dropped],
            "scored": [{"index": s.candidate.hit.index, "id": s.candidate.hit.id, "score": s.score,
                        "text": s.candidate.hit.text} for s in scored],
            "kept": [[item.index, item.id] for item in self.items],
            "covered": list(covered_parts),
            "enough": is_enough,
        })

    # --- step 10: package and log -------------------------------------------------------------

    async def open_originals(self) -> None:
        """A top memory that is thin gets its original words, through the evidence link, if they fit
        (guide p15). It then says what the original says, so it takes the higher of the two labels."""
        thin = [item for item in self.items
                if item.index == "memories" and item.evidence_refs and item.score >= self.cfg.enough_top_score
                and tokens_of(item.text) <= self.cfg.thin_item_tokens][:max(self.cfg.max_originals, 0)]
        found = await asyncio.gather(*(self._original(item) for item in thin))
        left = self.ceiling - self.history.tokens - self.files_tokens - sum(item.tokens for item in self.items)
        for item, original in zip(thin, found):
            text = cut_to_tokens(" ".join(original.text.split()), self.cfg.original_max_tokens) if original else ""
            cost = tokens_of(text) + self.cfg.item_overhead_tokens
            if text and cost <= left:
                item.original = text
                item.data_class = max(item.data_class, parse_data_class(original.data_class))
                item.private = item.private or original.sensitivity == "private_only"
                item.tokens += cost
                left -= cost

    async def _original(self, item: ContextItem) -> Optional[Original]:
        """The original, if this reader and this model path may have it. It carries its own label: the
        message behind a harmless short memory can say more than the memory does."""
        try:
            found = await within(lambda: self.memory.open_evidence(item.evidence_refs[0], self.scope),
                                 self._work_left())
        except Exception:                 # the short memory still stands on its own
            self._fallback(FALLBACK_EVIDENCE)
            return None
        if not isinstance(found, Original) or not isinstance(found.text, str):
            return None
        above = parse_data_class(found.data_class) > min(self.model.max_data_class, self.scope.ceiling)
        private = found.sensitivity == "private_only" and (self.model.external or self.scope.reader != "main_chat")
        return None if above or private else found

    def _omitted(self) -> Omitted:
        """What was left out, as counts of distinct rows. The port's own counts are a lower bound."""
        reasons: Counter[str] = Counter(self.left_out.values())
        reasons[OMIT_BUDGET] += len(self.over_budget)
        reasons.update(self.files_omitted)
        for counts in self.port_omitted.values():
            reasons.update(counts)
        omitted = Omitted()
        for reason in OMIT_REASONS:
            omitted.add(reason, reasons.get(reason, 0))
        return omitted

    def _unread(self) -> list[str]:
        """What could not be read, as codes: "nothing found" must never hide a store that was down."""
        answered = {ranked.index for ranked in self.lists}
        failed = [index for index in INDEXES if search.FALLBACK_INDEX + index in self.log.fallbacks]
        codes = [f"{index}:part" if index in answered else index for index in failed]
        codes += [code for name, code in UNREAD_CODES.items() if name in self.log.fallbacks + self.log.refusals]
        return codes + (["time"] if self.log.out_of_time else [])

    def _withheld(self) -> dict[str, int]:
        """How many rows fit the question and may not go to this reader or this model path. Whether a row
        fits is worked out by rule, since no model may see it: it holds a part of the question, and no
        item that was given holds more of that part. While a part has no answer, a row that is close in
        meaning counts too, and so do the port's own counts, which say nothing about fit."""
        def held(part: str, text: str) -> float:
            return textutil.overlap(part, text, self.cfg.stopwords)

        given = [f"{item.cite} {item.text}" for item in self.items]
        to_beat = {part: max([self.cfg.cover_min_overlap, *(held(part, text) for text in given)]) for part in self.parts}
        answered = all(covered(self.parts, self.items, cfg=self.cfg))
        fits: Counter[str] = Counter()
        for candidate in self.blocked:
            text = search.passage_of(candidate.hit)
            if any(held(part, text) >= least for part, least in to_beat.items()) or (
                    not answered and candidate.similarity >= self.cfg.enough_top_score):
                fits[self.left_out[candidate.key]] += 1
        if not answered:
            fits[OMIT_CEILING] = sum(counts.get(OMIT_CEILING, 0) for counts in self.port_omitted.values())
        return {reason: fits[reason] for reason in OMIT_REASONS if fits[reason] and reason != OMIT_IN_RECENT}

    async def _disclose(self) -> str:
        """Write the disclosure row and return its id, or "" when it could not be written."""
        try:
            row = await within(lambda: self.memory.record_disclosure(
                self.scope, self.log.request_id, [item.key for item in self.items]), self.deadline.left())
        except Exception:
            return ""
        return row if isinstance(row, str) else ""

    async def package(self) -> ContextPackage:
        since = self.clock()
        package = ContextPackage(
            items=self.items, omitted=self._omitted(), history=self.history, files=self.files,
            token_estimate=self.history.tokens + self.files_tokens + sum(item.tokens for item in self.items),
            ceiling_tokens=self.ceiling, unread=self._unread(), withheld=self._withheld(), log=self.log,
            debug=self.debug)
        package.disclosure_id = await self._disclose()
        if not package.disclosure_id:     # fail closed: what was not written down is not disclosed
            self.log.refusals.append(REFUSAL_NOT_DISCLOSED)
            self.log.out_of_time = self.log.out_of_time or self.deadline.left() <= 0
            package = ContextPackage(ceiling_tokens=self.ceiling, log=self.log,
                                     unread=["time" if self.deadline.left() <= 0 else "disclosure"])
        self._finish_log(package)
        self._step(self.log.rounds, "package", since)
        self._emit("memory.package", self.log.rounds, items=len(package.items), tokens=package.token_estimate,
                   ceiling=self.ceiling, omitted=package.omitted.count, disclosed=bool(package.disclosure_id),
                   ms=self._ms(self.started))
        return package

    def _finish_log(self, package: ContextPackage) -> None:
        """Ids, times, counts and the numbers chosen for this question. Never text."""
        log = self.log
        log.item_ids = [item.key for item in package.items]
        chosen = Counter(item.index for item in package.items)
        log.counts = {index: {"found": len(self.found.get(index, ())), "chosen": chosen.get(index, 0)}
                      for index in INDEXES if index in self.found}
        log.numbers = {
            "queries": max((len(p.queries) for p in self.plans), default=0),
            "k": max((p.k for p in self.plans), default=0),
            "rounds": log.rounds,
            "indexes": [index for index in INDEXES if any(index in p.indexes for p in self.plans)],
            "spaces": [space for space in SPACES if any(space in p.spaces for p in self.plans)],
            "weights": dict(self.plans[-1].weights) if self.plans else {},
            "history_tokens": package.history.tokens,
            "history_turns": len(package.history.recent),
            "items": len(package.items),
            "tokens": package.token_estimate,
            "ceiling": self.ceiling,
            "searches": self.searches,
            "reranked": self.reranked,
        }
        log.total_ms = self._ms(self.started)


async def build_context(question: str, scope: AccessScope, model: ModelInfo, chat: Optional[ChatRef] = None,
                        ceiling_tokens: Optional[int] = None, *, memory: MemoryPort, router: Optional[Router],
                        settings: Optional[Settings] = None, plan_id: Optional[str] = None,
                        indexes: Optional[Iterable[str]] = None, recent: Iterable[Turn] = (),
                        fixed_prompt_tokens: Optional[int] = None, request_id: Optional[str] = None,
                        clock: Callable[[], float] = time.monotonic, on_event: Optional[Callable[..., Any]] = None,
                        debug: bool = False, time_limit_s: Optional[float] = None) -> ContextPackage:
    """The context for one question, for one reader.

    `scope` says who is asking and is built by the server. `model` is the model path the answer will
    take: it gives the window and what the path may receive. `ceiling_tokens`, `indexes` and
    `time_limit_s` can only narrow. `recent` are turns the caller sends to the model itself (a buddy's conversation): a
    memory that only repeats one of them is left out. `router=None` means the model service is off
    and the rules do the work. With `debug` the package also carries queries and texts for a trace
    view; never switch it on where the data is real.

    Never raises for a slow or failing store or model: `package.unread` and `package.withheld` say what is
    missing, and `package.log` says which fallbacks and refusals applied."""
    cfg = (settings or DEFAULTS).retrieval
    request = _Request(question if isinstance(question, str) else "", scope, model, chat, memory=memory, router=router,
                       cfg=cfg, recent=recent, request_id=request_id, clock=clock, on_event=on_event, debug=debug,
                       time_limit_s=time_limit_s)
    narrow = None if indexes is None else frozenset([indexes] if isinstance(indexes, str) else indexes)
    if request.set_budget(ceiling_tokens, plan_id, fixed_prompt_tokens):
        await request.load_history(narrow)
        await request.search_rounds(narrow)
        await request.open_originals()
    return await request.package()
