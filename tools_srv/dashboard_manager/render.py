"""Render human-readable Dashboard Markdown from the complete structured record stream."""
from collections import Counter
from datetime import datetime, timezone

HUMAN_MD_MARKER = "<!-- dashboard-md-format: 2 -->"

def normalize_target(s) -> str:
    """ADM-08(c)/DM-02: Normalize targets by collapsing whitespace and lowercasing."""
    return " ".join(str(s if s is not None else "").split()).lower()


def record_effects(rec: dict) -> list:
    """DM-04: Read compact current effects or historical condition claims from one final record."""
    content = rec.get("content") if isinstance(rec.get("content"), dict) else {}
    state = content.get("target_state") if isinstance(content.get("target_state"), dict) else {}
    effects = state.get("effects")
    if isinstance(effects, list):
        return [{"id": f"effect-{index}", "target": item.get("target"), "value": item.get("value")}
                for index, item in enumerate(effects, 1) if isinstance(item, dict)]
    return [item for item in state.get("conditions") or [] if isinstance(item, dict)]


def finalized_conditions(records: list) -> list:
    """ADM-08(c): All finalized resource/value claims for cross-rule conflict screening."""
    out = []
    for rec in records:
        if rec.get("kind") != "evidence" or rec.get("event_type") != "rule_finalized":
            continue
        content = rec.get("content") if isinstance(rec.get("content"), dict) else {}
        for c in record_effects(rec):
            out.append({"rule": rec.get("rule"), "stig_id": content.get("stig_id"), "condition_id": c.get("id"),
                        "target": c.get("target"), "value": c.get("value"), "record_id": rec.get("record_id")})
    return out


def conflict_pairs(records: list) -> list:
    """ADM-08(c)/DM-04: Condition pairs with exactly matching normalized targets but different values -> [{a, b}]."""
    conds = finalized_conditions(records)
    pairs = []
    for i in range(len(conds)):
        for j in range(i + 1, len(conds)):
            a, b = conds[i], conds[j]
            if normalize_target(a["target"]) == normalize_target(b["target"]) and str(a["value"]) != str(b["value"]):
                pairs.append({"a": a, "b": b})
    return pairs


def admin_conflict_pairs(records: list) -> list:
    """Build the Admin conflict shape from finalized records in one pass."""
    by_target, pairs = {}, []
    for rec in records:
        if rec.get("kind") != "evidence" or rec.get("event_type") != "rule_finalized":
            continue
        for cond in record_effects(rec):
            target = cond.get("target")
            for other, previous in by_target.get(target, []):
                if other["record_id"] == rec["record_id"] or previous.get("value") == cond.get("value"):
                    continue
                pairs.append({"a": {"rule": rec["rule"], "stig_id": rec["content"].get("stig_id"), "condition": cond},
                              "b": {"rule": other["rule"], "stig_id": other["content"].get("stig_id"), "condition": previous}})
            by_target.setdefault(target, []).append((rec, cond))
    return pairs


_HIDDEN_FIELDS = {
    "record_id", "candidate_id", "prior_unit_id", "unit_id", "chunk_id", "chunk_ids",
    "document_id", "job_id", "execution_job_ids", "reused_fix_job_id", "index_id",
    "source_event_id", "source_events", "event_id", "dashboard_ref", "raw_arguments",
    "source_references", "versions", "version", "pinned", "instruction", "limits",
    "previous_candidates", "previous_plan", "run", "rule", "rule_id", "candidate", "cursor",
    "next_cursor", "start", "end", "total_chars", "location", "score",
}
_FIELD_NAMES = {
    "srg_rule": "Source requirement", "srg_id": "SRG ID",
    "prior_matches": "Earlier rules", "prior_rule": "Earlier rule",
    "source": "Document", "scope": "Implementation scope",
    "rationale": "Reasoning", "target_effects": "Intended changes",
    "check_commands": "Check commands", "fix_commands": "Fix commands",
    "finding_statement": "Finding condition", "required_changes": "Required changes",
    "syntax_assessment": "Syntax assessment", "job_status": "Execution status",
    "stdout": "Standard output", "stderr": "Standard error", "exit": "Exit code",
}
_KO_FIELD_NAMES = {
    "srg_rule": "원본 보안 요구사항", "srg_id": "SRG ID",
    "prior_matches": "이전 규칙", "prior_rule": "이전 규칙 원문",
    "source": "문서", "scope": "구현 범위", "rationale": "판단 근거",
    "target_effects": "변경 목표", "check_commands": "확인 명령",
    "fix_commands": "수정 명령", "finding_statement": "위반 판정 조건",
    "required_changes": "필요한 수정", "syntax_assessment": "실행 결과 평가",
    "job_status": "실행 상태", "stdout": "표준 출력",
    "stderr": "오류 출력", "exit": "종료 코드",
}
_SEARCH_ACTIONS = {
    "catalog": "List source documents", "lookup_rules": "Find earlier rules",
    "sections": "List document sections", "read_section": "Read source section",
    "search": "Search documents", "plan_search": "Search documents",
    "fetch": "Read source passage",
}
_KO_SEARCH_ACTIONS = {
    "catalog": "문서 목록 조회", "lookup_rules": "이전 규칙 조회",
    "sections": "문서 목차 조회", "read_section": "원문 읽기",
    "search": "문서 검색", "plan_search": "문서 검색",
    "fetch": "문서 내용 읽기",
}
_KO_COMPONENT_NAMES = {
    "generator": "Generator", "verifier": "Verifier",
    "skill_manager": "Skill Manager", "search": "Search",
    "executor": "Executor",
}
_KO_STAGES = {
    "bootstrap": "초기 준비", "planning": "계획", "generating_syntax": "명령 작성",
    "checking_syntax": "명령 실행 확인", "adjusting_syntax": "명령 수정",
    "checking_semantic": "의미 검증", "adjusting": "후보 수정",
    "generating_rule": "규칙 본문 작성", "generating": "규칙 생성",
    "finalize": "최종 확정", "finalized": "확정", "failed": "실패",
}


