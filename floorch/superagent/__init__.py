"""Super-Agent orchestration: pick the buddy for a request, run it, compose several buddies for
one question. Follows the buddy baseline v1.3 (11.3, 12) and its part V (24), proposed v1.4.
FloBrain is always in the middle: every buddy is reached through the BuddyPort."""
from .compose import compose_answer, handoff_summary, run_steps
from .routing import correct, route, usable
from .runner import USER_MESSAGES, run_buddy

__all__ = ["route", "correct", "usable", "run_buddy", "run_steps", "compose_answer", "handoff_summary",
           "USER_MESSAGES"]
