"""Workflow 6: review atomic scopes, observe, fix, reobserve, and finalize."""
import asyncio
import json
import shlex
import time
import uuid

from app.components import assembler
from app.components.workflow import Candidate, _commands, _now, call_server
from app.infra import RunPaused
from app.llm.client import LLMFailure, StageKind
from app.llm.instructions import load_system
from app.llm.session import Session, ToolBudget
from app.llm.tools import CallContext, ToolRelay, llm_tools_for


TEXT = {"type": "string", "minLength": 1}
STRINGS = {"type": "array", "items": TEXT}
COMMANDS = {"type": "array", "minItems": 1, "items": TEXT}
SCOPE_SCHEMA = {"type": "object", "additionalProperties": False,
                "required": ["scopes"], "properties": {"scopes": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False, "required": ["scope"],
                    "properties": {"scope": TEXT}}}}}
SCOPE_REVIEW_SCHEMA = {"type": "object", "additionalProperties": False,
                       "required": ["decisions", "missing_requirements"], "properties": {
                           "decisions": {"type": "array", "items": {"type": "object",
                               "additionalProperties": False,
                               "required": ["scope_index", "duplicate", "atomic", "reason"],
                               "properties": {"scope_index": {"type": "integer", "minimum": 0},
                                              "duplicate": {"type": "boolean"},
                                              "atomic": {"type": "boolean"}, "reason": {"type": "string"}}}},
                           "missing_requirements": STRINGS}}
CHECK_SCHEMA = {"type": "object", "additionalProperties": False,
                "required": ["check_commands", "finding_statement"],
                "properties": {"check_commands": COMMANDS, "finding_statement": TEXT}}
FIX_SCHEMA = {"type": "object", "additionalProperties": False,
              "required": ["already_satisfies", "fix_commands"],
              "properties": {"already_satisfies": {"type": "boolean"}, "fix_commands": STRINGS}}
PRE_ITEMS = ("live_setting", "scope_only", "edits_existing", "implements_scope")
PRE_REVIEW_SCHEMA = {"type": "object", "additionalProperties": False,
                     "required": ["checks", "cause", "required_changes"], "properties": {
                         "checks": {"type": "object", "additionalProperties": False,
                                    "required": list(PRE_ITEMS), "properties": {
                                        name: {"type": "boolean"} for name in PRE_ITEMS}},
                         "cause": {"type": ["string", "null"], "enum": ["check", "fix", None]},
                         "required_changes": STRINGS}}
POST_REVIEW_SCHEMA = {"type": "object", "additionalProperties": False,
                      "required": ["satisfied", "cause", "required_changes"], "properties": {
                          "satisfied": {"type": "boolean"},
                          "cause": {"type": ["string", "null"], "enum": ["check", "fix", None]},
                          "required_changes": STRINGS}}


class ScopeLost(Exception):
    """Recovery restored target state, so the interrupted scope must be abandoned."""


class CandidateContractError(ValueError):
    """A schema-shaped model answer contradicts the active scope contract."""


