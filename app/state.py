"""GEN-15, ADM-05: Candidate/rule/run status enums and candidate transitions, copied manually and exactly from docs/req/elements.json enums.
tools/check_elements.py compares them to the source. Only transition() in this module performs state transitions (CLAUDE.md §2)."""

# All list-valued elements.json enums, in the same order (candidate_transitions appears below as TRANSITIONS).
ENUMS: dict[str, list[str]] = {
    "operator": ["eq", "ne", "ge", "le", "gt", "lt", "contains", "not_contains", "exists", "not_exists", "matches"],
    "value_type": ["int", "string", "bool", "octal"],
    "persistence": ["persistent", "runtime"],
    "extract_kind": ["regex", "line", "json_path", "exit_code", "whole"],
    "purpose": ["check", "fix", "probe"],
    "exec_status": ["ok", "timed_out", "unclassified"],
    "job_status": ["done", "denied", "connection_failed"],
    "job_kind": ["execute"],
    "step_name": ["check", "fix", "probe"],
    "stopped_at": [],
    # ADM-05: Every selected source rule ends with a completed or failed candidate set.
    "rule_state": ["OPEN", "DONE", "FAILED"],
    # GEN-15: Candidate statuses.
    "candidate_state": ["ASSEMBLE", "AWAITING_FINALIZE", "FINALIZED", "FAILED"],
    "run_state": ["RUNNING", "PAUSED", "COMPLETED"],
    "approval_kind": ["COMMAND", "FINALIZE"],
    "record_kind": ["evidence", "execution", "activity", "version", "agent_call"],
    "stage": [
        "planning",
        "reviewing_scopes",
        "writing_check",
        "observing",
        "writing_fix",
        "reviewing_before_fix",
        "executing_fix",
        "rechecking",
        "reviewing_after_fix",
        "recovering",
        "generating_syntax",
        "checking_syntax",
        "adjusting_syntax",
        "checking_semantic",
        "adjusting",
        "generating",
        "generating_rule",
        "finalized",
        "failed",
        "finalize",
        "bootstrap",
        "watch",
        "index",  # SR-01 (revision 16): Indexing evidence records include skipped files.
    ],
    "component": ["generator", "verifier", "skill_manager", "search"],
    "event_type": [
        "candidate_failed",
        "rule_failed",
        "rule_finalized",
        "scope_rejected",
        "scope_missing",
        "verifier_failed",
        "execution_failed",
    ],
    "event_kind_from_execution": ["step_exec_failed", "step_unclassified", "job_denied"],
    "version_tool": ["search", "skill:generator", "skill:verifier", "skill:skill_manager"],
    "sm_state": ["waiting", "watching", "modifying"],
    "search_config_items": ["source_weights", "exclude_sources", "default_k", "rerank"],
}

# GEN-15: Transitions match elements.json candidate_transitions. "*(non-terminal)" means any nonterminal status.
WILDCARD_NON_TERMINAL = "*(non-terminal)"
TRANSITIONS: list[tuple[str, str]] = [
    ("ASSEMBLE", "AWAITING_FINALIZE"),
    ("AWAITING_FINALIZE", "FINALIZED"),
    (WILDCARD_NON_TERMINAL, "FAILED"),
]

# GEN-15: Terminal statuses are FINALIZED and FAILED; neither has outgoing transitions.
TERMINAL_CANDIDATE_STATES: tuple[str, ...] = ("FINALIZED", "FAILED")


class TransitionError(ValueError):
    """GEN-15: Attempted an unauthorized transition."""


def is_terminal(state: str) -> bool:
    """GEN-15: Whether a candidate status is terminal."""
    return state in TERMINAL_CANDIDATE_STATES


def can_transition(src: str, dst: str) -> bool:
    """GEN-15: Whether a transition is in the table. Unknown statuses, transitions out of terminal statuses, and unlisted transitions return False."""
    states = ENUMS["candidate_state"]
    if src not in states or dst not in states:
        return False
    if is_terminal(src):
        return False
    for a, b in TRANSITIONS:
        if b != dst:
            continue
        if a == src or a == WILDCARD_NON_TERMINAL:
            return True
    return False


def transition(src: str, dst: str) -> str:
    """GEN-15: Return the new candidate status for an allowed transition; otherwise raise TransitionError. Only code transitions status; no direct assignment."""
    if not can_transition(src, dst):
        raise TransitionError(f"candidate transition not allowed: {src!r} -> {dst!r}")
    return dst
