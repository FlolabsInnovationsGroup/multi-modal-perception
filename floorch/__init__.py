"""FloOrch, the orchestrator: decides who answers a message and what to recall for it, and splits big
tasks into subtasks. Every model call goes through FloRouter. See docs/floorch/DESIGN.md."""
from .memory import build_context
from .orchestrator import RunResult, orchestrate
from .pipeline import handle_request, render_turn

__all__ = ["handle_request", "render_turn", "build_context", "orchestrate", "RunResult"]