class Verifier:
    def __init__(self, llm, servers, mcp_tools, skills, admin, run_id, product, language,
                 budgets, limits, generator=None, ledger=None):
        self.llm, self.servers, self.skills, self.admin = llm, servers, skills, admin
        self.run_id, self.product, self.language = run_id, product, language
        self.budgets = budgets
        self.ledger = ledger
        self.sessions = {}
        self.finalized = {}
        self.pending = {}
        self.on_failure = None
        self.on_failure_event = None

    def open_rule(self, rule):
        return None

    def close_rule(self, rule_id):
        self.sessions.pop(rule_id, None)

    def _session(self, rule, candidate_id=None):
        skill = self.skills.load("verifier", rule["pinned"]["skills"]["verifier"])
        session = Session(load_system("verifier_6"),
                          ToolBudget(self.budgets["tool_calls_per_rule"],
                                     self.budgets["tool_calls_per_candidate"]),
                          skill_text=skill.get("reference_text", skill["text"]))
        ctx = CallContext("verifier", rule["rule_id"], rule["pinned"], candidate=candidate_id)
        return session, ctx, ToolRelay(self.servers, [])

    async def _ask(self, context, stage, card, schema):
        session, ctx, relay = context
        ctx.stage = stage
        session.budget.set_candidate(ctx.candidate)
        text = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
        return await self.llm.run_stage(session, text, schema,
                                        StageKind.RULE if ctx.candidate is None else StageKind.CANDIDATE,
                                        [], relay, ctx, resume_card=lambda: text)

    async def _record(self, rule, candidate_id, stage, content, event_type=None):
        await call_server(self.servers, "dashboard_manager", "write", {"kind": "evidence", "payload": {
            "run": self.run_id, "rule": rule["rule_id"], "candidate": candidate_id,
            "stage": stage, "component": "verifier", "content": content,
            "event_type": event_type, "ts": _now()}})
        if event_type in ("candidate_failed", "scope_rejected", "scope_missing", "verifier_failed") and self.on_failure_event:
            self.on_failure_event()

    async def review_scopes(self, rule, scopes):
        context = self._session(rule)
        card = {"mode": "scope_review", "srg": rule["srg"], "scopes": scopes,
                "instruction": "For each zero-based scope index, mark duplicate if an earlier scope creates the same state; mark atomic only if it contains one independently checkable state. Report every requirement not represented by any scope. Explain each rejected scope briefly."}
        result = await self._ask(context, "reviewing_scopes", card, SCOPE_REVIEW_SCHEMA)
        decisions = result["decisions"]
        if sorted(item["scope_index"] for item in decisions) != list(range(len(scopes))):
            raise CandidateContractError("scope review must decide each scope index exactly once")
        accepted = [scopes[item["scope_index"]] for item in sorted(decisions, key=lambda d: d["scope_index"])
                    if not item["duplicate"] and item["atomic"]]
        await self._record(rule, None, "reviewing_scopes", {"scopes": scopes,
                           "decisions": decisions, "accepted": accepted,
                           "missing_requirements": result["missing_requirements"]})
        for item in decisions:
            if item["duplicate"] or not item["atomic"]:
                await self._record(rule, None, "reviewing_scopes", {
                    "failure_context": {"reason": item["reason"],
                                        "scope": scopes[item["scope_index"]]}},
                    event_type="scope_rejected")
        for missing in result["missing_requirements"]:
            await self._record(rule, None, "reviewing_scopes", {
                "failure_context": {"reason": missing}}, event_type="scope_missing")
        return accepted

    def begin_candidate(self, rule, candidate_id):
        context = self._session(rule, candidate_id)
        self.sessions[candidate_id] = context
        return context

    async def review_before_fix(self, rule, candidate_id, scope, check, observation, fix):
        card = {"mode": "pre_execution_review", "scope": scope, "check": check,
                "initial_observation": observation, "fix": fix,
                "instruction": "Assess the four named criteria independently. live_setting: Check reads a configuration the product actually uses. scope_only: Fix touches no unrelated target. edits_existing: any existing file is edited without wholesale overwrite; pass if no file edit applies. implements_scope: Check and Fix together implement exactly the stated scope, or the observation proves already_satisfies. A Check that changes state fails. On any failure give specific required changes and cause check or fix; choose check if both are suspect. Never use the original SRG."}
        result = await self._ask(self.sessions[candidate_id], "reviewing_before_fix", card, PRE_REVIEW_SCHEMA)
        passed = all(result["checks"].get(name) is True for name in PRE_ITEMS)
        if passed != (result["cause"] is None) or (not passed and not result["required_changes"]):
            raise CandidateContractError("pre-execution verdict contradicts its criterion results")
        await self._record(rule, candidate_id, "reviewing_before_fix",
                           {**result, "failure_context": {
                               "reason": "; ".join(result["required_changes"]),
                               "check_commands": check["check_commands"],
                               "fix_commands": fix["fix_commands"]}} if not passed else result,
                           event_type="verifier_failed" if not passed else None)
        return {**result, "passed": passed}

    async def review_after_fix(self, rule, candidate_id, scope, check, fix, o0, fix_result, o1):
        card = {"mode": "post_execution_review", "scope": scope, "check": check,
                "fix": fix, "initial_observation": o0, "fix_execution": fix_result,
                "final_observation": o1,
                "instruction": "Decide whether the observed product state now satisfies this scope. If not, identify whether Check observes the state incorrectly or Fix failed to create it. When both are suspect choose check. Give a concrete required change for a failure. Do not use the original SRG."}
        result = await self._ask(self.sessions[candidate_id], "reviewing_after_fix", card, POST_REVIEW_SCHEMA)
        if result["satisfied"] != (result["cause"] is None) or (not result["satisfied"] and not result["required_changes"]):
            raise CandidateContractError("post-execution verdict contradicts its cause")
        await self._record(rule, candidate_id, "reviewing_after_fix",
                           {**result, "failure_context": {
                               "reason": "; ".join(result["required_changes"]),
                               "check_commands": check["check_commands"],
                               "fix_commands": fix["fix_commands"]}} if not result["satisfied"] else result,
                           event_type="verifier_failed" if not result["satisfied"] else None)
        return result

    async def finalize(self, rule, candidate, scope, check, fix, job_ids,
                       applied_fix_commands=None, fix_applied=None):
        commands = (list(applied_fix_commands or []) or
                    (["already satisfies"] if fix.get("already_satisfies") else list(fix["fix_commands"])))
        if fix_applied is None:
            fix_applied = not fix.get("already_satisfies", False)
        fields = assembler.finalize_fields(
            (scope.strip() if getattr(self, "scope_is_full_title", False) else
             f"{self.product} must {scope.rstrip('.')}"), "", list(check["check_commands"]),
            check["finding_statement"], commands, rule["output_metadata"],
            allow_empty_discussion=True)
        candidate.check = {"commands": fields["check_commands"],
                           "finding_statement": fields["finding_statement"]}
        candidate.fix = {"commands": fields["fix_commands"]}
        candidate.target_state = {**(candidate.target_state or {}), "scope": scope,
                                  "execution_job_ids": job_ids, "fix_applied": fix_applied}
        candidate.to("AWAITING_FINALIZE")
        response = await self.admin.request_finalize({"kind": "FINALIZE", "rule": rule["rule_id"],
                                                     "candidate": candidate.candidate_id,
                                                     "fields": fields, "attachment": None})
        if response["status"] == "DENIED":
            candidate.to("FAILED")
            await self._record(rule, candidate.candidate_id, "failed",
                               {"reason": response.get("reason"), "denied_by_human": True},
                               event_type="candidate_failed")
            return {"candidate_id": candidate.candidate_id, "status": "FAILED",
                    "reason": response.get("reason") or "Human rejected final rule"}
        if response["status"] not in ("APPROVED", "EDITED"):
            raise ValueError("final approval must be APPROVED, EDITED, or DENIED")
        approved = response["fields"] if response["status"] == "EDITED" else fields
        body = assembler.rule_body(approved)
        existing = await call_server(self.servers, "dashboard_manager", "query", {
            "kind": "evidence", "filter": {"event_type": "rule_finalized"}})
        old = next((item for item in existing if item.get("candidate") == candidate.candidate_id), None)
        stig_id = old["content"]["stig_id"] if old else f"{self.product}-{len(existing) + 1}"
        if old and old["content"]["rule_body"] != body:
            raise ValueError("finalized candidate body changed across resume")
        if not old:
            await self._record(rule, candidate.candidate_id, "finalize",
                               {"stig_id": stig_id, "rule_body": body,
                                "final_commands": {"check": approved["check_commands"],
                                                   "fix": approved["fix_commands"]},
                                "target_state": candidate.target_state,
                                "execution_job_ids": job_ids,
                                "human_edited_commands": response["status"] == "EDITED"},
                               event_type="rule_finalized")
        self.ledger.append(candidate_id=candidate.candidate_id, rule_id=rule["rule_id"],
                           scope=scope, check_commands=approved["check_commands"],
                           fix_commands=approved["fix_commands"], versions=rule["pinned"],
                           applied=fix_applied)
        candidate.stig_id = stig_id
        self.finalized[candidate.candidate_id] = {"stig_id": stig_id, "rule_body": body}
        candidate.to("FINALIZED")
        return {"candidate_id": candidate.candidate_id, "status": "FINALIZED", "stig_id": stig_id}


