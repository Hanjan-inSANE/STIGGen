"""Version 7: plan Check and Fix, review, observe, and fix findings only."""
from __future__ import annotations

import asyncio
import json
import re
import uuid

from app.components.workflow import Candidate, _now, call_server
from app.components.workflow_6 import (
    Generator as ExecutionGenerator,
    ScopeLost, Verifier as FinalizingVerifier,
)
from app.infra import RunPaused, ToolServerError
from app.llm.client import LLMFailure, StageKind
from app.llm.instructions import load_system
from app.llm.session import Session, ToolBudget
from app.llm.tools import CallContext, ToolRelay


TEXT = {"type": "string", "minLength": 1}
COMMANDS = {"type": "array", "minItems": 1, "items": TEXT,
            "description": "Complete executable shell commands, in execution order; one command per array item."}
STRINGS = {"type": "array", "items": TEXT}
ORDER_SCHEMA = {"type": "object", "additionalProperties": False,
                "required": ["prerequisites"], "properties": {
                    "prerequisites": {"type": "array", "description": "Only direct, defensible prerequisite relationships; [] when none can be established from the supplied requirements.",
                                      "items": {"type": "object", "additionalProperties": False,
                                                "required": ["before", "after"], "properties": {
                                                    "before": {"type": "integer", "minimum": 1, "description": "item_key of the requirement that must be implemented first"},
                                                    "after": {"type": "integer", "minimum": 1, "description": "item_key of the dependent requirement"}}}}}}
SCOPE_SCHEMA = {"type": "object", "additionalProperties": False,
                "required": ["scopes"], "properties": {"scopes": {
                    "type": "array", "minItems": 1, "items": {
                        "type": "object", "additionalProperties": False,
                        "required": ["scope"], "properties": {"scope": {**TEXT,
                            "description": "A complete target-product STIG title naming exactly one inspectable and correctable target and its required state; no commands or extra outcomes."}}}}}}
PLAN_SCHEMA = {"type": "object", "additionalProperties": False,
               "required": ["rationale", "source_references", "check_commands",
                            "finding_statement", "fix_commands"],
               "properties": {
                   "rationale": {**TEXT, "description": "Explain the required effect, evidence that the selected mechanism applies to this target, and how the Fix creates that effect. Identify unverified deployment conditions."},
                   "source_references": {**STRINGS, "description": "IDs of retrieved source units actually used; [] if none. Do not put SRG IDs here."},
                   "check_commands": {**COMMANDS, "description": "Read-only commands that observe the scope state; never modify the target."},
                   "finding_statement": {**TEXT, "description": "Human-readable condition under which the Check is a finding."},
                   "fix_commands": {**COMMANDS, "description": "Complete executable commands to create the compliant state; these become the final STIG Fix."}}}
PLAN_CRITERIA = ("check_read_only", "states_distinguishable", "mechanism_applicable",
                 "fix_targets_scope", "scope_limited")
PLAN_REVIEW_SCHEMA = {"type": "object", "additionalProperties": False,
                      "required": ["checks", "cause", "required_changes"],
                      "properties": {
                          "checks": {"type": "object", "additionalProperties": False,
                                     "required": list(PLAN_CRITERIA),
                                     "properties": {name: {"type": "boolean", "description": "PASS true or FAIL false for " + name.replace("_", " ")}
                                                    for name in PLAN_CRITERIA}},
                          "cause": {"type": "string", "enum": ["check", "fix", "both", "none"],
                                    "description": "Which part needs revision; none only when all checks pass."},
                          "required_changes": {**STRINGS, "description": "Concrete changes needed for failed criteria; [] when all checks pass."}}}
OBSERVATION_SCHEMA = {"type": "object", "additionalProperties": False,
                      "required": ["state", "cause", "reason", "required_changes"],
                      "properties": {
                          "state": {"type": "string", "enum": ["compliant", "noncompliant", "unclear"],
                                    "description": "Your interpretation of the actual Check result for the reviewed scope."},
                          "cause": {"type": "string", "enum": ["check", "fix", "both", "none"],
                                    "description": "none for a definite state; check, fix, or both if unclear and revision is needed."},
                          "reason": {**TEXT, "description": "Evidence-based explanation of the state judgment."},
                          "required_changes": {**STRINGS, "description": "Specific corrections when unclear; [] for a definite state."}}}