def _time(value) -> str:
    if not value:
        return "-"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (AttributeError, ValueError):
        return str(value)


def _label(key: str, ko: bool = False) -> str:
    names = _KO_FIELD_NAMES if ko else _FIELD_NAMES
    return names.get(key, key.replace("_", " ").capitalize())


def _clean(value, key=None):
    """Remove machine identifiers and repeated control fields from the human export only."""
    if key in _HIDDEN_FIELDS:
        return None
    if isinstance(value, dict):
        return {k: cleaned for k, item in value.items()
                if (cleaned := _clean(item, k)) is not None}
    if isinstance(value, list):
        return [cleaned for item in value if (cleaned := _clean(item)) is not None]
    return value


def _append_fields(lines: list, value, depth: int = 0, ko: bool = False) -> None:
    """Write readable Markdown bullets while retaining the useful input and output text."""
    indent = "  " * depth
    if isinstance(value, dict):
        for key, item in value.items():
            if item is None or item == [] or item == {}:
                continue
            label = _label(key, ko)
            if isinstance(item, (dict, list)):
                lines.append(f"{indent}- **{label}**")
                _append_fields(lines, item, depth + 1, ko)
            else:
                _append_scalar(lines, label, item, indent)
    elif isinstance(value, list):
        for index, item in enumerate(value, 1):
            if isinstance(item, (dict, list)):
                lines.append(f"{indent}- **{index}**")
                _append_fields(lines, item, depth + 1, ko)
            else:
                _append_scalar(lines, str(index), item, indent)


def _append_scalar(lines: list, label: str, value, indent: str) -> None:
    text = "Yes" if value is True else "No" if value is False else str(value)
    if "\n" in text:
        lines.append(f"{indent}- **{label}:**")
        lines.extend(f"{indent}  > {part}" if part else f"{indent}  >" for part in text.splitlines())
    else:
        lines.append(f"{indent}- **{label}:** {text}")


def _search_output(content: dict) -> dict:
    results = content.get("results") or []
    if not isinstance(results, list):
        return {}
    if content.get("call") == "catalog":
        return {"documents_found": len(content.get("document_ids") or [])}
    titled = [{"title": item.get("title"), "source": item.get("source")}
              for item in results if isinstance(item, dict) and item.get("title")]
    if titled:
        return {"count": len(results), "earlier_rules": titled}
    sources = Counter(item["source"] for item in results
                      if isinstance(item, dict) and item.get("source"))
    return {"count": len(results),
            "documents": [f"{source} ({count})" for source, count in sources.items()]}


