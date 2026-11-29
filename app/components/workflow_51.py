"""Version 5.1: generate and review offline; apply finalized Fixes once at run end."""

import copy
import json

from app.components.batch_syntax import check_bash
from app.components.workflow_5 import (
    Candidate, Generator as PreviousGenerator, Verifier as PreviousVerifier,
    PlanContractError, PLAN_SCHEMA, PRIOR_PLAN_SCHEMA, SYNTAX_ADJUST_SCHEMA,
    PRIOR_SYNTAX_ADJUST_SCHEMA, _commands, _effects, _execution_plan,
    _normalize_fix_skip, _normalize_source_references,
)
from app.llm.client import StageKind


CRITERIA = ("check", "fix", "pairing")
REVIEW_SCHEMA = {"type": "object", "additionalProperties": False,
                 "required": ["checks", "required_changes"], "properties": {
                     "checks": {"type": "object", "additionalProperties": False,
                                "required": list(CRITERIA),
                                "properties": {key: {"type": "boolean"} for key in CRITERIA}},
                     "required_changes": {"type": "array", "items": {"type": "string", "minLength": 1}}}}
HANDOFF_SCHEMA = {"type": "object", "additionalProperties": False,
                  "required": ["check_pass", "required_changes"], "properties": {
                      "check_pass": {"type": "boolean"},
                      "required_changes": {"type": "array", "items": {"type": "string", "minLength": 1}}}}


class Verifier(PreviousVerifier):
    system_role = "verifier_51"

    async def review_semantic(self, rule, proposal, executions=None, fix_skipped=False):
        """Judge proposed security behavior without claiming target observations."""
        session, ctx, relay = self.open_rule(rule)
        ctx.stage, ctx.candidate = "checking_semantic", proposal["candidate_id"]
        session.budget.set_candidate(proposal["candidate_id"])
        card = {"mode": "candidate_verification", "stage": "checking_semantic",
                "proposal": {key: proposal[key] for key in
                             ("scope", "title", "rationale", "target_effects", "check_commands",
                              "fix_commands", "finding_statement", "source_references")},
                "validation": "Bash syntax parsed locally; target behavior has not been observed.",
                "instruction": ("Judge the proposed Check, Fix, and their pairing against the stated implementation scope and target effects. "
                                "check: the Check is read-only, reads the claimed state and its stated finding condition distinguishes compliant from noncompliant. "
                                "fix: the Fix changes only the intended state to the stated goal, including persistence when required. "
                                "pairing: the Check reads the same state that Fix changes and can verify the result. "
                                "Do not infer that a command worked merely because its Bash syntax parses. Do not require target execution or observations. "
                                "Mark uncertain or unsupported behavior false. For each false criterion, specify the concrete change needed in required_changes. "
                                "Return the exact offered JSON fields, with no extra fields.")}
        if fix_skipped:
            card["proposal"]["fix_commands"] = ["skipped"]
            card["instruction"] = ("Assess only the Check against the implementation scope and finding condition. "
                                   "Check must be read-only and distinguish the claimed finding. "
                                   "Fix is reserved for a human, so do not judge Fix or pairing. "
                                   "Return check_pass and specific required_changes in the offered JSON schema.")
        text = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
        result = await self.llm.run_stage(session, text, HANDOFF_SCHEMA if fix_skipped else REVIEW_SCHEMA,
                                          StageKind.CANDIDATE, [], relay, ctx, resume_card=lambda: text)
        checks = ({"check": result["check_pass"], "fix": True, "pairing": True}
                  if fix_skipped else result["checks"])
        changes = list(result["required_changes"])
        approved = all(checks.values()) and not changes
        if not approved and not changes:
            changes = [f"Correct the {name} criterion and explain the intended behavior."
                       for name, ok in checks.items() if not ok]
        await self._record(rule["rule_id"], "checking_semantic", None,
                           {"candidate_id": proposal["candidate_id"], "checks": checks,
                            "approved": approved, "required_changes": changes,
                            "validation_mode": "semantic_only",
                            "fix_handoff": "skipped" if fix_skipped else None})
        return {"approved": approved, "checks": checks, "required_changes": changes,
                "reason": "; ".join(changes)}


