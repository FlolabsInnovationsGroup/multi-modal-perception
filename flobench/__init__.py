"""FloBench: benchmark real LLMs through a LiteLLM proxy and write FloRouter's score table.

See flobench/SPEC.md (binding) and flobench/README.md (how to run).
"""
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
ITEMS_DIR = PACKAGE_DIR / "items"
RUNS_DIR = PACKAGE_DIR / "runs"

TASK_TYPES = (
    "summarise",
    "extraction",
    "code_generation",
    "code_review",
    "qa",
    "reasoning",
    "writing",
    "translation",
)
DIFFICULTIES = ("easy", "hard")
CASE_CLASSES = ("typical", "edge")
EDGE_KINDS = (
    "boundary",
    "ambiguous",
    "adversarial_instruction",
    "long_input",
    "noisy_input",
    "multilingual",
    "format_strict",
    "contradictory",
    "trivial_or_empty",
    "numeric_precision",
    "rare_domain",
    "multi_step_trap",
    "unit_trap",
)
SOURCES = ("synthetic", "flolabs_real")