def _event(rec: dict, ko: bool = False):
    """Return action, input and output for one meaningful human-facing event."""
    kind = rec.get("kind")
    content = rec.get("content") or {}
    if kind == "agent_call" or (kind == "evidence" and
                               (content.get("stage_started") or "llm_usage" in content)):
        return None
    if kind == "evidence":
        raw_component = str(rec.get("component") or "system")
        component = _KO_COMPONENT_NAMES.get(raw_component, _label(raw_component, ko)) if ko else _label(raw_component)
        raw_stage = str(rec.get("stage") or "activity")
        stage = _KO_STAGES.get(raw_stage, _label(raw_stage, ko)) if ko else _label(raw_stage)
        if "call" in content:
            call = content["call"]
            actions = _KO_SEARCH_ACTIONS if ko else _SEARCH_ACTIONS
            action = f"{component}: {actions.get(call, _label(str(call), ko))}"
            input_data = {key: content[key] for key in ("query", "control_id", "source") if key in content}
            return action, input_data, _search_output(content)
        action = f"{component}: {stage}"
        if rec.get("event_type") == "rule_finalized":
            action = f"{component}: {'규칙 확정' if ko else 'Finalized rule'}"
            return action, {}, {"rule_body": content.get("rule_body"),
                                "target_state": {"effects": (content.get("target_state") or {}).get("effects")}}
        if "input" in content or "output" in content:
            return action, content.get("input") or {}, content.get("output") or {}
        if "executions" in content and len(content) <= 2:
            return None  # The execution records below contain the same commands and observations.
        return action, {}, content
    if kind == "execution":
        steps = rec.get("steps") or []
        input_data = {"commands": [
            {"step": step.get("name"), "commands": [item.get("text") for item in step.get("commands") or []]}
            for step in steps]}
        output_data = {"job_status": rec.get("job_status"),
                       "steps": [{"step": step.get("name"), "exec_status": step.get("exec_status"),
                                  "observations": step.get("observations") or [],
                                  "per_condition": step.get("per_condition") or []}
                                 for step in steps]}
        if rec.get("denied_reason"):
            output_data["reason"] = rec["denied_reason"]
        return ("Executor: 대상 명령 실행" if ko else "Executor: Run target commands"), input_data, output_data
    if kind == "activity":
        return ("Skill Manager: 실패 분석 또는 초기 준비" if ko else
                "Skill Manager: Review failures or bootstrap"), {}, {
            "decision": rec.get("decision"), "submissions": rec.get("submissions")}
    if kind == "version":
        return ("참고 자료 갱신 등록" if ko else "Register reference update"), {"target": rec.get("tool")}, {
            "validation": rec.get("validation")}
    return None


def _rule_heading(rule, records: list) -> str:
    identifier = str(rule).split(":")[-1]
    for rec in records:
        if rec.get("rule") != rule:
            continue
        content = rec.get("content") or {}
        source_id = (content.get("input") or {}).get("srg_id") or content.get("control_id")
        if source_id:
            return f"{identifier} · {source_id}"
    return identifier


def render_md(records: list, language: str) -> str:
    """Project structured records into a readable chronological narrative; JSON export remains complete."""
    if language not in ("ko", "en"):
        raise ValueError(f"unsupported language: {language}")
    ko = language == "ko"
    runs = sorted({r.get("run") for r in records if r.get("run")})
    lines = [HUMAN_MD_MARKER, f"# Dashboard — {', '.join(runs) if runs else '-'}", ""]
    shared, by_rule = [], {}
    for record in records:
        kind = record.get("kind")
        rule = record.get("rule")
        if rule is None:
            if kind in ("evidence", "execution", "activity", "version"):
                shared.append(record)
        elif kind in ("evidence", "execution"):
            by_rule.setdefault(rule, []).append(record)
    groups = [(("준비 및 공통 활동" if ko else "Bootstrap and shared activity"), shared)]
    groups.extend((_rule_heading(rule, group), group) for rule, group in by_rule.items())
    for title, group in groups:
        visible = [(r, event) for r in sorted(group, key=lambda r: r.get("ts") or r.get("applied_at") or "")
                   if (event := _event(r, ko)) is not None]
        if not visible:
            continue
        lines.extend([f"## {title}", ""])
        for rec, (action, input_data, output_data) in visible:
            lines.append(f"### {_time(rec.get('ts') or rec.get('applied_at'))} · {action}")
            for heading, data in ((("입력" if ko else "Input"), input_data),
                                  (("결과" if ko else "Output"), output_data)):
                cleaned = _clean(data)
                if cleaned:
                    lines.extend([f"**{heading}**", ""])
                    _append_fields(lines, cleaned, ko=ko)
                    lines.append("")
            if not _clean(input_data) and not _clean(output_data):
                lines.append("")
    pairs = conflict_pairs(records)
    if pairs:
        lines.extend([f"## {'충돌' if ko else 'Conflicts'}", ""])
        for pair in pairs:
            a, b = pair["a"], pair["b"]
            lines.append(f"- {a['target']}: {str(a['rule']).split(':')[-1]} = {a['value']} ↔ "
                         f"{str(b['rule']).split(':')[-1]} = {b['value']}")
        lines.append("")
    return "\n".join(lines)