class Generator(PreviousGenerator):
    system_role = "generator_51"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # An agent can search/read sources, but cannot send any target command.
        self.tools = [tool for tool in self.tools if tool.name != "execute"]

    def _begin_candidate(self, rule, candidate_id, scope):
        super()._begin_candidate(rule, candidate_id, scope)
        outcomes = self._rule_plan_state.get(rule["rule_id"], {}).get("outcomes", [])
        self._source_context[rule["rule_id"]]["completed_siblings"] = [
            {key: copy.deepcopy(item[key]) for key in ("candidate_id", "scope", "target_effects")}
            for item in outcomes if item.get("status") == "FINALIZED"
            and not item.get("human_edited_commands") and item.get("target_effects")]

    async def _candidate(self, rule, candidate_id, scope, prior, prior_unit_id=None, initial_state=None):
        if initial_state is not None:
            raise PlanContractError("5.1 cannot resume a version 5 execution checkpoint")
        candidate = Candidate(candidate_id=candidate_id, rule_id=rule["rule_id"],
                              ordinal=int(candidate_id.rsplit("c", 1)[-1]), listener=self.on_candidate)
        self._active_candidates[rule["rule_id"]] = candidate
        if self.on_candidate:
            self.on_candidate(candidate)
        prior_rule = None
        if prior_unit_id is not None:
            selected = next(item for item in prior["matches"] if item["unit_id"] == prior_unit_id)
            prior_rule = await self._read_prior(rule, selected, "generating_syntax")
            self._source_context[rule["rule_id"]]["current_prior_rule"] = prior_rule
        semantic_limit = int(self.budgets["target_state_rewrite"])
        syntax_limit = int(self.budgets["check_rewrite"]) + int(self.budgets["fix_rewrite"])
        feedback = None
        plan = None

        async def fail(reason):
            await self._record(rule, "failed", candidate_id,
                               {"failure_context": {"reason": reason,
                                "rationale": plan.get("rationale") if plan else None,
                                "check_commands": plan.get("check_commands") if plan else [],
                                "fix_commands": plan.get("fix_commands") if plan else []}},
                               event_type="candidate_failed")
            if candidate.state != "FAILED":
                candidate.to("FAILED")
            await self._set_stage(rule, "failed", candidate_id)
            return {"candidate_id": candidate_id, "scope": scope, "status": "FAILED", "reason": reason}

        for attempt in range(semantic_limit + 1):
            stage = "generating_syntax" if attempt == 0 else "adjusting"
            await self._set_stage(rule, stage, candidate_id)
            card = {"target_product": self.product, "candidate_id": candidate_id,
                    "scope": scope, "prior_rule": prior_rule if attempt == 0 else None,
                    "semantic_feedback": feedback,
                    "limits": {"semantic_adjustments_remaining": semantic_limit - attempt,
                               "syntax_adjustments_per_plan": syntax_limit},
                    "instruction": "Generate concise Check and Fix text for this objective. They will be parsed locally and reviewed semantically, then finalized Fixes will be applied together only after all rules finish. No target execution results exist yet. Use source tools only when needed. Return the offered JSON schema."}
            if attempt == 0:
                siblings = self._source_context[rule["rule_id"]].get("completed_siblings")
                if siblings:
                    card["completed_siblings"] = siblings
            if attempt and plan:
                card["previous_plan"] = plan
            plan = await self._stage(rule, stage, candidate_id, card,
                                     PRIOR_PLAN_SCHEMA if prior_rule else PLAN_SCHEMA,
                                     resume_context={"previous_plan": plan} if attempt else None)
            self._latest_plans[rule["rule_id"]] = plan
            _commands(plan["check_commands"])
            _commands(plan["fix_commands"])
            if any(text.strip().casefold() == "skipped" for text in plan["check_commands"]):
                return await fail("skipped is valid only for a Fix handoff")
            plan["fix_commands"] = _normalize_fix_skip(plan["fix_commands"])
            _effects(plan["target_effects"])
            plan["source_references"], corrections = _normalize_source_references(
                plan["source_references"], rule["srg_id"], candidate_id, prior_rule)
            if corrections:
                await self._record(rule, stage, candidate_id,
                                   {"source_reference_corrections": corrections})
            prior_id = prior_rule["unit_id"] if prior_rule else None
            if prior_id and prior_id not in plan["source_references"]:
                plan["source_references"].insert(0, prior_id)
            unseen = await self._unseen_references(
                rule, [ref for ref in plan["source_references"] if ref != prior_id])
            if unseen:
                if prior_rule:
                    plan["source_references"] = [x for x in plan["source_references"] if x not in unseen]
                    await self._record(rule, stage, candidate_id,
                                       {"source_reference_corrections": [
                                           {"supplied": x, "used": None,
                                            "reason": "source text was not returned"} for x in unseen]})
                else:
                    feedback = {"required_changes": ["Cite only returned source chunk_id/unit_id values or use an empty list."]}
                    if attempt == semantic_limit:
                        return await fail(feedback["required_changes"][0])
                    continue
            try:
                concrete = _execution_plan(plan, prior_rule)
            except PlanContractError as exc:
                feedback = {"required_changes": [str(exc)]}
                if attempt == semantic_limit:
                    return await fail(str(exc))
                continue

            for syntax_attempt in range(syntax_limit + 1):
                await self._set_stage(rule, "checking_syntax", candidate_id)
                checks = {"check": check_bash(concrete["check_commands"]),
                          "fix": {"ok": True, "error": ""} if plan["fix_commands"] == ["skipped"]
                          else check_bash(concrete["fix_commands"])}
                await self._record(rule, "checking_syntax", candidate_id,
                                   {"parser": "bash -n", "checks": checks,
                                    "target_executed": False})
                if all(item["ok"] for item in checks.values()):
                    break
                if syntax_attempt == syntax_limit:
                    return await fail("Bash syntax did not pass: " + "; ".join(
                        f"{key}: {value['error']}" for key, value in checks.items() if not value["ok"]))
                await self._set_stage(rule, "adjusting_syntax", candidate_id)
                changed = await self._stage(rule, "adjusting_syntax", candidate_id, {
                    "scope": scope,
                    "previous_commands": {"check": plan["check_commands"], "fix": plan["fix_commands"]},
                    "syntax_feedback": checks,
                    "syntax_adjustments_remaining": syntax_limit - syntax_attempt,
                    "instruction": "Correct only the Bash parse errors. Preserve the intended security behavior and source references. Return the offered JSON schema."},
                    PRIOR_SYNTAX_ADJUST_SCHEMA if prior_rule else SYNTAX_ADJUST_SCHEMA)
                _commands(changed["check_commands"])
                _commands(changed["fix_commands"])
                if any(text.strip().casefold() == "skipped" for text in changed["check_commands"]):
                    return await fail("skipped is valid only for a Fix handoff")
                plan["check_commands"] = changed["check_commands"]
                plan["fix_commands"] = _normalize_fix_skip(changed["fix_commands"])
                if prior_rule:
                    plan["placeholder_bindings"] = changed["placeholder_bindings"]
                concrete = _execution_plan(plan, prior_rule)

            await self._set_stage(rule, "checking_semantic", candidate_id)
            proposal = {"candidate_id": candidate_id, "scope": scope, **plan}
            review = await self.verifier.review_semantic(
                rule, proposal, fix_skipped=plan["fix_commands"] == ["skipped"])
            if review["approved"]:
                skipped = plan["fix_commands"] == ["skipped"]
                candidate.target_state = {"scope": scope, "title": plan["title"],
                                          "rationale": plan["rationale"],
                                          "source_references": plan["source_references"],
                                          "effects": [] if skipped else plan["target_effects"],
                                          "fix_skipped": skipped,
                                          "placeholder_bindings": plan.get("placeholder_bindings", []),
                                          "execution_job_ids": [],
                                          "semantic_checks": review["checks"],
                                          "validation_mode": "offline_syntax_and_semantic"}
                candidate.check = {"commands": list(plan["check_commands"]),
                                   "finding_statement": plan["finding_statement"]}
                candidate.fix = {"commands": ["USER NEEDS TO FILL IN"] if skipped
                                 else list(plan["fix_commands"])}
                await self._set_stage(rule, "generating_rule", candidate_id)
                result = await self.verifier.finalize(
                    rule, candidate, {"title": plan["title"], "discussion": ""},
                    allow_empty_discussion=True)
                await self._set_stage(rule, "failed" if candidate.state == "FAILED" else "finalized",
                                      candidate_id)
                return {"candidate_id": candidate_id, "scope": scope,
                        "status": candidate.state, "title": plan["title"],
                        "check_commands": list(plan["check_commands"]),
                        "fix_commands": list(candidate.fix["commands"]),
                        "source_references": list(plan["source_references"]),
                        "target_effects": list(plan["target_effects"]),
                        "reason": result.get("reason"), "stig_id": result.get("stig_id"),
                        "human_edited_commands": result.get("human_edited_commands", False)}
            feedback = {"checks": review["checks"],
                        "required_changes": review["required_changes"]}
            if attempt == semantic_limit:
                return await fail(review["reason"])
        raise AssertionError("unreachable semantic attempt")
