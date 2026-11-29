"""Version 5: scope-only planning and isolated candidate conversations."""
import asyncio
import copy
import datetime
import json
import re
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from collections.abc import Mapping

from app.components import assembler
from app.infra import InfraError, McpConnectionError, RunPaused, ToolServerError
from tools_srv.executor.executor import _power_action
from app.llm.client import LLMFailure, StageKind
from app.llm.instructions import load_system
from app.llm.session import Session, ToolBudget
from app.llm.tools import CallContext, ToolRelay, generator_stage_tools, llm_tools_for, unwrap_result
from tools_srv.search.corpus import xml_units


def _now():
    """DM-01: Timestamp for an evidence record."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


async def call_server(servers: Mapping, server: str, tool: str, arguments: dict):
    """GLB-12: Relay a code-owned MCP call and distinguish transport from tool failure."""
    try:
        result = await servers[server].call_tool(tool, arguments)
    except (asyncio.CancelledError, InfraError):
        raise
    except Exception as exc:
        raise McpConnectionError(server, f"{server}.{tool}: {type(exc).__name__}: {exc}") from exc
    value = unwrap_result(result)
    if getattr(result, "isError", False):
        raise ToolServerError(server, f"{server}.{tool} returned an error", str(value))
    return value


def _commands(value):
    """GEN-16: Validate exact ordered command text without interpreting its effect."""
    if not isinstance(value, list) or not value:
        raise PlanContractError("commands must be a nonempty list")
    if not all(isinstance(text, str) and text.strip() for text in value):
        raise PlanContractError("commands must contain nonempty strings")
    return [{"idx": i + 1, "text": text} for i, text in enumerate(value)]


def _normalize_fix_skip(commands):
    """GEN-16: Keep the internal Fix handoff distinct from executable commands."""
    if len(commands) == 1 and commands[0].strip().casefold() == "skipped":
        return ["skipped"]
    if any(command.strip().casefold() == "skipped" for command in commands):
        raise PlanContractError("skipped must be the only Fix entry")
    if any(command.strip().casefold() == "user needs to fill in" for command in commands):
        raise PlanContractError("USER NEEDS TO FILL IN is an output marker; use skipped for a Fix handoff")
    return commands


def _effects(value):
    """GEN-16: Require concrete resource/value pairs before conflict screening."""
    if (not isinstance(value, list) or not value or any(
            not isinstance(item, dict) or set(item) != {"target", "value"} or
            not all(isinstance(item[key], str) and item[key].strip() for key in ("target", "value"))
            for item in value)):
        raise PlanContractError("target_effects must contain nonempty target/value pairs")
    return value


def _completed_siblings(outcomes):
    """Share only finalized, execution-backed effects within the current SRG."""
    return [{"candidate_id": item["candidate_id"], "scope": item["scope"],
             "target_effects": copy.deepcopy(item["target_effects"]),
             "postcheck_job_id": item["postcheck_job_id"]}
            for item in outcomes
            if item.get("status") == "FINALIZED" and not item.get("human_edited_commands")
            and item.get("candidate_id") and item.get("scope")
            and item.get("target_effects") and item.get("postcheck_job_id")]


_STR = {"type": "string", "minLength": 1}
_COMMANDS = {"type": "array", "minItems": 1, "items": _STR}
_FIX_COMMANDS = {**_COMMANDS, "description": "Executable Fix commands, or exactly [\"skipped\"] when a specific safe Fix cannot be established, including possible disruption of the SSH management connection. The host publishes USER NEEDS TO FILL IN in that case; skipped is never executed."}
_EFFECTS = {"type": "array", "minItems": 1, "items": {"type": "object",
            "additionalProperties": False, "required": ["target", "value"],
            "properties": {"target": _STR, "value": _STR}}}
CANDIDATES_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["candidates"],
                "properties": {"candidates": {"type": "array", "minItems": 1, "items": {
                    "type": "object", "additionalProperties": False, "required": ["scope", "prior_unit_id"],
                    "properties": {"scope": {**_STR, "description": "One concrete product-specific security objective at rule-title level: what state or event to check or change. Do not include command syntax."}, "prior_unit_id": {
                        "description": "Copy a relevant unit_id from prior_matches, never the source rule_id; use null when none of the matches covers this objective.",
                        "anyOf": [{"type": "string"}, {"type": "null"}]}}}}}}
PLAN_SCHEMA = {"type": "object", "additionalProperties": False,
               "required": ["title", "rationale", "source_references", "target_effects", "check_commands", "fix_commands", "finding_statement"],
               "properties": {"title": _STR, "rationale": _STR,
                              "source_references": {"type": "array", "items": _STR,
                                  "description": "Exact Search chunk_id or unit_id values for artifact text actually returned to this rule. Do not use the requirement ID, source rule_id, document_id, candidate_id, or execution job_id. Use [] for inference or target observations without an artifact citation."},
                              "target_effects": _EFFECTS,
                              "check_commands": _COMMANDS, "fix_commands": _FIX_COMMANDS,
                              "finding_statement": _STR}}
_BINDINGS = {"type": "array", "items": {"type": "object", "additionalProperties": False,
             "required": ["placeholder", "value"],
             "properties": {"placeholder": _STR, "value": _STR}}}
PRIOR_PLAN_SCHEMA = {**PLAN_SCHEMA,
                     "required": [*PLAN_SCHEMA["required"], "placeholder_bindings"],
                     "properties": {**PLAN_SCHEMA["properties"], "placeholder_bindings": _BINDINGS}}
SYNTAX_SCHEMA = {"type": "object", "additionalProperties": False,
                 "required": ["syntax_ok", "reason"],
                 "properties": {"syntax_ok": {"type": "boolean"}, "reason": {"type": "string"}}}
SYNTAX_ADJUST_SCHEMA = {"type": "object", "additionalProperties": False,
                        "required": ["check_commands", "fix_commands", "reason"],
                        "properties": {"check_commands": _COMMANDS, "fix_commands": _FIX_COMMANDS,
                                       "reason": _STR}}
PRIOR_SYNTAX_ADJUST_SCHEMA = {**SYNTAX_ADJUST_SCHEMA,
                              "required": [*SYNTAX_ADJUST_SCHEMA["required"], "placeholder_bindings"],
                              "properties": {**SYNTAX_ADJUST_SCHEMA["properties"],
                                             "placeholder_bindings": _BINDINGS}}
RULE_PROSE_SCHEMA = {"type": "object", "additionalProperties": False,
                     "required": ["title", "discussion"],
                     "properties": {"title": _STR, "discussion": _STR}}
REVIEW_CHECKS = ("check", "fix", "pairing", "execution")
REVIEW_SCHEMA = {"type": "object", "additionalProperties": False,
                 "required": ["checks", "required_changes"], "properties": {
                     "checks": {"type": "object", "additionalProperties": False,
                                "required": list(REVIEW_CHECKS), "properties": {
                                    name: {"type": "boolean"} for name in REVIEW_CHECKS}},
                     "required_changes": {"type": "array", "items": _STR}}}
HANDOFF_REVIEW_SCHEMA = {"type": "object", "additionalProperties": False,
                         "required": ["check_pass", "required_changes"],
                         "properties": {"check_pass": {"type": "boolean"},
                                        "required_changes": {"type": "array", "items": _STR}}}


def _normalize_source_references(references, srg_id, candidate_id, prior_rule, probe_job_ids=()):
    """Resolve only unambiguous IDs; keep unknown artifact citations for validation."""
    selected_rule_id = prior_rule.get("rule_id") if prior_rule else None
    selected_unit_id = prior_rule.get("unit_id") if prior_rule else None
    non_artifact_ids = {srg_id, candidate_id, *probe_job_ids}
    normalized, corrections = [], []
    for reference in references:
        if selected_rule_id and reference == selected_rule_id:
            replacement = selected_unit_id
            corrections.append({"supplied": reference, "used": replacement, "reason": "selected source rule_id"})
        elif reference in non_artifact_ids:
            corrections.append({"supplied": reference, "used": None, "reason": "not an artifact citation"})
            continue
        else:
            replacement = reference
        if replacement not in normalized:
            normalized.append(replacement)
    return normalized, corrections
def _executions_without_duplicate_commands(jobs, check_commands, fix_commands, reference="commands"):
    """Reference identical commands and omit absent metadata while retaining observations."""
    compact = copy.deepcopy(jobs)
    for job in compact:
        for key in ("denied_reason", "stopped_at"):
            if job.get(key) is None:
                job.pop(key, None)
        for step in job.get("steps", []):
            commands = step.get("commands")
            actual = [item.get("text") for item in commands] if isinstance(commands, list) else None
            label = "fix" if step.get("name") == "fix" else "check"
            expected = fix_commands if label == "fix" else check_commands
            if actual == expected:
                step.pop("commands")
                step["commands_ref"] = f"{reference}.{label}"
    return compact


class PlanContractError(ValueError):
    """The Generator returned a schema-valid but unusable plan."""


def _execution_plan(plan, prior_rule):
    """GEN-16: Resolve target values for execution while preserving published placeholders."""
    if not prior_rule:
        return dict(plan)
    bindings = {}
    for item in plan["placeholder_bindings"]:
        name = item["placeholder"].removeprefix("<").removesuffix(">")
        if name in bindings:
            raise PlanContractError(f"Duplicate placeholder binding: {name}")
        bindings[name] = item["value"]
    token = re.compile(r"<([A-Za-z_][A-Za-z0-9_-]*)>")
    required = {name for key in ("check_commands", "fix_commands")
                for command in plan[key] for name in token.findall(command)}
    missing = required - bindings.keys()
    if missing:
        raise PlanContractError("Provide target values for placeholders: " + ", ".join(sorted(missing)))
    executed = dict(plan)
    for key in ("check_commands", "fix_commands"):
        executed[key] = [token.sub(lambda match: bindings[match.group(1)], command)
                         for command in plan[key]]
    return executed


@dataclass
class Candidate:
    """GEN-16: Approved candidate while final prose and human approval are pending."""
    candidate_id: str
    rule_id: str
    ordinal: int
    state: str = "ASSEMBLE"
    stig_id: str | None = None
    target_state: dict | None = None
    check: dict | None = None
    fix: dict | None = None
    precondition: dict | None = None
    budgets_used: dict = field(default_factory=dict)
    listener: object = field(default=None, repr=False, compare=False)

    def to(self, dst: str):
        """GEN-16: Notify persistence and the GUI for each candidate transition."""
        from app.state import transition
        self.state = transition(self.state, dst)
        if self.listener:
            self.listener(self)
        return self.state


class Verifier:
    """Review one candidate against its claims and target observations."""

    def __init__(self, llm, servers, mcp_tools, skills, admin, run_id, product, language, budgets, limits, generator=None):
        """VER-09: Initialize a tool-free reviewer and the finalization approval bridge."""
        self.llm, self.servers, self.skills, self.admin = llm, dict(servers), skills, admin
        self.run_id, self.product, self.language = run_id, product, language
        self.budgets, self.limits = dict(budgets), dict(limits)
        self.tools = []
        self.sessions = {}
        self.finalized = {}
        self.pending = {}
        self.on_failure = None
        self.on_failure_event = None
        self._stig_lock = asyncio.Lock()

    def open_rule(self, rule):
        """VER-09: Keep one Verifier session per active SRG."""
        if rule["rule_id"] not in self.sessions:
            skill = self.skills.load("verifier", rule["pinned"]["skills"]["verifier"])
            session = Session(load_system(getattr(self, "system_role", "verifier_5")), ToolBudget(self.budgets["tool_calls_per_rule"],
                                         self.budgets["tool_calls_per_candidate"]),
                              skill_text=skill.get("base_reference_text", skill.get("reference_text", skill["text"])))
            ctx = CallContext("verifier", rule["rule_id"], rule["pinned"])
            self.sessions[rule["rule_id"]] = (session, ctx, ToolRelay(self.servers, self.tools))
        return self.sessions[rule["rule_id"]]

    def begin_candidate(self, rule, candidate_id):
        """Start a fresh Verifier conversation for this candidate."""
        self.close_rule(rule["rule_id"])
        session, ctx, relay = self.open_rule(rule)
        ctx.candidate = candidate_id
        return session, ctx, relay

    def close_rule(self, rule_id):
        """VER-09: Release the per-rule model context after terminal status."""
        self.sessions.pop(rule_id, None)

    async def _record(self, rule, stage, candidate, content, event_type=None):
        """DM-01: Save Verifier evidence through Dashboard Manager."""
        await call_server(self.servers, "dashboard_manager", "write", {"kind": "evidence", "payload": {
            "run": self.run_id, "rule": rule, "candidate": candidate, "stage": stage,
            "component": "verifier", "content": content, "event_type": event_type, "ts": _now()}})
        if event_type in ("candidate_failed", "rule_failed") and self.on_failure_event is not None:
            self.on_failure_event()

    async def review_semantic(self, rule, proposal, executions, fix_skipped=False):
        """VER-09: Check proposed behavior against actual target observations."""
        session, ctx, relay = self.open_rule(rule)
        ctx.stage = "checking_semantic"
        ctx.candidate = proposal["candidate_id"]
        session.budget.set_candidate(proposal["candidate_id"])
        card = {"mode": "candidate_verification", "stage": "checking_semantic",
                "proposal": {key: proposal[key] for key in
                             ("scope", "title", "rationale", "target_effects", "check_commands", "fix_commands", "source_references")},
                 "target_execution": self._execution_view(proposal, executions),
                 "check_revised_after_fix": bool(executions and executions[0].get("steps")
                                                 and executions[-1].get("steps")
                                                 and executions[0]["steps"][0].get("commands")
                                                     != executions[-1]["steps"][0].get("commands")),
                 "instruction": "Review the stated scope, rationale, target effects, commands, and actual observations. Return four independent pass/fail booleans: check (the Check inspects the claimed target and distinguishes compliant from noncompliant), fix (the Fix changes the claimed target to the desired state and persists when required), pairing (the Check measures the same state changed by the Fix, including after the Fix), and execution (Check, Fix, and final Check actually ran on the target and their observations support the claimed result). A reboot with reboot_reconnected=true was sent and followed by a verified fresh SSH connection before the final Check; its command exit code can be absent. A title or citation alone proves no behavior. The first Check may use an earlier command; executed_commands identifies it. Mark a category false when evidence is absent, ambiguous, or contradicts the proposal. A wrong target is a failure even if a command executed successfully. List the specific changes required for every failure; use an empty list only when none are needed."}
        if fix_skipped:
            card["fix_handoff"] = "skipped"
            card["instruction"] = ("Review only the submitted Check and its actual target observation against the stated scope, rationale, and finding condition. The Fix is reserved for a human and was not executed. Return check_pass and specific required_changes. Do not score or request Fix execution, Fix behavior, or Check/Fix pairing. Mark check_pass false if the Check changes target state or cannot distinguish the finding.")
        if proposal.get("placeholder_bindings") is not None:
            if fix_skipped and proposal["execution_check_commands"] != proposal["check_commands"]:
                card["target_execution_commands"] = {"check": proposal["execution_check_commands"]}
                card["instruction"] += (" The published Check contains placeholders; "
                                        "target_execution_commands.check is the concrete Check actually run.")
            elif (not fix_skipped and
                  (proposal["execution_check_commands"] != proposal["check_commands"] or
                   proposal["execution_fix_commands"] != proposal["fix_commands"])):
                card["target_execution_commands"] = {
                    "check": proposal["execution_check_commands"],
                    "fix": proposal["execution_fix_commands"]}
                card["instruction"] += (" Published Check and Fix contain placeholders; "
                                        "target_execution_commands are the concrete commands actually run. "
                                        "Assess the published behavior and its observed target execution together.")
        result = await self.llm.run_stage(session, json.dumps(card, ensure_ascii=False, separators=(",", ":")),
                                          HANDOFF_REVIEW_SCHEMA if fix_skipped else REVIEW_SCHEMA,
                                          StageKind.CANDIDATE, [], relay, ctx,
                                          resume_card=lambda: json.dumps(card, ensure_ascii=False, separators=(",", ":")))
        checks = ({"check": result["check_pass"], "fix": True, "pairing": True, "execution": True}
                  if fix_skipped else result["checks"])
        required_changes = list(result["required_changes"])
        approved = all(checks[name] is True for name in REVIEW_CHECKS) and not required_changes
        if not approved and not required_changes:
            required_changes = [f"Correct the failed {name} criterion and provide supporting target evidence."
                                for name in REVIEW_CHECKS if checks[name] is not True]
        reason = "; ".join(required_changes)
        await self._record(rule["rule_id"], "checking_semantic", None,
                           {"candidate_id": proposal["candidate_id"], "checks": checks,
                            "approved": approved, "required_changes": required_changes, "reason": reason,
                            "execution_job_ids": [x["job_id"] for x in executions],
                            "fix_handoff": "skipped" if fix_skipped else None})
        return {"approved": approved, "checks": checks,
                "required_changes": required_changes, "reason": reason}

    @staticmethod
    def _execution_view(proposal, executions):
        """Send complete observations once; omit repeated command text and durable-record metadata."""
        view = []
        for job in executions:
            step = job["steps"][0]
            purpose = step["name"]
            expected = (proposal.get("execution_fix_commands", proposal["fix_commands"]) if purpose == "fix"
                        else proposal.get("execution_check_commands", proposal["check_commands"]))
            executed = [command["text"] for command in step["commands"]]
            item = {"purpose": purpose, "job_status": job["job_status"],
                    "observations": [{key: observation[key] for key in
                                     ("idx", "exit", "stdout", "stderr", "timed_out", "reboot_reconnected")
                                     if key in observation}
                                     for observation in step["observations"]]}
            if executed != expected:
                item["executed_commands"] = executed
            view.append(item)
        return view

    async def finalize(self, rule, candidate, prose, *, allow_empty_discussion=False):
        """VER-09: Request the existing human body approval and persist the approved output."""
        original = assembler.finalize_fields(
            prose["title"], prose["discussion"],
            candidate.check["commands"], candidate.check["finding_statement"],
            candidate.fix["commands"], rule["output_metadata"],
            allow_empty_discussion=allow_empty_discussion)
        await self._record(rule["rule_id"], "generating", candidate.candidate_id,
                           {"fields": original, "execution_job_ids": candidate.target_state["execution_job_ids"]})
        candidate.to("AWAITING_FINALIZE")
        response = await self.admin.request_finalize({
            "kind": "FINALIZE", "rule": rule["rule_id"], "candidate": candidate.candidate_id,
            "fields": original, "attachment": None})
        if response.get("status") == "DENIED":
            candidate.to("FAILED")
            await self._record(rule["rule_id"], "finalize", candidate.candidate_id,
                               {"reason": response.get("reason"), "denied_by_human": True},
                               event_type="candidate_failed")
            return {"failed": True, "reason": response.get("reason") or "The final rule was rejected by the reviewer."}
        if response.get("status") not in ("APPROVED", "EDITED"):
            raise ValueError("finalization response must be APPROVED, EDITED, or DENIED")
        fields = dict(response["fields"]) if response["status"] == "EDITED" else original
        for name in assembler.IMMUTABLE_FIELDS:
            fields[name] = original[name]
        # Human-edited body text is authoritative at this final approval boundary.
        async with self._stig_lock:
            prior = await call_server(self.servers, "dashboard_manager", "query", {
                "kind": "evidence", "filter": {"event_type": "rule_finalized"}})
            existing = next((r for r in prior or [] if r.get("candidate") == candidate.candidate_id), None)
            stig_id = existing["content"]["stig_id"] if existing else f"{self.product}-{len(prior or []) + 1}"
            body = assembler.rule_body(fields)
            content = {"stig_id": stig_id, "target_state": candidate.target_state,
                       "final_commands": {"check": list(fields["check_commands"]),
                                          "fix": list(fields["fix_commands"]), "precondition": None},
                       "job_id": (candidate.target_state["execution_job_ids"][-1]
                                  if candidate.target_state["execution_job_ids"] else None),
                       "execution_job_ids": candidate.target_state["execution_job_ids"],
                       "semantic_checks": candidate.target_state["semantic_checks"],
                       "human_edited_commands": any(fields[key] != original[key]
                                                    for key in ("check_commands", "fix_commands")),
                       "rule_body": body}
            if existing:
                if existing["content"] != content:
                    raise ValueError("existing final record differs from candidate")
            else:
                await self._record(rule["rule_id"], "finalize", candidate.candidate_id,
                                   content, event_type="rule_finalized")
            candidate.stig_id = stig_id
            self.finalized[candidate.candidate_id] = {"stig_id": stig_id, "rule_body": body}
            candidate.to("FINALIZED")
            return {"stig_id": stig_id, "rule_body": body,
                    "human_edited_commands": content["human_edited_commands"]}


class Generator:
    """A short planning conversation dispatches fresh sequential candidate conversations."""

    def __init__(self, llm, servers, mcp_tools, skills, verifier, run_id, product, language,
                 budgets, limits, on_candidate=None, on_stage=None, on_execute=None,
                 load_reboot_checkpoint=None, save_reboot_checkpoint=None):
        """GEN-16: Keep Search, Executor, and Dashboard MCP clients for this run."""
        self.llm, self.servers, self.skills, self.verifier = llm, dict(servers), skills, verifier
        self.run_id, self.product, self.language = run_id, product, language
        self.budgets, self.limits = dict(budgets), dict(limits)
        self.tools = llm_tools_for("generator", mcp_tools)
        self.on_candidate, self.on_stage, self.on_execute = on_candidate, on_stage, on_execute
        self.load_reboot_checkpoint = load_reboot_checkpoint
        self.save_reboot_checkpoint = save_reboot_checkpoint
        self.on_failure_event = None
        self.sessions = {}
        self._contexts = {}
        self._context_modes = {}
        self._source_context = {}
        self._active_candidates = {}
        self._latest_plans = {}
        self._rule_plan_state = {}

    def _open(self, rule, mode="planning", candidate_id=None):
        """Keep exactly one active planning or candidate conversation per SRG."""
        rule_id = rule["rule_id"]
        if rule_id in self._contexts:
            if self._context_modes[rule_id] != mode:
                raise PlanContractError(f"active session mode is {self._context_modes[rule_id]}, requested {mode}")
            return self._contexts[rule_id]
        if mode not in ("planning", "candidate"):
            raise PlanContractError(f"unknown generator mode: {mode}")
        if mode == "candidate" and not candidate_id:
            raise PlanContractError("candidate mode requires candidate_id")
        skill_text = ""
        if mode == "candidate":
            skill = self.skills.load("generator", rule["pinned"]["skills"]["generator"])
            skill_text = skill.get("reference_text", skill["text"])
        session = Session(load_system("planner_5" if mode == "planning" else getattr(self, "system_role", "generator_5")),
                          ToolBudget(self.budgets["tool_calls_per_rule"], self.budgets["tool_calls_per_candidate"]),
                          skill_text=skill_text)
        ctx = CallContext("generator", rule_id, rule["pinned"])
        ctx.candidate = candidate_id
        relay = ToolRelay(self.servers, self.tools, compact_execute_result=True)
        self.sessions[rule_id] = session
        self._contexts[rule_id] = (session, ctx, relay)
        self._context_modes[rule_id] = mode
        return self._contexts[rule_id]

    def _begin_candidate(self, rule, candidate_id, scope):
        """Discard planning or prior-candidate history before implementation begins."""
        rule_id = rule["rule_id"]
        self.sessions.pop(rule_id, None)
        self._contexts.pop(rule_id, None)
        self._context_modes.pop(rule_id, None)
        self._source_context[rule_id] = {
            "mode": "candidate", "objective": scope,
            "completed_siblings": _completed_siblings(
                self._rule_plan_state.get(rule_id, {}).get("outcomes", []))}
        self._active_candidates.pop(rule_id, None)
        self._open(rule, "candidate", candidate_id)
        self.verifier.begin_candidate(rule, candidate_id)

    async def _record(self, rule, stage, candidate_id, content, event_type=None):
        """DM-01: Persist each stage's exact input, output, and failure through Dashboard Manager."""
        await call_server(self.servers, "dashboard_manager", "write", {"kind": "evidence", "payload": {
            "run": self.run_id, "rule": rule["rule_id"], "candidate": None, "stage": stage,
            "component": "generator", "content": dict(content, candidate_id=candidate_id),
            "event_type": event_type, "ts": _now()}})
        if event_type in ("candidate_failed", "rule_failed") and self.on_failure_event is not None:
            self.on_failure_event()

    async def _set_stage(self, rule, stage, candidate_id=None):
        """ADM-07: Publish the active rule stage for GUI progress."""
        if self.on_stage is not None:
            self.on_stage(rule["rule_id"], stage, candidate_id)
        await self._record(rule, stage, candidate_id, {"stage_started": True})

    async def _stage(self, rule, stage, candidate_id, card, schema, tools=True, resume_context=None):
        """Use one mode-bound session and an explicit stage card/output schema."""
        mode = "planning" if candidate_id is None else "candidate"
        if mode == "planning" and tools:
            raise PlanContractError("planning must not offer tools")
        session, ctx, relay = self._open(rule, mode, candidate_id)
        ctx.stage, ctx.candidate = stage, candidate_id
        session.budget.set_candidate(candidate_id)
        card = {"mode": mode, "stage": stage, **card}
        text = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
        offered = generator_stage_tools(self.tools, stage) if tools else []
        source_context = self._source_context.get(rule["rule_id"])
        resume_data = {"source_context": source_context} if source_context is not None else {}
        if resume_context:
            resume_data["stage_context"] = resume_context
        resume_text = (json.dumps(resume_data, ensure_ascii=False, separators=(",", ":"))
                       if resume_data else text)
        out = await self.llm.run_stage(session, text, schema,
                                       StageKind.RULE if candidate_id is None else StageKind.CANDIDATE,
                                       offered, relay, ctx, resume_card=lambda: resume_text)
        await self._record(rule, stage, candidate_id, {"input": card, "output": out})
        return out

    async def _prior(self, rule):
        """SR-02: Enumerate exact prior-rule matches before choosing implementation scopes."""
        args = {"control_id": rule["srg_id"], "filters": None,
                "version": rule["pinned"]["search"], "rule": rule["rule_id"],
                "component": "generator", "stage": "planning"}
        result = await call_server(self.servers, "search", "lookup_rules", args)
        matches = list(result.get("results") or [])
        return {"status": result.get("status"), "count": len(matches), "matches": matches,
                "incomplete_documents": result.get("incomplete_documents") or []}

    async def _read_prior(self, rule, item, stage):
        """Read one selected original rule completely before drafting its implementation."""
        unit_id, cursor, pages = item["unit_id"], 0, []
        while True:
            page = await call_server(self.servers, "search", "read_section", {
                "unit_id": unit_id, "cursor": cursor, "version": rule["pinned"]["search"],
                "rule": rule["rule_id"], "component": "generator", "stage": stage})
            if page.get("unit_id") != unit_id or page.get("start") != cursor or not isinstance(page.get("text"), str):
                raise ValueError("prior-rule reader returned an inconsistent page")
            end, total = page.get("end"), page.get("total_chars")
            if end != cursor + len(page["text"]) or not isinstance(total, int):
                raise ValueError("prior-rule reader returned an inconsistent length")
            pages.append(page["text"])
            next_cursor = page.get("next_cursor")
            if next_cursor is None:
                if end != total:
                    raise ValueError("prior rule is incomplete")
                break
            if next_cursor != end or next_cursor <= cursor:
                raise ValueError("prior-rule reader did not advance")
            cursor = next_cursor
        original = "".join(pages)
        try:
            _, parsed = xml_units(original)
        except (ET.ParseError, ValueError):
            parsed = []
        if len(parsed) == 1 and parsed[0]["kind"] == "rule":
            fields = parsed[0]["fields"]
            return {"unit_id": unit_id, "source": item.get("source"),
                    "rule_id": fields["rule_id"], "title": fields["title"],
                    "version": fields["version"], "severity": fields["severity"],
                    "description": fields["description"], "check_text": fields["check"],
                    "fix_text": fields["fix"], "references": fields["references"]}
        return {"unit_id": unit_id, "source": item.get("source"), "text": original}

    @staticmethod
    def _planning_sources(prior):
        """Show exact earlier-rule identifiers; the Generator can read source units as needed."""
        prior_view = {"status": prior["status"], "count": prior["count"],
                      "incomplete_documents": prior.get("incomplete_documents") or [],
                      "matches": [{key: item.get(key) for key in ("unit_id", "title", "source")}
                                  for item in prior["matches"]]}
        return prior_view

    async def _unseen_references(self, rule, references):
        """Accept artifact IDs from content-bearing reads, not navigation-only listings."""
        if not references:
            return []
        records = await call_server(self.servers, "dashboard_manager", "query", {
            "kind": "evidence", "filter": {"rule": rule["rule_id"]}})
        citation_keys = {"search": ("chunk_id", "unit_id"),
                         "plan_search": ("chunk_id", "unit_id"),
                         "fetch": ("chunk_id",), "read_section": ("unit_id",)}
        known = set()
        for record in records or []:
            content = record.get("content") or {}
            if record.get("component") != "search" or content.get("version") != rule["pinned"]["search"]:
                continue
            keys = citation_keys.get(content.get("call"), ())
            for item in content.get("results") or []:
                if isinstance(item, dict):
                    known.update(value for key in keys
                                 if isinstance(value := item.get(key), str) and value)
        return [reference for reference in references if reference not in known]

    async def _execute(self, rule, candidate_id, purpose, commands):
        """EX-11: Submit exact Generator Check or Fix text directly to Executor MCP."""
        batch = _commands(commands)
        arguments = {"commands": batch, "purpose": purpose, "rule": rule["rule_id"],
                     "candidate": candidate_id, "versions": rule["pinned"]}
        activity = {"id": uuid.uuid4().hex, "kind": "tool", "origin": "engine",
                    "tool": "execute", "arguments": arguments, "rule": rule["rule_id"],
                    "stage": "checking_syntax", "candidate": candidate_id, "model": None}
        if self.on_execute:
            await self.on_execute({**activity, "phase": "started"})
        try:
            result = await call_server(self.servers, "executor", "execute", arguments)
        except BaseException as exc:
            if self.on_execute:
                await self.on_execute({**activity, "phase": "error", "error": f"{type(exc).__name__}: {exc}"})
            raise
        if self.on_execute:
            await self.on_execute({**activity, "phase": "returned", "result": result})
        if not isinstance(result, dict) or not result.get("job_id"):
            raise ValueError("Executor returned no job identifier")
        records = await call_server(self.servers, "dashboard_manager", "query", {
            "kind": "execution", "filter": {"job_id": result["job_id"]}})
        if len(records or []) != 1 or records[0].get("job_kind") != "execute":
            raise ValueError("Executor returned a job without a matching durable execution record")
        record = records[0]
        if (record.get("rule") != rule["rule_id"] or record.get("candidate") != candidate_id
                or record.get("job_status") != result.get("job_status")
                or record.get("steps") != result.get("steps")):
            raise ValueError("Executor response differs from its durable execution record")
        if record["job_status"] == "connection_failed":
            raise RunPaused(record["job_id"])
        if record["job_status"] == "done":
            step = (record.get("steps") or [None])[0]
            if (not isinstance(step, dict) or step.get("name") != purpose
                    or [(c.get("idx"), c.get("text")) for c in step.get("commands") or []]
                       != [(c["idx"], c["text"]) for c in batch]):
                raise ValueError("Executor record differs from the submitted commands")
        return {"job_id": record["job_id"], "job_status": record["job_status"],
                "steps": record["steps"], "denied_reason": record.get("denied_reason"),
                "stopped_at": record.get("stopped_at")}

    async def _measure(self, rule, candidate_id, plan, on_before_reboot=None, on_after_reboot=None):
        """GEN-16: Observe Check, Fix, then Check again on the real target."""
        jobs = []
        for purpose, commands in (("check", plan["check_commands"]),
                                  ("fix", plan["fix_commands"]),
                                  ("check", plan["check_commands"])):
            has_reboot = purpose == "fix" and any(_power_action(text) == "reboot" for text in commands)
            if has_reboot and on_before_reboot:
                on_before_reboot(jobs)
            result = await self._execute(rule, candidate_id, purpose, commands)
            jobs.append(result)
            if has_reboot and result.get("job_status") == "done" and on_after_reboot:
                on_after_reboot(jobs)
            if result.get("job_status") != "done":
                break
            step = (result.get("steps") or [None])[0]
            if (not isinstance(step, dict) or len(step.get("observations") or []) != len(commands)
                    or any(o.get("timed_out") or (o.get("exit") is None and not o.get("reboot_reconnected"))
                           for o in step["observations"])):
                break
        await self._record(rule, "checking_syntax", candidate_id, {"executions": jobs})
        return jobs

    async def _measure_check_only(self, rule, candidate_id, plan, previous_jobs):
        """Execute a revised Check against the state produced by the unchanged, successful Fix."""
        current_check = await self._execute(rule, candidate_id, "check", plan["check_commands"])
        jobs = [previous_jobs[0], previous_jobs[1], current_check]
        await self._record(rule, "checking_syntax", candidate_id, {
            "executions": jobs,
            "reused_fix_job_id": previous_jobs[1]["job_id"],
            "check_revised_after_fix": True,
        })
        return jobs

    @staticmethod
    def _complete(jobs):
        """GEN-16: Require every Check/Fix command to have an actual observation."""
        return len(jobs) == 3 and all(
            job.get("job_status") == "done" and job.get("steps") and
            job["steps"][0].get("name") == expected and
            bool(job["steps"][0].get("commands")) and
            len(job["steps"][0].get("observations") or []) == len(job["steps"][0]["commands"]) and
            all(not o.get("timed_out") and (o.get("exit") is not None or o.get("reboot_reconnected"))
                for o in job["steps"][0]["observations"])
            for job, expected in zip(jobs, ("check", "fix", "check")))

    @staticmethod
    def _fix_failure(jobs):
        """GEN-16: A Fix command that exits unsuccessfully must be corrected before semantic review."""
        for job in jobs:
            for step in job.get("steps") or []:
                if step.get("name") != "fix":
                    continue
                for observation in step.get("observations") or []:
                    exit_code = observation.get("exit")
                    if exit_code is not None and exit_code != 0:
                        return (f"Fix command {observation.get('idx')} exited with {exit_code}. "
                                f"{(observation.get('stderr') or '').strip()}").strip()
        return None

    @classmethod
    def _fix_reusable(cls, jobs):
        """Reuse only a complete Fix whose observed commands finished successfully."""
        if not jobs or not cls._complete(jobs):
            return False
        step = jobs[1]["steps"][0]
        return step.get("name") == "fix" and all(
            (observation.get("exit") == 0 or observation.get("reboot_reconnected"))
            and observation.get("exec_status", "ok") == "ok"
            for observation in step.get("observations") or [])

    async def _finalize_candidate(self, rule, candidate, scope, plan, jobs, review, fix_skipped=False):
        """GEN-16: Finalize reviewed behavior or an explicit human-Fix handoff."""
        candidate.target_state = {"scope": scope, "title": plan["title"],
                                  "rationale": plan["rationale"],
                                  "source_references": plan["source_references"],
                                  "effects": [] if fix_skipped else plan["target_effects"],
                                  "fix_skipped": fix_skipped,
                                  "execution_job_ids": [job["job_id"] for job in jobs],
                                  "semantic_checks": review["checks"]}
        candidate.check = {"commands": list(plan["check_commands"]),
                           "finding_statement": plan["finding_statement"]}
        candidate.fix = {"commands": ["USER NEEDS TO FILL IN"] if fix_skipped else list(plan["fix_commands"])}
        if self.on_candidate:
            self.on_candidate(candidate)
        await self._set_stage(rule, "generating_rule", candidate.candidate_id)
        prose = await self._stage(rule, "generating_rule", candidate.candidate_id, {
            "working_title": plan["title"], "target_product": self.product,
            "accepted_rationale": plan["rationale"],
            "approved_behavior": {"check": plan["check_commands"], "fix": candidate.fix["commands"]},
            "instruction": ("Return only a concise target-product title and Discussion derived from the stated rationale and behavior. Describe the security issue and why this one action is needed. Do not claim the Fix was executed or the target changed. Do not add or revise commands, finding criteria, target effects, or scope. Do not mention the source requirement, SRG, a candidate, or this workflow."
                            if fix_skipped else
                            "Return only a concise target-product title and Discussion derived from the approved rationale and behavior. Describe the security issue and why this one action is needed. Do not add or revise commands, finding criteria, target effects, or scope. Do not mention the source requirement, SRG, a candidate, or this workflow.")},
            RULE_PROSE_SCHEMA, tools=False)
        errors = assembler.discussion_errors(prose["discussion"])
        if re.search(r"\bSRG\b|\bsecurity requirements guide\b", prose["discussion"], re.IGNORECASE):
            errors.append("discussion must describe the security issue without naming the source requirement")
        if errors:
            raise PlanContractError("Generated discussion does not satisfy the output contract: " + "; ".join(errors))
        result = await self.verifier.finalize(rule, candidate, prose)
        await self._set_stage(rule, "failed" if candidate.state == "FAILED" else "finalized", candidate.candidate_id)
        return {"candidate_id": candidate.candidate_id, "scope": scope,
                "status": candidate.state, "title": plan["title"],
                "check_commands": list(plan["check_commands"]),
                "fix_commands": list(candidate.fix["commands"]),
                "source_references": list(plan["source_references"]),
                "target_effects": list(plan["target_effects"]),
                "reason": result.get("reason"), "stig_id": result.get("stig_id"),
                "postcheck_job_id": jobs[-1]["job_id"] if candidate.state == "FINALIZED" and not fix_skipped else None,
                "human_edited_commands": result.get("human_edited_commands", False)}

    async def _check_skipped_fix(self, rule, candidate_id, scope, plan, execution_plan,
                                 prior_rule, syntax_limit):
        """GEN-16: Test a read-only Check while keeping the skipped Fix off the target."""
        for syntax_attempt in range(syntax_limit + 1):
            if any(text.strip().casefold() == "skipped" for text in plan["check_commands"]):
                return plan, execution_plan, [], "Check commands cannot contain skipped"
            await self._set_stage(rule, "checking_syntax", candidate_id)
            job = await self._execute(rule, candidate_id, "check", execution_plan["check_commands"])
            jobs = [job]
            step = (job.get("steps") or [None])[0]
            if job.get("job_status") == "denied":
                return plan, execution_plan, jobs, job.get("denied_reason") or "Check approval denied"
            observed = (job.get("job_status") == "done" and isinstance(step, dict)
                        and step.get("name") == "check"
                        and len(step.get("observations") or []) == len(execution_plan["check_commands"])
                        and all(not item.get("timed_out") and item.get("exit") is not None
                                for item in step["observations"]))
            if observed:
                assessment = await self._stage(rule, "checking_syntax", candidate_id, {
                    "scope": scope, "finding_statement": plan["finding_statement"],
                    "check_commands": execution_plan["check_commands"],
                    "check_execution": job,
                    "instruction": "Assess this Check using its actual target observations. Set syntax_ok true only if the command ran and its output can distinguish the stated finding from the desired state without changing target state. The Fix is an internal skipped handoff and was not executed; do not claim that the target was remediated. If the Check cannot establish the finding, identify the needed correction."},
                    SYNTAX_SCHEMA, tools=False)
            else:
                assessment = {"syntax_ok": False, "reason": "The Check did not produce a complete target observation."}
            await self._record(rule, "checking_syntax", candidate_id, {
                "fix_handoff": "skipped", "executions": jobs, "syntax_assessment": assessment,
                "execution_job_ids": [job["job_id"]]})
            if assessment["syntax_ok"]:
                return plan, execution_plan, jobs, None
            if syntax_attempt >= syntax_limit:
                return plan, execution_plan, jobs, assessment["reason"]
            await self._set_stage(rule, "adjusting_syntax", candidate_id)
            changed = await self._stage(rule, "adjusting_syntax", candidate_id, {
                "scope": scope, "previous_commands": {
                    "check": plan["check_commands"], "fix": ["skipped"]},
                "previous_placeholder_bindings": plan.get("placeholder_bindings"),
                "check_execution": job, "syntax_feedback": assessment,
                "syntax_adjustments_remaining": syntax_limit - syntax_attempt,
                "instruction": "Correct only the Check command or its placeholder bindings. Keep fix_commands exactly [\"skipped\"]; it is an internal handoff and must never be executed. The Check must only observe target state."},
                PRIOR_SYNTAX_ADJUST_SCHEMA if prior_rule else SYNTAX_ADJUST_SCHEMA)
            _commands(changed["check_commands"])
            try:
                changed_fix = _normalize_fix_skip(changed["fix_commands"])
            except PlanContractError as exc:
                return plan, execution_plan, jobs, str(exc)
            if changed_fix != ["skipped"]:
                return plan, execution_plan, jobs, "Fix handoff changed during Check correction"
            plan["check_commands"] = changed["check_commands"]
            if prior_rule:
                plan["placeholder_bindings"] = changed["placeholder_bindings"]
            try:
                execution_plan = _execution_plan(plan, prior_rule)
            except PlanContractError as exc:
                return plan, execution_plan, jobs, str(exc)
        raise AssertionError("unreachable Check adjustment")

    async def _candidate(self, rule, candidate_id, scope, prior, prior_unit_id=None,
                         initial_state=None):
        """GEN-16: Read one prior rule, draft, execute, review, and finalize one sequential candidate."""
        self._latest_plans[rule["rule_id"]] = None
        if rule["rule_id"] in self._contexts:
            self._contexts[rule["rule_id"]][1].candidate = candidate_id
        semantic_limit = int(self.budgets["target_state_rewrite"])
        syntax_limit = int(self.budgets["check_rewrite"]) + int(self.budgets["fix_rewrite"])
        plan = initial_state.get("plan") if initial_state else None
        execution_plan = initial_state.get("execution_plan") if initial_state else None
        jobs = initial_state.get("jobs") if initial_state else None
        assessment = initial_state.get("assessment") if initial_state else None
        semantic_feedback = initial_state.get("feedback") if initial_state else None
        prior_rule = initial_state.get("prior_rule") if initial_state else None
        candidate = Candidate(candidate_id=candidate_id, rule_id=rule["rule_id"],
                              ordinal=int(candidate_id.rsplit("c", 1)[-1]))
        candidate.listener = self.on_candidate
        self._active_candidates[rule["rule_id"]] = candidate
        self._source_context.setdefault(rule["rule_id"], {"mode": "candidate", "objective": scope})["current_prior_rule"] = prior_rule
        if self.on_candidate:
            self.on_candidate(candidate)

        def outcome(status, reason=None, stig_id=None):
            """Carry compact, exact prior work into later candidates and any context rotation."""
            return {"candidate_id": candidate_id, "scope": scope, "status": status,
                    "title": plan.get("title") if plan else None,
                    "check_commands": list(plan["check_commands"]) if plan else [],
                    "fix_commands": list(plan["fix_commands"]) if plan else [],
                    "source_references": list(plan["source_references"]) if plan else [],
                    "target_effects": list(plan["target_effects"]) if plan else [],
                    "reason": reason, "stig_id": stig_id}

        def save_reboot(phase, observed_jobs, semantic_attempt, syntax_attempt):
            if self.save_reboot_checkpoint is None:
                return
            state = self._rule_plan_state[rule["rule_id"]]
            session = self.sessions[rule["rule_id"]]
            verifier_session = self.verifier.sessions[rule["rule_id"]][0]
            self.save_reboot_checkpoint(rule["rule_id"], {
                "version": 1, "phase": phase, "rule_id": rule["rule_id"],
                "pinned": rule["pinned"], "candidate_id": candidate_id,
                "ordinal": state["ordinal"], "prior": state["prior"],
                "candidates": state["candidates"], "outcomes": state["outcomes"],
                "scope": scope, "prior_unit_id": prior_unit_id,
                "plan": plan, "execution_plan": execution_plan,
                "prior_rule": prior_rule, "semantic_attempt": semantic_attempt,
                "syntax_attempt": syntax_attempt, "semantic_feedback": semantic_feedback,
                "jobs": observed_jobs, "generator_session": session.checkpoint(),
                "verifier_session": verifier_session.checkpoint(),
                "source_context": self._source_context[rule["rule_id"]],
            })

        async def failed(reason):
            context = {"reason": reason, "rationale": plan.get("rationale") if plan else None,
                       "check_commands": list(plan.get("check_commands") or []) if plan else [],
                       "fix_commands": list(plan.get("fix_commands") or []) if plan else [],
                       "execution_job_ids": [job.get("job_id") for job in (jobs or [])]}
            await self._record(rule, "failed", candidate_id, {"failure_context": context},
                               event_type="candidate_failed")
            await self._set_stage(rule, "failed", candidate_id)
            if candidate.state != "FAILED":
                candidate.to("FAILED")
            return outcome("FAILED", reason=reason)

        async def review_skipped_fix():
            """VER-09: Review the observed Check and auto-pass the unexecuted Fix criteria."""
            nonlocal plan, execution_plan, jobs, semantic_feedback
            plan, execution_plan, jobs, handoff_error = await self._check_skipped_fix(
                rule, candidate_id, scope, plan, execution_plan, prior_rule, syntax_limit)
            if handoff_error:
                return await failed(handoff_error)
            await self._set_stage(rule, "checking_semantic", candidate_id)
            proposal = {"candidate_id": candidate_id, "scope": scope, **plan,
                        "execution_check_commands": execution_plan["check_commands"],
                        "execution_fix_commands": ["skipped"]}
            review = await self.verifier.review_semantic(rule, proposal, jobs, fix_skipped=True)
            if review["approved"]:
                return await self._finalize_candidate(
                    rule, candidate, scope, plan, jobs, review, fix_skipped=True)
            if semantic_attempt >= semantic_limit:
                return await failed(review["reason"])
            semantic_feedback = {"checks": review["checks"],
                                 "required_changes": review["required_changes"],
                                 "execution_job_ids": [job["job_id"] for job in jobs]}
            return None

        first_attempt = initial_state.get("semantic_attempt", 0) if initial_state else 0
        for semantic_attempt in range(first_attempt, semantic_limit + 1):
            stage = "generating_syntax" if semantic_attempt == 0 and not initial_state else "adjusting"
            await self._set_stage(rule, stage, candidate_id)
            if semantic_attempt == 0 and prior_unit_id is not None and prior_rule is None:
                selected = next(item for item in prior["matches"] if item["unit_id"] == prior_unit_id)
                prior_rule = await self._read_prior(rule, selected, stage)
                self._source_context[rule["rule_id"]]["current_prior_rule"] = prior_rule
            plan_card = {
                "srg_id": rule["srg_id"],
                "target_product": self.product, "candidate_id": candidate_id,
                "scope": scope,
                "prior_rule": prior_rule if semantic_attempt == 0 else None,
                "limits": {"semantic_adjustments_remaining": semantic_limit - semantic_attempt,
                           "syntax_adjustments_per_plan": syntax_limit},
                "semantic_feedback": semantic_feedback,
                "instruction": "Implement this one objective. Return the stage JSON using the offered schema and tools when needed."}
            if semantic_attempt == 0 and not initial_state:
                completed = self._source_context[rule["rule_id"]].get("completed_siblings")
                if completed:
                    plan_card["completed_siblings"] = completed
                    plan_card["instruction"] += (" Use completed effects as established target context. "
                                                 "Check whether this scope needs a distinct change before repeating one. "
                                                 "When exact earlier commands are needed, query only that candidate's "
                                                 "rule_finalized evidence with dashboard_query.")
            if initial_state and plan is not None:
                plan_card["previous_plan"] = plan
            previous_execution_plan = execution_plan
            plan = await self._stage(rule, stage, candidate_id, plan_card,
                                     PRIOR_PLAN_SCHEMA if prior_rule else PLAN_SCHEMA,
                                     resume_context=({"previous_plan": plan}
                                                     if semantic_attempt else None))
            self._latest_plans[rule["rule_id"]] = plan
            _commands(plan["check_commands"])
            _commands(plan["fix_commands"])
            if any(text.strip().casefold() == "skipped" for text in plan["check_commands"]):
                return await failed("skipped is valid only as a Fix handoff")
            try:
                plan["fix_commands"] = _normalize_fix_skip(plan["fix_commands"])
            except PlanContractError as exc:
                return await failed(str(exc))
            _effects(plan["target_effects"])
            try:
                execution_plan = _execution_plan(plan, prior_rule)
            except PlanContractError as exc:
                if semantic_attempt >= semantic_limit:
                    return await failed(str(exc))
                semantic_feedback = {"checks": None, "required_changes": [str(exc)],
                                     "execution_job_ids": []}
                continue
            ctx = self._contexts[rule["rule_id"]][1]
            plan["source_references"], corrections = _normalize_source_references(
                plan["source_references"], rule["srg_id"], candidate_id, prior_rule,
                ctx.executions.keys())
            if corrections:
                await self._record(rule, stage, candidate_id, {"source_reference_corrections": corrections})
            prior_id = prior_rule["unit_id"] if prior_rule else None
            if prior_id and prior_id not in plan["source_references"]:
                plan["source_references"].insert(0, prior_id)
            unseen = await self._unseen_references(
                rule, [ref for ref in plan["source_references"] if ref != prior_id])
            if prior_rule and unseen:
                unseen_set = set(unseen)
                plan["source_references"] = [ref for ref in plan["source_references"]
                                             if ref not in unseen_set]
                await self._record(rule, stage, candidate_id, {
                    "source_reference_corrections": [
                        {"supplied": ref, "used": None, "reason": "not returned by an artifact text read"}
                        for ref in unseen]})
                unseen = []
            execution_plan["source_references"] = plan["source_references"]
            if unseen:
                needed = ["Use a chunk_id or unit_id from an artifact text read (search, fetch, or read_section), "
                          "or leave source_references empty for inference or target observations. "
                          "Navigation document_id, source rule_id, and execution job_id are not artifact citations. "
                          "Unresolved IDs: " + ", ".join(unseen)]
                review = {"approved": False, "checks": None,
                          "required_changes": needed, "reason": "; ".join(needed)}
                await self._record(rule, "checking_semantic", candidate_id, {
                    "review_skipped": "unseen_source_reference", "required_changes": needed})
                if semantic_attempt >= semantic_limit:
                    return await failed(review["reason"])
                semantic_feedback = {"checks": None, "required_changes": needed, "execution_job_ids": []}
                continue
            if plan["fix_commands"] == ["skipped"]:
                skipped_outcome = await review_skipped_fix()
                if skipped_outcome is not None:
                    return skipped_outcome
                continue
            same_check = (previous_execution_plan is not None and
                          execution_plan["check_commands"] == previous_execution_plan["check_commands"])
            same_fix = (previous_execution_plan is not None and
                        execution_plan["fix_commands"] == previous_execution_plan["fix_commands"])
            if same_check and same_fix and jobs is not None and assessment and assessment["syntax_ok"]:
                await self._record(rule, "adjusting", candidate_id, {
                    "execution_reused": [job["job_id"] for job in jobs],
                    "reason": "Check and Fix commands are unchanged after semantic adjustment."})
            else:
                reused_reboot = bool(jobs and len(jobs) > 1 and any(
                    observation.get("reboot_reconnected") for step in jobs[1].get("steps") or []
                    for observation in step.get("observations") or []))
                measure_mode = ("check_only" if same_fix and self._fix_reusable(jobs)
                                and (not same_check or (reused_reboot and assessment and not assessment["syntax_ok"]))
                                else "full")
                skip_retry = False
                for syntax_attempt in range(syntax_limit + 1):
                    if measure_mode != "reuse_failed":
                        await self._set_stage(rule, "checking_syntax", candidate_id)
                        if measure_mode == "check_only":
                            jobs = await self._measure_check_only(rule, candidate_id, execution_plan, jobs)
                        elif any(_power_action(text) == "reboot" for text in execution_plan["fix_commands"]):
                            jobs = await self._measure(
                                rule, candidate_id, execution_plan,
                                on_before_reboot=lambda observed: save_reboot(
                                    "before_fix", observed, semantic_attempt, syntax_attempt),
                                on_after_reboot=lambda observed: save_reboot(
                                    "post_fix", observed, semantic_attempt, syntax_attempt))
                        else:
                            jobs = await self._measure(rule, candidate_id, execution_plan)
                        if jobs and jobs[-1].get("job_status") == "denied":
                            reason = jobs[-1].get("denied_reason") or "Target execution was denied."
                            await self._record(rule, "failed", candidate_id,
                                               {"failed": "command approval denied", "reason": reason,
                                                "execution_job_ids": [job.get("job_id") for job in jobs]},
                                               event_type=None)
                            return await failed(reason)
                        fix_failure = self._fix_failure(jobs)
                        if fix_failure:
                            assessment = {"syntax_ok": False, "reason": fix_failure}
                        elif not self._complete(jobs):
                            assessment = {"syntax_ok": False, "reason": "Target execution was denied, timed out, or did not observe every submitted command."}
                        else:
                            assessment = await self._stage(rule, "checking_syntax", candidate_id, {
                                "scope": scope, "target_effects": plan["target_effects"],
                                "finding_statement": plan["finding_statement"],
                                "commands": {"check": execution_plan["check_commands"],
                                             "fix": execution_plan["fix_commands"]},
                                **({"published_commands": {"check": plan["check_commands"],
                                                          "fix": plan["fix_commands"]}}
                                   if prior_rule and (plan["check_commands"] != execution_plan["check_commands"] or
                                                      plan["fix_commands"] != execution_plan["fix_commands"]) else {}),
                                "executions": _executions_without_duplicate_commands(
                                    jobs, execution_plan["check_commands"], execution_plan["fix_commands"]),
                                "check_revised_after_fix": measure_mode == "check_only",
                                "instruction": "Assess the commands against the criteria you stated in target_effects and finding_statement, using only the actual target observations. Set syntax_ok true only if the Check output can distinguish the claimed finding from the intended state, the Fix executed successfully, and the final Check output demonstrates the claimed final state. A reboot with reboot_reconnected=true was sent to the target and a fresh SSH connection was verified before the final Check; its exit code can be absent because the old connection closed during reboot. A nonzero baseline Check exit can represent a finding; inspect stdout, stderr, exit status, and timeout rather than assuming success. If check_revised_after_fix is true, the first Check used an earlier command and the last Check is the current command. If an observation is ambiguous or contradicts the claimed criteria, return false and identify the exact missing observation or command correction. Do not evaluate an external source requirement. Give a short observation-based reason."},
                                SYNTAX_SCHEMA, tools=False)
                        await self._record(rule, "checking_syntax", candidate_id,
                                           {"syntax_assessment": assessment,
                                            "execution_job_ids": [job.get("job_id") for job in jobs]})
                    if assessment["syntax_ok"]:
                        break
                    if syntax_attempt >= syntax_limit:
                        await self._record(rule, "adjusting_syntax", candidate_id,
                                           {"failed": "syntax adjustment limit", "feedback": assessment},
                                           event_type=None)
                        return await failed(assessment["reason"])
                    await self._set_stage(rule, "adjusting_syntax", candidate_id)
                    changed = await self._stage(rule, "adjusting_syntax", candidate_id, {
                        "srg_id": rule["srg_id"], "scope": scope, "previous_commands": {
                            "check": plan["check_commands"], "fix": plan["fix_commands"]},
                        "previous_placeholder_bindings": plan.get("placeholder_bindings"),
                        "target_execution_commands": {"check": execution_plan["check_commands"],
                                                      "fix": execution_plan["fix_commands"]} if prior_rule else None,
                        "executions": _executions_without_duplicate_commands(
                            jobs, execution_plan["check_commands"], execution_plan["fix_commands"],
                            "target_execution_commands" if prior_rule else "previous_commands"),
                        "syntax_feedback": assessment,
                        "syntax_adjustments_remaining": syntax_limit - syntax_attempt,
                        "instruction": "Correct only command faults identified by the target. Preserve the prior command templates and their <placeholders> when the observed fault can be fixed by changing placeholder_bindings. Revise a template only when target observations show the earlier command itself must change. Keep the same security behavior, rationale, and source references."},
                        PRIOR_SYNTAX_ADJUST_SCHEMA if prior_rule else SYNTAX_ADJUST_SCHEMA)
                    _commands(changed["check_commands"])
                    _commands(changed["fix_commands"])
                    if any(text.strip().casefold() == "skipped" for text in changed["check_commands"]):
                        return await failed("skipped is valid only as a Fix handoff")
                    previous_executable = execution_plan
                    plan["check_commands"], plan["fix_commands"] = changed["check_commands"], changed["fix_commands"]
                    try:
                        plan["fix_commands"] = _normalize_fix_skip(plan["fix_commands"])
                    except PlanContractError as exc:
                        return await failed(str(exc))
                    if prior_rule:
                        plan["placeholder_bindings"] = changed["placeholder_bindings"]
                    try:
                        execution_plan = _execution_plan(plan, prior_rule)
                    except PlanContractError as exc:
                        assessment = {"syntax_ok": False, "reason": str(exc)}
                        measure_mode = "reuse_failed"
                        continue
                    if plan["fix_commands"] == ["skipped"]:
                        skipped_outcome = await review_skipped_fix()
                        if skipped_outcome is not None:
                            return skipped_outcome
                        skip_retry = True
                        break
                    check_changed = execution_plan["check_commands"] != previous_executable["check_commands"]
                    fix_changed = execution_plan["fix_commands"] != previous_executable["fix_commands"]
                    measure_mode = ("full" if fix_changed or not self._fix_reusable(jobs) else
                                    "check_only" if check_changed else "reuse_failed")

                if skip_retry:
                    continue

            await self._set_stage(rule, "checking_semantic", candidate_id)
            proposal = {"candidate_id": candidate_id, "scope": scope, **plan,
                        "execution_check_commands": execution_plan["check_commands"],
                        "execution_fix_commands": execution_plan["fix_commands"]}
            review = await self.verifier.review_semantic(rule, proposal, jobs)
            if review["approved"]:
                return await self._finalize_candidate(rule, candidate, scope, plan, jobs, review)

            if semantic_attempt >= semantic_limit:
                await self._record(rule, "adjusting", candidate_id,
                                   {"failed": "semantic adjustment limit", "feedback": review},
                                   event_type=None)
                return await failed(review["reason"])
            semantic_feedback = {"checks": review["checks"], "required_changes": review["required_changes"],
                                 "execution_job_ids": [job["job_id"] for job in jobs]}
        raise AssertionError("unreachable semantic attempt")

    async def _resume_reboot_candidate(self, rule, saved):
        """Resume the interrupted candidate at the post-reboot Check, without replaying Fix."""
        candidate_id, scope = saved["candidate_id"], saved["scope"]
        plan, execution_plan = saved["plan"], saved["execution_plan"]
        self._latest_plans[rule["rule_id"]] = plan
        finalized = await call_server(self.servers, "dashboard_manager", "query", {
            "kind": "evidence", "filter": {"rule": rule["rule_id"], "event_type": "rule_finalized"}})
        existing = next((item for item in finalized or [] if item.get("candidate") == candidate_id), None)
        if existing:
            return {"candidate_id": candidate_id, "scope": scope, "status": "FINALIZED",
                    "title": plan["title"], "check_commands": list(plan["check_commands"]),
                    "fix_commands": list(plan["fix_commands"]),
                    "source_references": list(plan["source_references"]),
                    "target_effects": list(plan["target_effects"]), "reason": None,
                    "stig_id": existing["content"]["stig_id"],
                    "postcheck_job_id": existing["content"].get("job_id"),
                    "human_edited_commands": existing["content"].get("human_edited_commands", False)}
        first = (saved.get("jobs") or [None])[0]
        if (not first or first.get("job_status") != "done" or
                (first.get("steps") or [{}])[0].get("name") != "check"):
            raise RunPaused(reason="the pre-reboot Check record is missing")
        records = await call_server(self.servers, "dashboard_manager", "query", {
            "kind": "execution", "filter": {"rule": rule["rule_id"], "candidate": candidate_id}})
        matching = [item for item in records or [] if item.get("versions") == rule["pinned"]
                    and len(item.get("steps") or []) == 1
                    and item["steps"][0].get("name") == "fix"
                    and [command.get("text") for command in item["steps"][0].get("commands") or []]
                        == execution_plan["fix_commands"]]
        if not matching:
            raise RunPaused(reason="no durable Fix record confirms that the reboot command was sent")
        original = max(matching, key=lambda item: (item.get("ts") or "", item.get("record_id") or ""))
        if original["job_status"] == "done" and any(
                observation.get("reboot_reconnected") for observation in
                original["steps"][0].get("observations") or []):
            fix = {"job_id": original["job_id"], "job_status": "done", "steps": original["steps"]}
        elif original["job_status"] == "connection_failed" and any(
                observation.get("reboot_requested") and observation.get("reboot_disconnected")
                for observation in original["steps"][0].get("observations") or []):
            fix = await call_server(self.servers, "executor", "confirm_reboot", {
                "original_job_id": original["job_id"], "rule": rule["rule_id"],
                "candidate": candidate_id, "versions": rule["pinned"]})
            confirmed = await call_server(self.servers, "dashboard_manager", "query", {
                "kind": "execution", "filter": {"job_id": fix.get("job_id")}})
            if len(confirmed or []) != 1 or confirmed[0].get("steps") != fix.get("steps"):
                raise ValueError("reboot recovery has no matching durable execution record")
        else:
            raise RunPaused(reason="reboot outcome is unconfirmed; the Fix will not be replayed")
        if fix.get("job_status") != "done":
            raise RunPaused(fix.get("job_id"), "reboot recovery did not complete")
        await self._set_stage(rule, "checking_syntax", candidate_id)
        final_check = await self._execute(rule, candidate_id, "check", execution_plan["check_commands"])
        jobs = [first, fix, final_check]
        await self._record(rule, "checking_syntax", candidate_id, {
            "executions": jobs, "resumed_after_reboot": True})
        if self._fix_failure(jobs):
            assessment = {"syntax_ok": False, "reason": self._fix_failure(jobs)}
        elif not self._complete(jobs):
            assessment = {"syntax_ok": False, "reason": "Post-reboot Check did not observe every submitted command."}
        else:
            assessment = await self._stage(rule, "checking_syntax", candidate_id, {
                "scope": scope, "target_effects": plan["target_effects"],
                "finding_statement": plan["finding_statement"],
                "commands": {"check": execution_plan["check_commands"],
                             "fix": execution_plan["fix_commands"]},
                "executions": _executions_without_duplicate_commands(
                    jobs, execution_plan["check_commands"], execution_plan["fix_commands"]),
                "instruction": "Assess the original Check, the previously sent Fix with verified reboot reconnection, and the newly executed post-reboot Check. Set syntax_ok true only when the actual observations meet the stated finding and target-effect criteria. Do not treat an absent reboot exit code as failure when reboot_reconnected is true; that marker requires a new authenticated SSH session. Identify any specific missing result or correction."},
                SYNTAX_SCHEMA, tools=False)
        await self._record(rule, "checking_syntax", candidate_id, {
            "syntax_assessment": assessment, "execution_job_ids": [job["job_id"] for job in jobs],
            "resumed_after_reboot": True})
        feedback = None
        next_attempt = saved["semantic_attempt"]
        if assessment["syntax_ok"]:
            await self._set_stage(rule, "checking_semantic", candidate_id)
            proposal = {"candidate_id": candidate_id, "scope": scope, **plan,
                        "execution_check_commands": execution_plan["check_commands"],
                        "execution_fix_commands": execution_plan["fix_commands"]}
            review = await self.verifier.review_semantic(rule, proposal, jobs)
            if review["approved"]:
                candidate = Candidate(candidate_id=candidate_id, rule_id=rule["rule_id"],
                                      ordinal=int(candidate_id.rsplit("c", 1)[-1]), listener=self.on_candidate)
                return await self._finalize_candidate(rule, candidate, scope, plan, jobs, review)
            feedback = {"checks": review["checks"], "required_changes": review["required_changes"],
                        "execution_job_ids": [job["job_id"] for job in jobs]}
            next_attempt += 1
        else:
            feedback = {"checks": None, "required_changes": [assessment["reason"]],
                        "execution_job_ids": [job["job_id"] for job in jobs]}
        if self.save_reboot_checkpoint:
            self.save_reboot_checkpoint(rule["rule_id"], None)
        if next_attempt > int(self.budgets["target_state_rewrite"]):
            candidate = Candidate(candidate_id=candidate_id, rule_id=rule["rule_id"],
                                  ordinal=int(candidate_id.rsplit("c", 1)[-1]), listener=self.on_candidate)
            candidate.to("FAILED")
            await self._record(rule, "failed", candidate_id,
                               {"failure_context": {"reason": "; ".join(feedback["required_changes"]),
                                                    "rationale": plan["rationale"],
                                                    "check_commands": plan["check_commands"],
                                                    "fix_commands": plan["fix_commands"]}},
                               event_type="candidate_failed")
            return {"candidate_id": candidate_id, "scope": scope, "status": "FAILED",
                    "reason": "; ".join(feedback["required_changes"])}
        return await self._candidate(
            rule, candidate_id, scope, saved["prior"],
            prior_unit_id=saved["prior_unit_id"],
            initial_state={"plan": plan, "execution_plan": execution_plan,
                           "jobs": jobs, "assessment": assessment, "feedback": feedback,
                           "prior_rule": saved["prior_rule"], "semantic_attempt": next_attempt})

    async def process_rule(self, rule):
        """Plan once, then process each candidate in its own conversation."""
        outcomes = []
        try:
            saved = self.load_reboot_checkpoint(rule["rule_id"]) if self.load_reboot_checkpoint else None
            if saved:
                if saved.get("rule_id") != rule["rule_id"] or saved.get("pinned") != rule["pinned"]:
                    raise ValueError("reboot checkpoint does not match the opened rule")
                self._begin_candidate(rule, saved["candidate_id"], saved["scope"])
                current_session, current_ctx, relay = self._contexts[rule["rule_id"]]
                restored = Session.from_checkpoint(saved["generator_session"])
                self.sessions[rule["rule_id"]] = restored
                self._contexts[rule["rule_id"]] = (restored, current_ctx, relay)
                _, verifier_ctx, verifier_relay = self.verifier.sessions[rule["rule_id"]]
                self.verifier.sessions[rule["rule_id"]] = (
                    Session.from_checkpoint(saved["verifier_session"]), verifier_ctx, verifier_relay)
                self._source_context[rule["rule_id"]] = saved["source_context"]
                prior, candidates, outcomes = saved["prior"], saved["candidates"], saved["outcomes"]
                first_ordinal = saved["ordinal"]
                candidate_base = int(saved["candidate_id"].rsplit("c", 1)[-1]) - first_ordinal + 1
            else:
                self._open(rule, "planning")
                await self._set_stage(rule, "planning")
                prior = await self._prior(rule)
                prior_view = self._planning_sources(prior)
                valid_prior_ids = {item["unit_id"] for item in prior["matches"]}
                decomposition = await self._stage(rule, "planning", None, {
                    "srg_id": rule["srg_id"], "srg_rule": rule["srg"], "target_product": self.product,
                    "prior_matches": prior_view,
                    "instruction": "Return the distinct concrete security objectives at rule-title level. Use null when no prior match is relevant to an objective."},
                    CANDIDATES_SCHEMA, tools=False)
                candidates = decomposition["candidates"]
                if valid_prior_ids and any(item["prior_unit_id"] is not None and item["prior_unit_id"] not in valid_prior_ids for item in candidates):
                    decomposition = await self._stage(rule, "planning", None, {
                        "srg_id": rule["srg_id"], "task": "correct_prior_rule_references",
                        "previous_candidates": candidates, "allowed_prior_unit_ids": sorted(valid_prior_ids),
                        "instruction": "Keep the planned scopes. For each objective, use a relevant prior_unit_id copied exactly from the allowed list, or null when none is relevant."
                    }, CANDIDATES_SCHEMA, tools=False)
                    candidates = decomposition["candidates"]
                if len({item["scope"] for item in candidates}) != len(candidates):
                    raise PlanContractError("Generator proposed duplicate candidate scopes")
                if not valid_prior_ids:
                    for item in candidates:
                        item["prior_unit_id"] = None
                elif any(item["prior_unit_id"] is not None and item["prior_unit_id"] not in valid_prior_ids for item in candidates):
                    raise PlanContractError("Generator selected a prior rule outside the exact match list")
                first_ordinal, candidate_base = 1, int(rule.get("candidate_start", 1))
            await self._set_stage(rule, "generating")
            for ordinal, item in enumerate(candidates, 1):
                if ordinal < first_ordinal:
                    continue
                candidate_id = f"{rule['rule_id']}:c{ordinal + candidate_base - 1}"
                self._rule_plan_state[rule["rule_id"]] = {
                    "prior": prior, "candidates": candidates, "outcomes": outcomes,
                    "ordinal": ordinal, "candidate_id": candidate_id}
                if not (saved and ordinal == first_ordinal):
                    self._begin_candidate(rule, candidate_id, item["scope"])
                try:
                    outcome = (await self._resume_reboot_candidate(rule, saved) if saved and ordinal == first_ordinal
                               else await self._candidate(rule, candidate_id, item["scope"], prior,
                                                          prior_unit_id=item["prior_unit_id"]))
                except (LLMFailure, PlanContractError) as exc:
                    ctx = self._contexts[rule["rule_id"]][1]
                    kind = exc.kind if isinstance(exc, LLMFailure) else "invalid_generated_content"
                    attempts = exc.attempts if isinstance(exc, LLMFailure) else None
                    latest = self._latest_plans.get(rule["rule_id"]) or {}
                    await self._record(rule, ctx.stage or "generating_syntax", candidate_id,
                                       {"model_failure": str(exc), "failure_kind": kind,
                                        "attempts": attempts,
                                        "failure_context": {"reason": str(exc), "rationale": latest.get("rationale"),
                                                            "check_commands": latest.get("check_commands") or [],
                                                            "fix_commands": latest.get("fix_commands") or []}},
                                       event_type="candidate_failed")
                    active = self._active_candidates.get(rule["rule_id"])
                    if active is not None and active.state not in ("FINALIZED", "FAILED"):
                        active.to("FAILED")
                    await self._set_stage(rule, "failed", candidate_id)
                    outcome = {"candidate_id": candidate_id, "scope": item["scope"],
                               "status": "FAILED", "reason": str(exc)}
                outcomes.append(outcome)
                if self.save_reboot_checkpoint:
                    self.save_reboot_checkpoint(rule["rule_id"], None)
            status = "DONE" if any(x["status"] == "FINALIZED" for x in outcomes) else "FAILED"
            await self._set_stage(rule, "finalized" if status == "DONE" else "failed")
            return {"rule_id": rule["rule_id"], "status": status,
                    "reason": None,
                    "candidates": outcomes}
        except (LLMFailure, PlanContractError) as exc:
            ctx = self._contexts[rule["rule_id"]][1]
            failed_candidate = ctx.candidate
            kind = exc.kind if isinstance(exc, LLMFailure) else "invalid_generated_content"
            attempts = exc.attempts if isinstance(exc, LLMFailure) else None
            latest = self._latest_plans.get(rule["rule_id"]) or {}
            await self._record(rule, ctx.stage or "planning", failed_candidate,
                               {"model_failure": str(exc), "failure_kind": kind,
                                "attempts": attempts,
                                "failure_context": {"reason": str(exc), "rationale": latest.get("rationale"),
                                    "check_commands": latest.get("check_commands") or [],
                                    "fix_commands": latest.get("fix_commands") or []}},
                               event_type="candidate_failed" if failed_candidate else "rule_failed")
            if failed_candidate:
                active = self._active_candidates.get(rule["rule_id"])
                if active is not None and active.state not in ("FINALIZED", "FAILED"):
                    active.to("FAILED")
                outcomes.append({"candidate_id": failed_candidate, "status": "FAILED", "reason": str(exc)})
            status = "DONE" if any(x["status"] == "FINALIZED" for x in outcomes) else "FAILED"
            await self._set_stage(rule, "finalized" if status == "DONE" else "failed", failed_candidate)
            return {"rule_id": rule["rule_id"], "status": status, "reason": str(exc),
                    "candidates": outcomes}
        finally:
            self.sessions.pop(rule["rule_id"], None)
            self._contexts.pop(rule["rule_id"], None)
            self._context_modes.pop(rule["rule_id"], None)
            self._source_context.pop(rule["rule_id"], None)
            self._active_candidates.pop(rule["rule_id"], None)
            self._latest_plans.pop(rule["rule_id"], None)
            self._rule_plan_state.pop(rule["rule_id"], None)
            self.verifier.close_rule(rule["rule_id"])