def _job_view(job):
    """One compact copy of the raw observation; job IDs remain in durable records."""
    return {"job_id": job.get("job_id"), "job_status": job.get("job_status"),
            "steps": [{"name": step.get("name"),
                       "commands": [cmd.get("text") for cmd in step.get("commands", [])],
                       "observations": [{key: obs.get(key) for key in
                                         ("idx", "exit", "stdout", "stderr", "timed_out")}
                                        for obs in step.get("observations", [])]}
                      for step in job.get("steps", [])]}


def _check_observed(job, expected_count):
    steps = job.get("steps") or []
    observations = (steps[0].get("observations") or []) if len(steps) == 1 else []
    return (job.get("job_status") == "done" and len(steps) == 1 and
            len(observations) == expected_count and
            all(not obs.get("timed_out") for obs in observations))


class Verifier(FinalizingVerifier):
    """The same candidate session judges every observation and the final effect."""

    scope_is_full_title = True

    def _session(self, rule, candidate_id=None):
        skill = self.skills.load("verifier", rule["pinned"]["skills"]["verifier"])
        session = Session(load_system("verifier_7"),
                          ToolBudget(self.budgets["tool_calls_per_rule"],
                                     self.budgets["tool_calls_per_candidate"]),
                          skill_text=skill.get("reference_text", skill["text"]))
        ctx = CallContext("verifier", rule["rule_id"], rule["pinned"], candidate=candidate_id)
        return session, ctx, ToolRelay(self.servers, [])

    async def _cited_source_context(self, rule, references):
        """Read only source units cited by this plan, without a new model search."""
        evidence = []
        seen = set()
        for reference in references:
            unit_id = reference.strip().split()[0] if reference.strip() else ""
            if not unit_id or unit_id in seen:
                continue
            seen.add(unit_id)
            try:
                source = await call_server(self.servers, "search", "read_section", {
                    "unit_id": unit_id, "cursor": 0, "version": rule["pinned"]["search"],
                    "rule": rule["rule_id"], "component": "verifier", "stage": "checking_semantic"})
            except ToolServerError as exc:
                evidence.append({"source_id": unit_id, "unresolved": type(exc).__name__})
            else:
                evidence.append({"source_id": unit_id, "source": source.get("source"),
                                 "text": source.get("text", "")})
        return evidence

    async def review_plan(self, rule, candidate_id, scope, plan):
        sources = await self._cited_source_context(rule, plan["source_references"])
        unresolved = [item["source_id"] for item in sources
                      if item.get("unresolved") or not item.get("text")]
        if unresolved:
            reason = "Resolve the cited source unit IDs before using them: " + ", ".join(unresolved)
            await self._record(rule, candidate_id, "checking_semantic", {
                "failure_context": {"reason": reason, "source_references": plan["source_references"],
                                    "rationale": plan["rationale"],
                                    "check_commands": plan["check_commands"],
                                    "fix_commands": plan["fix_commands"]}}, event_type="verifier_failed")
            return {"approved": False, "cause": "fix", "required_changes": [reason]}
        card = {"mode": "review_plan", "scope": scope, "plan": plan,
                "cited_source_context": sources,
                "instruction": "Judge each named criterion against the scope's required effect, independently of the proposed mechanism. Use cited source text to test the mechanism's conditions. A missing or disabled component does not prove that it is required; its presence alone does not prove the security effect. If applicability or effect is unsupported, reject the premise and request a different mechanism or concrete applicability evidence, rather than instructions to finish configuring it. Check is read-only; Fix is complete and addresses only the scope. Reject extra targets, edits, or security outcomes and unnecessary scripts. Return specific required changes. Do not use the original SRG."}
        result = await self._ask(self.sessions[candidate_id], "checking_semantic", card, PLAN_REVIEW_SCHEMA)
        passed = all(result["checks"][name] is True for name in PLAN_CRITERIA)
        contract_adjustments = []
        if passed:
            if result["cause"] != "none" or result["required_changes"]:
                contract_adjustments.append("aligned approval metadata with all passing criteria")
            result["cause"] = "none"
            result["required_changes"] = []
        else:
            failed = [name for name in PLAN_CRITERIA if result["checks"][name] is False]
            if result["cause"] == "none":
                check_issue = any(name in ("check_read_only", "states_distinguishable", "scope_limited") for name in failed)
                fix_issue = any(name in ("mechanism_applicable", "fix_targets_scope", "scope_limited", "states_distinguishable") for name in failed)
                result["cause"] = "both" if check_issue and fix_issue else "check" if check_issue else "fix"
                contract_adjustments.append("derived revision target from failed criteria")
            if not result["required_changes"]:
                result["required_changes"] = ["Correct the failed criterion: " + name for name in failed]
                contract_adjustments.append("listed failed criteria for Generator revision")
        await self._record(rule, candidate_id, "checking_semantic", {
            "plan_review": result, "contract_adjustments": contract_adjustments, "failure_context": {
                "reason": "; ".join(result["required_changes"]),
                "rationale": plan["rationale"], "check_commands": plan["check_commands"],
                "fix_commands": plan["fix_commands"]}} if not passed else
            {"plan_review": result, "contract_adjustments": contract_adjustments},
            event_type="verifier_failed" if not passed else None)
        return {**result, "approved": passed}

    async def judge(self, rule, candidate_id, phase, observation, *, action=None):
        card = {"mode": "judge_observation", "phase": phase,
                "observation": _job_view(observation),
                "instruction": "Interpret the actual Check output, not a literal string match. State whether the approved scope is compliant, noncompliant, or unclear. Account for command exit, stdout, stderr, and the plan reviewed earlier in this same session. If an action was just executed, judge its result together with this Check. On unclear or a failed action, name the specific correction needed and whether Check or the change command is at fault. Never invent target output."}
        if action is not None:
            card["action"] = {"kind": action["kind"], "execution": _job_view(action["job"])}
        result = await self._ask(self.sessions[candidate_id], "checking_semantic", card, OBSERVATION_SCHEMA)
        contract_adjustments = []
        if result["state"] != "unclear" and result["cause"] != "none":
            result["state"] = "unclear"
            contract_adjustments.append("definite state with a named defect requires revision")
        elif result["state"] != "unclear" and result["required_changes"]:
            result["required_changes"] = []
            contract_adjustments.append("removed optional advice from a definite state judgment")
        if result["state"] == "unclear":
            if result["cause"] == "none":
                result["cause"] = "check"
                contract_adjustments.append("unclassified observation assigned to Check revision")
            if not result["required_changes"]:
                result["required_changes"] = ["Clarify how the Check output establishes the scope state."]
                contract_adjustments.append("added actionable feedback for unclear observation")
        await self._record(rule, candidate_id, "checking_semantic",
                           {"phase": phase, "judgment": result,
                            "contract_adjustments": contract_adjustments,
                            "observation_job_id": observation.get("job_id"),
                            "action_job_id": action["job"].get("job_id") if action else None,
                            "failure_context": {"reason": "; ".join(result["required_changes"]),
                                                "execution_job_ids": [observation.get("job_id")]}}
                           if result["state"] == "unclear" else
                           {"phase": phase, "judgment": result,
                            "contract_adjustments": contract_adjustments,
                            "observation_job_id": observation.get("job_id"),
                            "action_job_id": action["job"].get("job_id") if action else None},
                           event_type="verifier_failed" if result["state"] == "unclear" else None)
        return result