class Generator:
    def __init__(self, llm, servers, mcp_tools, skills, verifier, run_id, product, language,
                 budgets, limits, on_candidate=None, on_stage=None, on_execute=None,
                 ledger=None, vmware=None, reconnect_wait_s=300, reconnect_interval_s=10):
        self.llm, self.servers, self.skills, self.verifier = llm, servers, skills, verifier
        self.run_id, self.product, self.language = run_id, product, language
        self.budgets, self.limits = budgets, limits
        self.on_candidate, self.on_stage, self.on_execute = on_candidate, on_stage, on_execute
        self.on_failure_event = None
        self.ledger, self.vmware = ledger, vmware
        self.reconnect_wait_s, self.reconnect_interval_s = reconnect_wait_s, reconnect_interval_s
        self.measured_reboot_s = 0.0
        self.tools = [tool for tool in llm_tools_for("generator", mcp_tools)
                      if tool.name != "dashboard_query"]
        self.contexts = {}

    async def _record(self, rule, candidate_id, stage, content, event_type=None):
        await call_server(self.servers, "dashboard_manager", "write", {"kind": "evidence", "payload": {
            "run": self.run_id, "rule": rule["rule_id"], "candidate": candidate_id,
            "stage": stage, "component": "generator", "content": content,
            "event_type": event_type, "ts": _now()}})
        if event_type in ("candidate_failed", "scope_rejected", "scope_missing", "verifier_failed", "execution_failed") and self.on_failure_event:
            self.on_failure_event()

    async def _stage(self, rule, candidate_id, stage):
        if self.on_stage:
            self.on_stage(rule["rule_id"], stage, candidate_id)
        await self._record(rule, candidate_id, stage, {"stage_started": True})

    def _session(self, rule, candidate_id=None):
        role = "planner_6" if candidate_id is None else "generator_6"
        skill_text = ""
        if candidate_id is not None:
            skill = self.skills.load("generator", rule["pinned"]["skills"]["generator"])
            skill_text = skill.get("reference_text", skill["text"])
        session = Session(load_system(role), ToolBudget(self.budgets["tool_calls_per_rule"],
                                                        self.budgets["tool_calls_per_candidate"]),
                          skill_text=skill_text)
        ctx = CallContext("generator", rule["rule_id"], rule["pinned"], candidate=candidate_id)
        relay = ToolRelay(self.servers, self.tools)
        return session, ctx, relay

    async def _ask(self, context, stage, card, schema, tools=True):
        session, ctx, relay = context
        ctx.stage = stage
        session.budget.set_candidate(ctx.candidate)
        text = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
        offered = self.tools if tools else []
        return await self.llm.run_stage(session, text, schema,
                                        StageKind.RULE if ctx.candidate is None else StageKind.CANDIDATE,
                                        offered, relay, ctx, resume_card=lambda: text)

    async def _connected(self):
        result = await call_server(self.servers, "executor", "status", {})
        return bool(result.get("connected"))

    async def _wait_for_connection(self, duration):
        deadline = time.monotonic() + duration
        started = time.monotonic()
        while True:
            if await self._connected():
                self.measured_reboot_s = max(self.measured_reboot_s, time.monotonic() - started)
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(min(self.reconnect_interval_s, deadline - time.monotonic()))

    async def _call_executor(self, rule, candidate_id, commands, purpose, *, replay=False):
        arguments = {"commands": _commands(commands), "purpose": purpose,
                     "rule": rule["rule_id"], "candidate": candidate_id,
                     "versions": rule["pinned"], "component": "generator"}
        activity = {"id": uuid.uuid4().hex, "kind": "tool", "origin": "engine",
                    "tool": "execute", "arguments": arguments, "rule": rule["rule_id"],
                    "stage": "recovering" if replay else "checking_syntax" if purpose == "probe" else
                             "executing_fix" if purpose == "fix" else "observing",
                    "candidate": candidate_id, "model": None}
        if self.on_execute:
            await self.on_execute({**activity, "phase": "started"})
        try:
            result = await call_server(self.servers, "executor", "execute", arguments)
            if not isinstance(result, dict) or not result.get("job_id"):
                raise ValueError("Executor returned no job identifier")
            records = await call_server(self.servers, "dashboard_manager", "query", {
                "kind": "execution", "filter": {"job_id": result["job_id"]}})
            if len(records or []) != 1:
                raise ValueError("Executor returned no unique durable execution record")
            record = records[0]
            if (record.get("rule") != rule["rule_id"] or
                    record.get("candidate") != candidate_id or
                    record.get("job_status") != result.get("job_status") or
                    record.get("steps") != result.get("steps")):
                raise ValueError("Executor response differs from its durable execution record")
            if result["job_status"] == "done":
                steps = result.get("steps") or []
                if (len(steps) != 1 or steps[0].get("name") != purpose or
                        [(c.get("idx"), c.get("text")) for c in steps[0].get("commands") or []] !=
                        [(c["idx"], c["text"]) for c in arguments["commands"]]):
                    raise ValueError("Executor recorded different commands than those submitted")
        except BaseException as exc:
            if self.on_execute:
                await self.on_execute({**activity, "phase": "error", "error": f"{type(exc).__name__}: {exc}"})
            raise
        if self.on_execute:
            await self.on_execute({**activity, "phase": "returned", "result": result})
        return result

    async def _recover(self, rule, candidate_id):
        await self._stage(rule, candidate_id, "recovering")
        snapshot, checkpoint = await asyncio.to_thread(self.vmware.checkpoint)
        entries = self.ledger.read()
        if checkpoint > len(entries):
            raise ValueError("snapshot checkpoint exceeds finalized fix_data")
        while True:
            await asyncio.to_thread(self.vmware.revert, snapshot)
            if not await self._wait_for_connection(max(300, self.reconnect_wait_s)):
                raise RunPaused(reason="VMware revert did not restore SSH access")
            replay_ok = True
            for item in entries[checkpoint:]:
                if item.get("applied") is False:
                    continue
                commands = [command for command in item["fix_commands"] if command != "already satisfies"]
                if not commands:
                    continue
                job = await self._call_executor({"rule_id": item["rule_id"],
                                                 "pinned": item["versions"]},
                                                item["candidate_id"], commands, "fix", replay=True)
                if job.get("job_status") == "connection_failed":
                    raise RunPaused(job.get("job_id"), "SSH connection lost while replaying finalized fixes")
                if job.get("job_status") == "denied":
                    raise RunPaused(job.get("job_id"), "Replay of finalized fixes was denied")
                if job.get("job_status") != "done" or any(
                    obs.get("exit") != 0 or obs.get("timed_out")
                    for step in job.get("steps", []) for obs in step.get("observations", [])):
                    replay_ok = False
                    await self._record(rule, candidate_id, "recovering",
                                       {"replay_failed": item["number"], "job_id": job.get("job_id")})
                    break
            if replay_ok:
                new_name = await asyncio.to_thread(self.vmware.replace_latest, snapshot, len(entries))
                if not await self._wait_for_connection(max(300, self.reconnect_wait_s)):
                    raise RunPaused(reason="VM did not restore SSH after the disk-only recovery snapshot")
                await self._record(rule, candidate_id, "recovering",
                                   {"restored_from": snapshot, "replayed_from": checkpoint + 1,
                                    "new_snapshot": new_name})
                return
            raise RunPaused(reason=f"Finalized fix replay failed at item {item['number']}; recovery requires inspection")

    async def _execute(self, rule, candidate_id, commands, purpose):
        while True:
            job = await self._call_executor(rule, candidate_id, commands, purpose)
            if job.get("job_status") != "connection_failed":
                if job.get("job_status") == "denied":
                    raise ScopeLost("Command execution was denied")
                return job
            if purpose == "fix":
                raise RunPaused(job.get("job_id"), "SSH connection lost during Fix; execution result is unknown")
            duration = max(300, self.reconnect_wait_s, 2 * self.measured_reboot_s)
            if await self._wait_for_connection(duration):
                continue
            await self._recover(rule, candidate_id)
            raise ScopeLost("SSH did not reconnect; target restored and finalized fixes replayed")

    async def _syntax(self, rule, candidate_id, commands):
        probes = [f"bash -n -c {shlex.quote(command)}" for command in commands]
        job = await self._execute(rule, candidate_id, probes, "probe")
        ok = (job.get("job_status") == "done" and
              len(job.get("steps") or []) == 1 and
              len(job["steps"][0].get("observations") or []) == len(probes) and
              all(obs.get("exit") == 0 and not obs.get("timed_out")
                  for obs in job["steps"][0]["observations"]))
        if not ok:
            await self._record(rule, candidate_id, "checking_syntax", {
                "failure_context": {"reason": "shell syntax check failed",
                                    "check_commands": commands, "execution_job_ids": [job.get("job_id")]}},
                event_type="execution_failed")
        return ok, job

    async def _failed(self, rule, candidate, scope, check, fix, reason):
        if candidate.state != "FAILED":
            candidate.to("FAILED")
        await self._record(rule, candidate.candidate_id, "failed", {
            "failure_context": {"reason": reason, "scope": scope,
                                "check_commands": check.get("check_commands", []) if check else [],
                                "fix_commands": fix.get("fix_commands", []) if fix else []}},
                           event_type="candidate_failed")
        await self._stage(rule, candidate.candidate_id, "failed")
        return {"candidate_id": candidate.candidate_id, "status": "FAILED", "reason": reason}

    async def _candidate(self, rule, candidate_id, scope, completed):
        candidate = Candidate(candidate_id=candidate_id, rule_id=rule["rule_id"],
                              ordinal=int(candidate_id.rsplit("c", 1)[-1]), listener=self.on_candidate)
        if self.on_candidate:
            self.on_candidate(candidate)
        context = self._session(rule, candidate_id)
        self.contexts[candidate_id] = context
        self.verifier.begin_candidate(rule, candidate_id)
        check = fix = o0 = o1 = fix_result = None
        check_feedback = fix_feedback = None
        check_rewrites = fix_rewrites = 0
        job_ids = []
        applied_fix_commands = []
        phase = "check"
        try:
            while True:
                if phase == "check":
                    await self._stage(rule, candidate_id, "writing_check")
                    check = await self._ask(context, "writing_check", {
                        "mode": "write_check", "scope": scope, "target_product": self.product,
                        "completed_siblings": completed, "feedback": check_feedback,
                        "instruction": "Write a read-only Check of this one scope."}, CHECK_SCHEMA)
                    await self._stage(rule, candidate_id, "checking_syntax")
                    ok, job = await self._syntax(rule, candidate_id, check["check_commands"])
                    job_ids.append(job.get("job_id"))
                    if not ok:
                        if check_rewrites >= int(self.budgets["check_rewrite"]):
                            return await self._failed(rule, candidate, scope, check, fix, "Check syntax rewrite limit reached")
                        check_rewrites += 1
                        check_feedback = {"reason": "Check syntax failed", "observation": job}
                        continue
                    await self._stage(rule, candidate_id, "observing")
                    o0 = await self._execute(rule, candidate_id, check["check_commands"], "check")
                    job_ids.append(o0.get("job_id"))
                    phase = "fix"
                    continue

                if phase == "fix":
                    await self._stage(rule, candidate_id, "writing_fix")
                    fix = await self._ask(context, "writing_fix", {
                        "mode": "write_fix", "scope": scope, "check": check,
                        "initial_observation": o0, "feedback": fix_feedback,
                        "instruction": "If O0 proves the scope already satisfied, return already_satisfies=true and no Fix commands; otherwise write the minimal Fix."},
                        FIX_SCHEMA)
                    if bool(fix["fix_commands"]) == bool(fix["already_satisfies"]):
                        raise CandidateContractError("Fix commands must be present exactly when already_satisfies is false")
                    if not fix["already_satisfies"]:
                        await self._stage(rule, candidate_id, "checking_syntax")
                        ok, job = await self._syntax(rule, candidate_id, fix["fix_commands"])
                        job_ids.append(job.get("job_id"))
                        if not ok:
                            if fix_rewrites >= int(self.budgets["fix_rewrite"]):
                                return await self._failed(rule, candidate, scope, check, fix, "Fix syntax rewrite limit reached")
                            fix_rewrites += 1
                            fix_feedback = {"reason": "Fix syntax failed", "observation": job}
                            continue
                    await self._stage(rule, candidate_id, "reviewing_before_fix")
                    pre = await self.verifier.review_before_fix(rule, candidate_id, scope, check, o0, fix)
                    if not pre["passed"]:
                        reason = "; ".join(pre["required_changes"])
                        if pre["cause"] == "check":
                            if check_rewrites >= int(self.budgets["check_rewrite"]):
                                return await self._failed(rule, candidate, scope, check, fix, reason)
                            check_rewrites += 1
                            check_feedback = pre["required_changes"]
                            phase = "check"
                        else:
                            if fix_rewrites >= int(self.budgets["fix_rewrite"]):
                                return await self._failed(rule, candidate, scope, check, fix, reason)
                            fix_rewrites += 1
                            fix_feedback = pre["required_changes"]
                        continue
                    if fix["already_satisfies"]:
                        return await self.verifier.finalize(rule, candidate, scope, check, fix, job_ids, applied_fix_commands)
                    await self._stage(rule, candidate_id, "executing_fix")
                    fix_result = await self._execute(rule, candidate_id, fix["fix_commands"], "fix")
                    job_ids.append(fix_result.get("job_id"))
                    observations = [obs for step in fix_result.get("steps", [])
                                    for obs in step.get("observations", [])]
                    for step in fix_result.get("steps", []):
                        if step.get("name") != "fix":
                            continue
                        commands_by_idx = {cmd["idx"]: cmd["text"] for cmd in step.get("commands", [])}
                        for obs in step.get("observations", []):
                            if obs.get("exit") == 0 and not obs.get("timed_out"):
                                applied_fix_commands.append(commands_by_idx[obs["idx"]])
                    if (fix_result.get("job_status") != "done" or not observations
                            or any(obs.get("exit") != 0 or obs.get("timed_out") for obs in observations)):
                        await self._record(rule, candidate_id, "executing_fix", {
                            "failure_context": {"reason": "Fix command failed on target",
                                                "fix_commands": fix["fix_commands"],
                                                "execution_job_ids": [fix_result.get("job_id")]}},
                            event_type="execution_failed")
                        if fix_rewrites >= int(self.budgets["fix_rewrite"]):
                            return await self._failed(rule, candidate, scope, check, fix, "Fix execution failed")
                        fix_rewrites += 1
                        fix_feedback = {"reason": "Fix execution failed", "observation": fix_result}
                        await self._stage(rule, candidate_id, "observing")
                        o0 = await self._execute(rule, candidate_id, check["check_commands"], "check")
                        job_ids.append(o0.get("job_id"))
                        continue
                    phase = "post"
                    continue

                if phase == "check_after_fix":
                    await self._stage(rule, candidate_id, "writing_check")
                    check = await self._ask(context, "writing_check", {
                        "mode": "rewrite_check_after_fix", "scope": scope,
                        "previous_check": check, "initial_observation": o0,
                        "previous_final_observation": o1, "fix": fix,
                        "feedback": check_feedback,
                        "instruction": "Rewrite only Check. Fix has already run and must not run again."},
                        CHECK_SCHEMA)
                    await self._stage(rule, candidate_id, "checking_syntax")
                    ok, job = await self._syntax(rule, candidate_id, check["check_commands"])
                    job_ids.append(job.get("job_id"))
                    if not ok:
                        if check_rewrites >= int(self.budgets["check_rewrite"]):
                            return await self._failed(rule, candidate, scope, check, fix, "Check syntax rewrite limit reached")
                        check_rewrites += 1
                        check_feedback = {"reason": "Check syntax failed", "observation": job}
                        continue
                    phase = "post"
                    continue

                if phase == "post":
                    await self._stage(rule, candidate_id, "rechecking")
                    o1 = await self._execute(rule, candidate_id, check["check_commands"], "check")
                    job_ids.append(o1.get("job_id"))
                    await self._stage(rule, candidate_id, "reviewing_after_fix")
                    post = await self.verifier.review_after_fix(rule, candidate_id, scope, check, fix, o0, fix_result, o1)
                    if post["satisfied"]:
                        return await self.verifier.finalize(rule, candidate, scope, check, fix, job_ids, applied_fix_commands)
                    reason = "; ".join(post["required_changes"])
                    if post["cause"] == "check":
                        if check_rewrites >= int(self.budgets["check_rewrite"]):
                            return await self._failed(rule, candidate, scope, check, fix, reason)
                        check_rewrites += 1
                        check_feedback = post["required_changes"]
                        phase = "check_after_fix"
                    else:
                        if fix_rewrites >= int(self.budgets["fix_rewrite"]):
                            return await self._failed(rule, candidate, scope, check, fix, reason)
                        fix_rewrites += 1
                        fix_feedback = {"required_changes": post["required_changes"],
                                        "current_observation": o1, "previous_fix_result": fix_result}
                        o0 = o1
                        phase = "fix"
                    continue
                raise RuntimeError(f"unknown scope phase: {phase}")
        except (ScopeLost, CandidateContractError, LLMFailure) as exc:
            return await self._failed(rule, candidate, scope, check, fix, str(exc))
        finally:
            self.contexts.pop(candidate_id, None)
            self.verifier.sessions.pop(candidate_id, None)

    async def process_rule(self, rule):
        await self._stage(rule, None, "planning")
        try:
            planner = self._session(rule)
            proposal = await self._ask(planner, "planning", {
                "mode": "planning", "target_product": self.product, "srg": rule["srg"],
                "instruction": "Return independent atomic product-state scopes. State what must be true; do not design commands or search."},
                SCOPE_SCHEMA, tools=False)
            scopes = [item["scope"] for item in proposal["scopes"]]
            await self._record(rule, None, "planning", {"scopes": scopes})
            await self._stage(rule, None, "reviewing_scopes")
            accepted = await self.verifier.review_scopes(rule, scopes)
        except (CandidateContractError, LLMFailure) as exc:
            await self._record(rule, None, "failed", {"failure_context": {"reason": str(exc)}},
                               event_type="rule_failed")
            await self._stage(rule, None, "failed")
            return {"candidates": [], "reason": str(exc)}
        outcomes, completed = [], []
        for index, scope in enumerate(accepted, rule["candidate_start"]):
            candidate_id = f"{rule['rule_id']}:c{index}"
            result = await self._candidate(rule, candidate_id, scope, completed)
            outcomes.append(result)
            if result["status"] == "FINALIZED":
                entry = next(item for item in self.ledger.read() if item["candidate_id"] == candidate_id)
                completed.append({"scope": scope, "check_commands": entry["check_commands"],
                                  "fix_commands": entry["fix_commands"]})
        return {"candidates": outcomes, "reason": "no scope accepted" if not accepted else None}
