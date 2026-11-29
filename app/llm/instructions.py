"""Load stable role instructions separately from versioned reference skills."""
from pathlib import Path
from functools import lru_cache


SYSTEM_DIR = Path(__file__).resolve().parents[2] / "prompts" / "system"
ROLES = frozenset({"generator", "verifier", "skill_manager", "generator_42", "verifier_42", "skill_manager_42", "planner_5", "generator_5", "verifier_5", "skill_manager_5", "generator_51", "verifier_51", "skill_manager_51", "planner_6", "generator_6", "verifier_6", "skill_manager_6", "global_planner_7", "planner_7", "generator_7", "verifier_7", "skill_manager_7"})


@lru_cache(maxsize=len(ROLES))
def load_system(role: str) -> str:
    """Return the immutable role contract for a supported agent."""
    if role not in ROLES:
        raise ValueError(f"unknown agent role: {role}")
    text = (SYSTEM_DIR / f"{role}.md").read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"empty system prompt for {role}")
    return text