class Generator(ExecutionGenerator):
    """One plan per scope, then code-owned execution and Verifier-owned interpretation."""

    async def _recover(self, rule, candidate_id, *, run_level=False):
        """Restore a snapshot and replay finalized applied fixes in one script."""
        if not run_level:
            await self._stage(rule, candidate_id, "recovering")
        snapshot, checkpoint = await asyncio.to_thread(self.vmware.checkpoint)
        entries = self.ledger.read()
        while True:
            script, numbers = self.ledger.recovery_script(checkpoint)
            # A failed item may have changed the VM before returning an error.
            # Revert again before replaying the remaining fixes.
            await asyncio.to_thread(self.vmware.revert, snapshot)
            if not await self._wait_for_connection(max(300, self.reconnect_wait_s)):
                raise RunPaused(reason="VMware revert did not restore SSH access")
            if not numbers:
                break
            # A new script digest is required after each revert. The Executor's
            # durable result for an earlier replay must never skip this replay.
            script += f"# recovery attempt {uuid.uuid4().hex}\n"
            result = await call_server(self.servers, "executor", "apply_script",
                                       {"script": script, "versions": rule["pinned"]})
            records = await call_server(self.servers, "dashboard_manager", "query", {
                "kind": "execution", "filter": {"job_id": result.get("job_id")}})
            if (len(records or []) != 1 or records[0].get("job_status") != result.get("job_status")
                    or records[0].get("steps") != result.get("steps")):
                raise RunPaused(result.get("job_id"), "Recovery script has no matching execution record")
            observations = [observation for step in result.get("steps", [])
                            for observation in step.get("observations", [])]
            if (result.get("job_status") == "done" and len(observations) == 1
                    and observations[0].get("exit") == 0 and not observations[0].get("timed_out")):
                break
            output = observations[0].get("stdout", "") if observations else ""
            started = re.findall(r"__STIGER_REPLAY_START__(\d+)", output)
            completed = re.findall(r"__STIGER_REPLAY_DONE__(\d+)", output)
            item = started[-1] if started and (not completed or started[-1] != completed[-1]) else "unknown"
            observation = observations[0] if len(observations) == 1 else {}
            exit_code = observation.get("exit")
            if (result.get("job_status") == "done" and not observation.get("timed_out")
                    and isinstance(exit_code, int) and exit_code != 0
                    and item.isdecimal() and int(item) in numbers):
                self.ledger.mark_recovery_skipped(int(item), job_id=result["job_id"],
                                                  exit_code=exit_code)
                await self._record(rule, candidate_id, "recovering",
                                   {"replay_skipped": int(item), "job_id": result["job_id"],
                                    "exit_code": exit_code})
                continue
            await self._record(rule, candidate_id, "recovering",
                               {"replay_failed": item, "job_id": result.get("job_id")})
            raise RunPaused(result.get("job_id"), f"Recovery script failed at fix_data item {item}")
        new_name = (self.vmware.latest_name(len(entries))
                    if hasattr(self.vmware, "latest_name") else f"latest_{len(entries):04d}")
        if snapshot != new_name:
            new_name = await asyncio.to_thread(self.vmware.replace_latest, snapshot, len(entries))
        if not await self._wait_for_connection(max(300, self.reconnect_wait_s)):
            raise RunPaused(reason="VM did not restore SSH after recovery snapshot")
        await self._record(rule, candidate_id, "recovering",
                           {"restored_from": snapshot, "replayed_from": checkpoint + 1,
                            "replayed_items": numbers, "new_snapshot": new_name})

    async def _execute(self, rule, candidate_id, commands, purpose):
        while True:
            job = await self._call_executor(rule, candidate_id, commands, purpose)
            if job.get("job_status") != "connection_failed":
                if job.get("job_status") == "denied":
                    raise ScopeLost("Command execution was denied")
                return job
            if purpose == "fix":
                await self._recover(rule, candidate_id)
                raise ScopeLost("SSH disconnected during Fix; snapshot restored and finalized fixes replayed")
            duration = max(300, self.reconnect_wait_s, 2 * self.measured_reboot_s)
            if await self._wait_for_connection(duration):
                continue
            await self._recover(rule, candidate_id)
            raise ScopeLost("SSH did not reconnect; snapshot restored and finalized fixes replayed")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Target execution is owned by the workflow, after syntax and review.
        self.tools = [tool for tool in self.tools if tool.server == "search"]

    def _session(self, rule, candidate_id=None):
        role = "planner_7" if candidate_id is None else "generator_7"
        skill_text = ""
        if candidate_id is not None:
            skill = self.skills.load("generator", rule["pinned"]["skills"]["generator"])
            skill_text = skill.get("reference_text", skill["text"])
        session = Session(load_system(role),
                          ToolBudget(self.budgets["tool_calls_per_rule"],
                                     self.budgets["tool_calls_per_candidate"]),
                          skill_text=skill_text)
        ctx = CallContext("generator", rule["rule_id"], rule["pinned"], candidate=candidate_id)
        return session, ctx, ToolRelay(self.servers, self.tools)

    async def order_rules(self, items):
        """One order-only model request; Admin persists the result before dispatch."""
        if len(items) < 2:
            return [item["rule_id"] for item in items]
        session = Session(load_system("global_planner_7"),
                          ToolBudget(self.budgets["tool_calls_per_rule"],
                                     self.budgets["tool_calls_per_candidate"]))
        ctx = CallContext("generator", None, {}, stage="planning")
        card = {"mode": "global_order",
                "rules": [{"item_key": item["item_key"], "srg_id": item["srg_id"],
                           "title": item["title"], "discussion": item.get("discussion", "")}
                          for item in items],
                "instruction": "Identify only prerequisite relationships supported by the supplied requirements. Return before/after item_key pairs, not a full order. An optional example is not a prerequisite. Do not write scopes, commands, or reasons."}
        payload = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
        result = await self.llm.run_stage(session, payload, ORDER_SCHEMA, StageKind.RULE,
                                          [], ToolRelay(self.servers, []), ctx,
                                          resume_card=lambda: payload)
        keys = [item["item_key"] for item in items]
        by_key = {item["item_key"]: item["rule_id"] for item in items}
        if len(set(keys)) != len(keys):
            raise ValueError("global planner item_key values must be unique")
        outgoing = {key: set() for key in keys}
        incoming = {key: 0 for key in keys}
        for pair in result["prerequisites"]:
            before, after = pair["before"], pair["after"]
            if before not in by_key or after not in by_key or before == after:
                raise ValueError("global planner returned an invalid prerequisite")
            if after not in outgoing[before]:
                outgoing[before].add(after)
                incoming[after] += 1
        ordered = []
        remaining = set(keys)
        while remaining:
            ready = next((key for key in keys if key in remaining and incoming[key] == 0), None)
            if ready is None:
                raise ValueError("global planner returned cyclic prerequisites")
            ordered.append(by_key[ready])
            remaining.remove(ready)
            for after in outgoing[ready]:
                incoming[after] -= 1
        return ordered

    async def _candidate(self, rule, candidate_id, scope, completed):
        candidate = Candidate(candidate_id=candidate_id, rule_id=rule["rule_id"],
                              ordinal=int(candidate_id.rsplit("c", 1)[-1]), listener=self.on_candidate)
        if self.on_candidate:
            self.on_candidate(candidate)
        context = self._session(rule, candidate_id)
        self.contexts[candidate_id] = context
        self.verifier.begin_candidate(rule, candidate_id)
        plan = None
        feedback = None
        check_rewrites = fix_rewrites = 0
        job_ids = []
        async def fail(reason):
            return await self._failed(rule, candidate, scope, plan, reason)

        try:
            while True:
                await self._stage(rule, candidate_id, "generating_syntax" if plan is None else "adjusting")
                card = {"mode": "plan_candidate" if plan is None else "revise_candidate",
                        "scope": scope, "target_product": self.product}
                if plan is None and completed:
                    card["completed_siblings"] = completed
                if feedback:
                    card["feedback"] = feedback
                plan = await self._ask(context, "generating_syntax", card, PLAN_SCHEMA)
                await self._record(rule, candidate_id, "generating_syntax", {"plan": plan})
                await self._stage(rule, candidate_id, "checking_syntax")
                ordered_commands = plan["check_commands"] + plan["fix_commands"]
                syntax_ok, syntax_job = await self._syntax(rule, candidate_id, ordered_commands)
                job_ids.append(syntax_job.get("job_id"))
                if not syntax_ok:
                    failed = [obs.get("idx", 0) for step in syntax_job.get("steps", [])
                              for obs in step.get("observations", [])
                              if obs.get("exit") != 0 or obs.get("timed_out")]
                    cause = "check" if any(idx <= len(plan["check_commands"]) for idx in failed) else "fix"
                    check_rewrites, fix_rewrites = self._count_rewrite(cause, check_rewrites, fix_rewrites)
                    if self._exhausted(cause, check_rewrites, fix_rewrites):
                        return await fail("syntax rewrite limit reached")
                    feedback = {"cause": cause, "required_changes": ["Correct the shell syntax reported by Executor."],
                                "execution": _job_view(syntax_job)}
                    continue

                await self._stage(rule, candidate_id, "checking_semantic")
                review = await self.verifier.review_plan(rule, candidate_id, scope, plan)
                if not review["approved"]:
                    cause = review["cause"]
                    check_rewrites, fix_rewrites = self._count_rewrite(cause, check_rewrites, fix_rewrites)
                    if self._exhausted(cause, check_rewrites, fix_rewrites):
                        return await fail("; ".join(review["required_changes"]))
                    feedback = {"cause": cause, "required_changes": review["required_changes"]}
                    continue

                await self._stage(rule, candidate_id, "observing")
                initial = await self._execute(rule, candidate_id, plan["check_commands"], "check")
                job_ids.append(initial.get("job_id"))
                if not _check_observed(initial, len(plan["check_commands"])):
                    check_rewrites += 1
                    if self._exhausted("check", check_rewrites, fix_rewrites):
                        return await fail("the initial Check did not produce a complete observation")
                    feedback = {"cause": "check", "required_changes": [
                        "Make every Check command return an observable result without timing out."],
                        "observation": _job_view(initial)}
                    continue
                verdict = await self.verifier.judge(rule, candidate_id, "initial", initial)
                if verdict["state"] == "unclear":
                    cause = verdict["cause"]
                    check_rewrites, fix_rewrites = self._count_rewrite(cause, check_rewrites, fix_rewrites)
                    if self._exhausted(cause, check_rewrites, fix_rewrites):
                        return await fail(verdict["reason"])
                    feedback = {"cause": cause, "required_changes": verdict["required_changes"],
                                "observation": _job_view(initial)}
                    continue

                if verdict["state"] == "compliant":
                    candidate.target_state = {"initial_state": "compliant",
                                              "verified_final_state": "compliant"}
                    check = {"check_commands": plan["check_commands"],
                             "finding_statement": plan["finding_statement"]}
                    fix = {"fix_commands": [*plan["fix_commands"], "# (already compliant)"]}
                    return await self.verifier.finalize(rule, candidate, scope, check, fix, job_ids,
                                                        applied_fix_commands=fix["fix_commands"],
                                                        fix_applied=False)

                outcome = await self._transition(rule, candidate_id, plan, job_ids)
                if outcome["state"] != "compliant":
                    cause = outcome["cause"] or "fix"
                    check_rewrites, fix_rewrites = self._count_rewrite(cause, check_rewrites, fix_rewrites)
                    if self._exhausted(cause, check_rewrites, fix_rewrites):
                        return await fail("; ".join(outcome["required_changes"]) or outcome["reason"])
                    feedback = {"cause": cause, "required_changes": outcome["required_changes"],
                                "execution": outcome["evidence"]}
                    continue

                candidate.target_state = {"scope": scope, "execution_job_ids": job_ids,
                                          "initial_state": verdict["state"],
                                          "verified_final_state": "compliant"}
                check = {"check_commands": plan["check_commands"],
                         "finding_statement": plan["finding_statement"]}
                fix = {"fix_commands": plan["fix_commands"]}
                return await self.verifier.finalize(rule, candidate, scope, check, fix, job_ids,
                                                    applied_fix_commands=plan["fix_commands"],
                                                    fix_applied=True)
        except (ScopeLost, LLMFailure) as exc:
            return await fail(str(exc))
        finally:
            self.contexts.pop(candidate_id, None)
            self.verifier.sessions.pop(candidate_id, None)

    @staticmethod
    def _count_rewrite(cause, checks, fixes):
        return checks + int(cause in ("check", "both")), fixes + int(cause in ("fix", "both"))

    def _exhausted(self, cause, checks, fixes):
        return ((cause in ("check", "both") and checks > int(self.budgets["check_rewrite"])) or
                (cause in ("fix", "both") and fixes > int(self.budgets["fix_rewrite"])))

    async def _transition(self, rule, candidate_id, plan, job_ids):
        await self._stage(rule, candidate_id, "executing_fix")
        action = await self._execute(rule, candidate_id, plan["fix_commands"], "fix")
        job_ids.append(action.get("job_id"))
        await self._stage(rule, candidate_id, "rechecking")
        check = await self._execute(rule, candidate_id, plan["check_commands"], "check")
        job_ids.append(check.get("job_id"))
        observations = [obs for step in action.get("steps", []) for obs in step.get("observations", [])]
        if (action.get("job_status") != "done" or len(observations) != len(plan["fix_commands"]) or
                any(obs.get("exit") != 0 or obs.get("timed_out") for obs in observations)):
            return {"state": "unclear", "cause": "fix",
                    "reason": "the target action did not complete successfully",
                    "required_changes": ["Correct the action that failed on the target."],
                    "evidence": {"action": _job_view(action), "check": _job_view(check)}}
        if not _check_observed(check, len(plan["check_commands"])):
            return {"state": "unclear", "cause": "check",
                    "reason": "the follow-up Check did not produce a complete observation",
                    "required_changes": ["Make every Check command return an observable result without timing out."],
                    "evidence": {"action": _job_view(action), "check": _job_view(check)}}
        await self._stage(rule, candidate_id, "checking_semantic")
        judgment = await self.verifier.judge(rule, candidate_id, "after_fix",
                                             check, action={"kind": "fix", "job": action})
        if judgment["state"] != "compliant":
            return {**judgment,
                    "cause": judgment["cause"] if judgment["cause"] != "none" else "fix",
                    "required_changes": judgment["required_changes"] or
                                        ["The Verifier did not observe the required compliant state."],
                    "evidence": {"action": _job_view(action), "check": _job_view(check)}}
        return {**judgment, "evidence": {"action_job_id": action.get("job_id"),
                                          "check_job_id": check.get("job_id")}}

    async def _failed(self, rule, candidate, scope, plan, reason):
        if candidate.state != "FAILED":
            candidate.to("FAILED")
        await self._record(rule, candidate.candidate_id, "failed", {
            "failure_context": {"reason": reason, "scope": scope,
                                "rationale": plan.get("rationale") if plan else None,
                                "check_commands": plan.get("check_commands", []) if plan else [],
                                "fix_commands": plan.get("fix_commands", []) if plan else []}},
                           event_type="candidate_failed")
        await self._stage(rule, candidate.candidate_id, "failed")
        return {"candidate_id": candidate.candidate_id, "status": "FAILED", "reason": reason}

    async def process_rule(self, rule):
        prior_scopes = rule.get("resume_scopes")
        if prior_scopes is not None:
            scopes = prior_scopes[rule["candidate_start"] - 1:]
            completed = [{"scope": item["scope"], "check_commands": item["check_commands"],
                          "fix_commands": item["fix_commands"]}
                         for item in self.ledger.read()
                         if item["rule_id"] == rule["rule_id"] and
                         int(item["candidate_id"].rsplit(":c", 1)[-1]) < rule["candidate_start"]]
        else:
            await self._stage(rule, None, "planning")
            try:
                planner = self._session(rule)
                result = await self._ask(planner, "planning", {
                    "mode": "planning", "target_product": self.product, "srg": rule["srg"],
                    "instruction": "Return complete target-product STIG titles, one precise inspectable and correctable state per scope. Name the exact target and required state when supported by the SRG or product evidence. Search only when needed to identify a target, requesting few chunks per call. Cover mandatory conditions without duplicating effects; do not write commands. Return only scopes."},
                    SCOPE_SCHEMA, tools=True)
                proposed = [item["scope"] for item in result["scopes"]]
                scopes = list(dict.fromkeys(proposed))
                await self._record(rule, None, "planning", {"scopes": scopes,
                                                            "duplicate_scope_texts_removed": len(proposed) - len(scopes)})
            except LLMFailure as exc:
                await self._record(rule, None, "failed", {"failure_context": {"reason": str(exc)}},
                                   event_type="rule_failed")
                await self._stage(rule, None, "failed")
                return {"candidates": [], "reason": str(exc)}
            completed = []
        outcomes = []
        for index, scope in enumerate(scopes, rule["candidate_start"]):
            candidate_id = f"{rule['rule_id']}:c{index}"
            result = await self._candidate(rule, candidate_id, scope, completed)
            outcomes.append(result)
            if result["status"] == "FINALIZED":
                entry = next(item for item in self.ledger.read() if item["candidate_id"] == candidate_id)
                completed.append({"scope": scope, "check_commands": entry["check_commands"],
                                  "fix_commands": entry["fix_commands"]})
        return {"candidates": outcomes, "reason": None}
