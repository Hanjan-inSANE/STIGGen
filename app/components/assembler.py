"""VER-06, ADM-06: Assembly templates (no LLM). Passed candidate → seven FINALIZE fields (title, discussion, check_commands[], finding_statement, fix_commands[],
severity, cci[]) and rule body (title, discussion, check text, fix text, severity, CCI). Excludes precondition."""
import json

# ADM-06: FINALIZE request fields; editable individually except severity and CCI.
FINALIZE_FIELDS: tuple[str, ...] = ("title", "discussion", "check_commands", "finding_statement", "fix_commands", "severity", "cci")
IMMUTABLE_FIELDS: tuple[str, ...] = ("severity", "cci")


def discussion_errors(value) -> list[str]:
    """GEN-13/VER-06/07: Require prose rather than a serialized stage response; do not infer security meaning."""
    if not isinstance(value, str) or not value.strip():
        return ["discussion must be a nonempty English security explanation"]
    text = value.strip()
    if text.startswith("```") and text.endswith("```"):
        return ["discussion must be prose, not a fenced program or serialized response"]
    try:
        json.loads(text)
    except (ValueError, TypeError):
        return []
    return ["discussion must explain the accepted implementation and security consequence, not contain a serialized JSON value"]


def finalize_fields(candidate_title: str, discussion: str, check_commands: list, finding_statement: str, fix_commands: list, srg_rule: dict, *, allow_empty_discussion: bool = False) -> dict:
    """VER-06: title = candidate_title; discussion = GEN-13; check/fix = final command text lists without marks; severity/CCI = SRG rule. No precondition."""
    errors = [] if allow_empty_discussion and discussion == "" else discussion_errors(discussion)
    if errors:
        raise ValueError("invalid discussion: " + "; ".join(errors))
    return {
        "title": candidate_title,
        "discussion": discussion,
        "check_commands": [str(t) for t in check_commands],
        "finding_statement": finding_statement,
        "fix_commands": [str(t) for t in fix_commands],
        "severity": srg_rule.get("severity"),
        "cci": list(srg_rule.get("cci") or []),
    }


def check_text(check_commands: list, finding_statement: str) -> str:
    """VER-06 (revision 20): Check commands in order, one per line, followed by a blank line and finding_statement."""
    return "\n".join(check_commands) + "\n\n" + finding_statement


def fix_text(fix_commands: list) -> str:
    """VER-06 (revision 20): Fix command texts in order, one per line."""
    return "\n".join(fix_commands)


def rule_body(fields: dict) -> dict:
    """VER-06: FINALIZE fields → finalized rule body {title, discussion, check_text, fix_text, severity, cci}."""
    return {
        "title": fields["title"],
        "discussion": fields["discussion"],
        "check_text": check_text(fields["check_commands"], fields["finding_statement"]),
        "fix_text": fix_text(fields["fix_commands"]),
        "severity": fields["severity"],
        "cci": list(fields["cci"]),
    }
