"""Every number FloOrch's memory and Super-Agent orchestration uses, in one place.

Functions hold no constants: they read these settings (Memory implementation guide, p21).

Two kinds of value live here, and each field says which it is:

  [doc]    a value written in the architecture documents (Memory implementation guide and
           Memory changes of 21 Dec 2026; Buddy baseline v1.3 with part V, proposed v1.4).
  [start]  a FloOrch start value the documents leave open. It is a guess to be tuned on the
           question set or set by product, never a decision.

The retrieval numbers are upper limits: the orchestrator picks the real numbers for each
question. Any field with a plain type can be overridden by an environment variable named
after the group prefix and the field, for example RETRIEVAL_MAX_QUERIES=3.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from typing import Any, Mapping


@dataclass(frozen=True)
class RetrievalSettings:
    """The memory orchestrator. Env prefix: RETRIEVAL_."""

    # --- upper limits, guide p8 ----------------------------------------------------------
    max_queries: int = 5                 # [doc] most queries in one round
    k_per_search: int = 40               # [doc] rows from each search
    rrf_k: int = 60                      # [doc] merge constant
    rerank_top: int = 40                 # [doc] candidates sent to the reranker
    max_rounds: int = 3                  # [doc] search rounds
    time_budget_ms: int = 8000           # [doc] whole pipeline
    answer_room: float = 0.25            # [doc] share of the model's window kept for the answer

    # --- plan call, guide p9 and p18 -----------------------------------------------------
    plan_timeout_s: float = 1.5          # [doc] one small model call
    plan_max_tokens: int = 300           # [doc] about 300 tokens out
    plan_recent_turns: int = 4           # [start] turns shown to the plan call, so that it can resolve "it"
    plan_turn_chars: int = 400           # [start] each of them cut to this
    max_rewrites: int = 4                # [doc] up to four rewrites after the question as typed
    short_lookup_words: int = 4          # [doc] four words or fewer: one query, no rewrite
    max_query_chars: int = 300           # [start] a rewrite longer than this is dropped
    question_max_chars: int = 2000       # [start] a longer question is cut to its start and end for planning,
    #                                              searching and reranking; the answer still gets all of it

    # --- reranker, guide p11 -------------------------------------------------------------
    rerank_timeout_s: float = 2.5        # [doc]
    rerank_text_tokens: int = 300        # [doc] each text is cut to about 300 tokens
    rerank_max_tokens: int = 900         # [start] room for the score list of 40 candidates
    rerank_min_coverage: float = 0.5     # [start] fewer scores than this share: keep the merge order

    # --- chat history, guide p11 and p16 -------------------------------------------------
    recent_turns_kept: int = 4           # [doc] the last four turns are always kept
    history_page: int = 8                # [start] turns read per page, newest first
    history_max_pages: int = 10          # [start] pages read for one question at most, usable or not
    history_recent_share: float = 0.30   # [start] share of the ceiling recent turns may fill
    history_summary_share: float = 0.10  # [start] share of the ceiling summaries may fill

    # --- the dynamic variables the documents leave open ----------------------------------
    k_lookup: int = 10                   # [start] rows per search for a short or exact lookup
    k_default: int = 20                  # [start] rows per search for an ordinary question
    keyword_weight_exact: float = 2.0    # [start] merge weight of keyword lists when the question
    #                                              holds an id, a code or quoted text ("weights:
    #                                              per question", changes p2); otherwise 1.0
    score_floor: float = 0.20            # [start] fit keeps items scoring at least this
    relative_floor: float = 0.40         # [start] ... and at least this share of the top score,
    #                                              or the best hit for a part of the question
    enough_top_score: float = 0.60       # [start] "enough" rule: the top score to reach
    cover_min_overlap: float = 0.50      # [start] "enough" rule: share of a part's content words
    #                                              an item must hold to cover that part
    exact_first: int = 20                # [start] so many rows that hold an id, a code or a quoted text of the question
    #                                              are scored before their turn. Not all 40 places, because a
    #                                              question may ask for something else too
    cover_all_words: int = 2             # [start] ... and all of them when the part has only this many
    cover_min_score: float = 0.50        # [start] ... from this score on: "about the same thing and helps",
    #                                              as the reranker is told
    min_round_ms: int = 1200             # [start] do not start another round with less time left
    item_overhead_tokens: int = 12       # [start] tokens of the header line of one item
    thin_item_tokens: int = 25           # [start] a top memory this short is "thin" (guide p15)
    max_originals: int = 2               # [start] originals opened through the evidence link
    original_max_tokens: int = 200       # [start] each opened original is cut to this

    # --- ceilings, guide p11 -------------------------------------------------------------
    fixed_prompt_tokens: int = 400       # [start] the fixed prompt taken off the window
    website_cap_tokens: int = 1500       # [start] the website chat keeps one fixed cap; product sets it
    default_context_window: int = 8000   # [start] for a model whose window is unknown
    plan_caps: Mapping[str, int] = field(default_factory=lambda: {
        "free": 2000, "pro": 8000, "team": 16000})   # [start] caps per plan_id; product sets the values

    # --- how the two control calls are routed through FloRouter --------------------------
    control_mode: str = "eco"            # [start] cheapest model that clears the bar
    control_task_type: str = "reasoning"
    control_difficulty: str = "easy"

    # --- rule words: tune here, never inside a function ----------------------------------
    own_words: tuple[str, ...] = (       # [start] a question with one of these is about the user or their team, so it is
        #                                  looked up even when the plan call says that nothing needs looking up
        "my", "mine", "our", "ours", "we", "us")
    self_words: tuple[str, ...] = ("i", "me", "myself")      # [start] ... and so is a question in the first person
    all_words: tuple[str, ...] = (       # [start] a question with one of these asks for all of something: every search brings
        #                                  back as many rows as it may, and the reader is told when there may be more
        "all", "every", "each", "everything", "everyone", "everybody", "list", "how many", "total")
    whole_text_words: tuple[str, ...] = (     # [start] with one of these, a request that names a file of the chat is about
        #                                       the whole of it, and not about something that stands in it
        "summarise", "summarize", "summary", "translate", "translation", "proofread", "overview", "outline", "gist", "tldr",
        "main points", "key points", "main ideas", "whole", "entire")
    file_words: tuple[str, ...] = (      # [start] what a file of the chat is called when it is not named
        "file", "files", "document", "documents", "attachment", "attachments", "attached", "upload", "uploaded", "pdf")
    past_cues: tuple[str, ...] = (
        "earlier", "before", "last time", "previously", "we discussed", "we talked", "you said",
        "i said", "i told you", "i mentioned", "remind me what", "as i said", "again", "ago")
    request_cues: tuple[str, ...] = (    # [start] a sentence that opens with one of these asks for something
        "what", "who", "whom", "whose", "when", "where", "why", "how", "which", "is", "are", "was", "were", "do",
        "does", "did", "can", "could", "should", "would", "will", "has", "have", "had", "tell", "show", "find",
        "give", "get", "list", "summarise", "summarize", "explain", "write", "remind", "check", "compare", "look",
        "help", "make", "draft", "send", "ask", "prepare", "plan", "let", "translate", "calculate", "measure",
        "schedule", "book", "order", "cancel", "add", "create", "change", "update", "remove", "delete", "move", "set",
        "reserve", "invite", "share", "email", "mail", "call", "rewrite", "improve", "fix", "review", "suggest", "recommend",
        "describe", "reply", "answer", "respond", "count", "sort", "choose", "pick", "estimate", "search", "whats", "whos", "hows", "wheres", "whens")
    answer_wishes: tuple[str, ...] = (   # [start] a clause that opens with one of these is about the form of
        #                                  the answer ("... and keep it short"), not one more question
        "keep", "be", "use", "answer", "reply", "respond", "format", "thanks", "thank")
    back_words: tuple[str, ...] = (      # [start] words that point at something said in an earlier turn
        "it", "its", "that", "this", "those", "these", "them", "they", "he", "him", "his", "she", "her", "one",
        "ones", "other", "same", "there", "then")
    small_talk: tuple[str, ...] = (      # [start] a message of only these words needs nothing looked up
        "hi", "hello", "hey", "thanks", "thank", "bye", "goodbye", "ok", "okay", "great", "cool", "nice", "perfect",
        "good", "morning", "afternoon", "evening", "night", "sure", "welcome", "got", "much", "very", "well", "done",
        "see", "later", "sorry", "right", "fine", "lot", "lots", "never", "mind", "thx", "ty", "cheers", "alright", "awesome",
        "wow", "haha", "lol", "gn", "nvm", "forget", "hm", "hmm")
    recall_words: tuple[str, ...] = (    # [start] a question with one of these is about what was agreed or said, which the
        #                                  memory knows, whatever its subject is
        "agree", "agreed", "agreement", "approve", "approved", "decide", "decided", "decision", "decisions", "discuss", "discussed",
        "promise", "promised", "say", "says", "said", "told", "mention", "mentioned")
    stopwords: tuple[str, ...] = (
        "a", "an", "the", "and", "or", "but", "if", "then", "so", "of", "to", "in", "on", "at", "by",
        "for", "from", "with", "about", "as", "into", "is", "are", "was", "were", "be", "been", "am",
        "do", "does", "did", "have", "has", "had", "can", "could", "should", "would", "will", "shall",
        "may", "might", "must", "i", "me", "my", "mine", "we", "us", "our", "you", "your", "it", "its",
        "this", "that", "these", "those", "there", "here", "what", "which", "who", "whom", "when",
        "where", "why", "how", "please", "tell", "know", "need", "want", "get", "any", "some", "also",
        "not", "no", "yes", "just", "now", "ca", "wo", "something", "anything", "everything", "someone", "anyone",
        "thing", "things", "than", "since", "sure", "really", "else")
    package_reserve_ms: int = 500        # [start] kept back from the rounds so the disclosure row can still be written


@dataclass(frozen=True)
class SuperAgentSettings:
    """Routing to buddies, running them, composing them. Env prefix: SUPERAGENT_."""

    max_buddy_hops: int = 3              # [doc] at most 3 buddy hops per request (11.3, 24.1)
    request_budget_s: float = 60.0       # [doc] user request, shell to answer (8)
    tool_timeout_s: float = 45.0         # [doc] gateway to buddy, sync tool (8, 11.2)
    model_call_timeout_s: float = 30.0   # [doc] one model call (8)
    lookup_timeout_s: float = 5.0        # [doc] a lookup: read-only, no model call, 5 s (24.1)

    route_threshold: float = 0.45        # [start] below it, stay in general chat (11.3 names no value)
    route_close_margin: float = 0.08     # [start] top two this close: one cheap confirm call
    suggest_threshold: float = 0.32      # [start] below route_threshold but above this: general chat
    #                                              answers and the buddy is only suggested
    confirm_timeout_s: float = 3.0       # [start] the confirm call's own limit
    confirm_max_tokens: int = 300        # [start]
    confirm_candidates: int = 3          # [start] buddies shown to the confirm call
    confirm_examples: int = 6            # [start] example messages shown of each of them
    confirm_earlier_chars: int = 600     # [start] what is shown of the message that a follow-up follows
    follow_up_max_words: int = 10        # [start] a message this short that points back may be a follow-up
    conversation_tokens: int = 800       # [start] "the call carries the last turns within a token budget" (4.2)
    handoff_tokens: int = 200            # [start] a summary that crosses to another buddy (24.3)
    compose_part_tokens: int = 600       # [start] each buddy's part, as the one answer's writer sees it
    ask_min_overlap: float = 0.50        # [start] an ask worded by the confirm call takes the parts of the message
    #                                              of which it holds at least this share of the words
    answer_max_tokens: int = 1500        # [start] output cap of an answer written by the Super-Agent
    compose_max_parallel: int = 3        # [start] composed buddy steps running at once
    answer_reserve_s: float = 10.0       # [start] kept back from the steps before an answer so that it can still
    #                                              be written: three 45 s hops do not fit one 60 s request in a row
    stand_in_s: float = 18.0             # [start] kept back from a buddy that the router picked, so that general chat can
    #                                              still look things up and answer when that buddy hangs

    units: tuple[tuple[str, ...], ...] = (   # [start] names of the same unit, for the number check on a written answer. A
        #                                  unit that is missing here is still kept apart from every other word
        ("%", "percent", "per cent"), ("point", "points"), ("times", "x"), ("rep", "reps", "repetition", "repetitions"),
        ("sd", "sds", "standard deviation", "standard deviations"),
        ("bpm", "beats per minute", "beats a minute", "beats/min", "beats"), ("hz", "hertz"),
        ("ms", "millisecond", "milliseconds"), ("second", "seconds", "sec", "secs", "s"), ("minute", "minutes", "min", "mins"),
        ("hour", "hours", "h", "hr", "hrs"), ("day", "days"), ("night", "nights"), ("week", "weeks"), ("month", "months"),
        ("year", "years"), ("km", "kilometre", "kilometres", "kilometer", "kilometers"), ("km/h", "kmh", "kph"),
        ("mile", "miles", "mi"), ("m", "metre", "metres", "meter", "meters"), ("foot", "feet", "ft"),
        ("cm", "centimetre", "centimetres", "centimeter", "centimeters"),
        ("mm", "millimetre", "millimetres", "millimeter", "millimeters"),
        ("m2", "m\u00b2", "sqm", "square metre", "square metres", "square meter", "square meters"),
        ("kg", "kilo", "kilos", "kilogram", "kilograms"), ("g", "gram", "grams"), ("mg", "milligram", "milligrams"),
        ("mcg", "\u00b5g", "\u03bcg", "microgram", "micrograms"), ("lb", "lbs"), ("l", "litre", "litres", "liter", "liters"),
        ("ml", "millilitre", "millilitres", "milliliter", "milliliters"), ("kcal", "kilocalorie", "kilocalories"),
        ("\u00b0", "degree", "degrees"), ("\u00b0c", "degrees celsius", "celsius"),
        ("\u00b0f", "degrees fahrenheit", "fahrenheit"), ("euro", "euros", "eur", "\u20ac"), ("dollar", "dollars", "usd", "$"),
        ("pound", "pounds", "gbp", "\u00a3"), ("rupee", "rupees", "pkr", "inr", "\u20a8", "\u20b9"), ("lira", "liras", "try", "\u20ba"))
    after_numbers: tuple[str, ...] = (       # [start] words that may follow a number and are not its unit, beside the stopwords
        #                                  ("58 while resting"). "-ed" stands for every word that ends like this
        "-ed", "-ing", "-ly", "st", "nd", "rd", "th", "above", "below", "over", "under", "higher", "lower", "more", "less", "fewer",
        "up", "down", "versus", "vs", "against", "instead", "rather", "after", "before", "during", "while", "until", "between",
        "within", "without", "per", "each", "every", "via", "across", "through", "around", "near", "off", "out", "because",
        "although", "though", "however", "whereas", "today", "yesterday", "tomorrow", "tonight", "again", "already", "still",
        "always", "ago", "later", "earlier", "last", "next", "both", "all", "even", "too", "very", "overall", "altogether",
        "together", "alone", "means", "shows", "suggests", "indicates", "remain", "remains", "stay", "stays", "looks", "seems",
        "appears", "counts", "fits", "stands", "lies", "falls", "fell", "rises", "rose", "comes", "came", "goes", "went", "gone",
        "gives", "given", "makes", "made", "leaves", "left", "needs", "takes", "taken", "done", "read", "paid", "spent", "sold",
        "sent", "lost", "won", "kept", "held", "shown")

    control_mode: str = "eco"            # [start] the confirm call: "one cheap model call" (11.3)
    control_task_type: str = "reasoning"
    control_difficulty: str = "easy"


@dataclass(frozen=True)
class PipelineSettings:
    """One request, end to end. Env prefix: FLOORCH_."""

    split_min_words: int = 40            # [start] a message this long may be split into subtasks
    split_budget_s: float = 600.0        # [start] a split task is a job, not a chat turn: its own time limit
    split_call_timeout_s: float = 120.0  # [start] one agent's answer inside a split task: longer than a chat answer
    max_subtasks: int = 8                # [start] as in the task splitter
    worker_context_tokens: int = 8000    # [start] as in the task splitter; less on a small window
    worker_answer_tokens: int = 4000     # [start] as in the task splitter; less on a small window
    review_tokens: int = 6000            # [start] what the integrator reads of the parts, as in the task splitter
    pool_memory_share: float = 0.25      # [start] share of a worker's context for what FloBrain remembers
    pool_chat_share: float = 0.5         # [start] of that, what the last turns of the chat may take, so that a long one
    #                                              leaves room for the recalled items
    answer_max_tokens: int = 1500        # [start] output cap of a general-chat answer
    website_message_tokens: int = 1000   # [start] longest message of an anonymous website visitor. The cap of what is
    #                                              looked up (retrieval.website_cap_tokens) does not cover the message itself


@dataclass(frozen=True)
class Settings:
    retrieval: RetrievalSettings = field(default_factory=RetrievalSettings)
    superagent: SuperAgentSettings = field(default_factory=SuperAgentSettings)
    pipeline: PipelineSettings = field(default_factory=PipelineSettings)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        return cls(_group(RetrievalSettings, "RETRIEVAL_", env),
                   _group(SuperAgentSettings, "SUPERAGENT_", env),
                   _group(PipelineSettings, "FLOORCH_", env))


def _group(cls: type, prefix: str, env: Mapping[str, str]) -> Any:
    """Build one settings group, taking int, float, bool and str fields from the environment."""
    values: dict[str, Any] = {}
    defaults = cls()
    for f in fields(cls):
        raw = env.get(prefix + f.name.upper())
        if raw is None:
            continue
        default = getattr(defaults, f.name)
        try:
            if isinstance(default, bool):
                values[f.name] = raw.strip().lower() in ("1", "true", "yes", "on")
            elif isinstance(default, int):
                values[f.name] = int(raw)
            elif isinstance(default, float):
                values[f.name] = float(raw)
            elif isinstance(default, str):
                values[f.name] = raw
        except ValueError as exc:
            raise ValueError(f"{prefix}{f.name.upper()}={raw!r} is not a valid {type(default).__name__}") from exc
    return cls(**values)


DEFAULTS = Settings.from_env()         # read once, when FloOrch is loaded; a value that cannot be read stops it there
