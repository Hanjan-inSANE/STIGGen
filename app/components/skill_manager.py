"""Bootstrap Search and reference skills, then analyze failures for Generator guidance.
The model returns analysis; code validates and versions only Generator skill data during watch."""
import asyncio
import copy
import datetime
import json
import logging
from difflib import SequenceMatcher
from collections.abc import Mapping

import jsonschema

from app.components.workflow import call_server
from app.infra import LLMUnavailable
from app.llm.client import LLMFailure, StageKind
from app.llm.instructions import load_system
from app.llm.session import CAP_REACHED_MESSAGE, ToolLimitReached, Session, ToolBudget
from app.llm.tools import CallContext, ToolRelay, llm_tools_for, to_llm_tool
from app.run_dir import SKILL_AGENTS
from app.state import ENUMS
from tools_srv.search.config import validate_config
from tools_srv.search.guides import GUIDES_SCHEMA

log = logging.getLogger(__name__)

COMPONENT = "skill_manager"
REFERENCE_SKILL_AGENTS = tuple(agent for agent in SKILL_AGENTS if agent != "verifier")

# HM-05 / elements.json enums.version_tool: Modification targets.
TARGETS: tuple[str, ...] = ("search_config",) + tuple(f"skill:{a}" for a in REFERENCE_SKILL_AGENTS)

# TRACE-01/GUIDE §7: Path markers for modification conditions (ii) and (iii).
TRIGGER_PATHS = {"candidate_failed": "PATH:sm_candidate_failed", "rule_failed": "PATH:sm_rule_failed",
                 "scope_rejected": "PATH:sm_scope_rejected", "scope_missing": "PATH:sm_scope_missing",
                 "verifier_failed": "PATH:sm_verifier_failed", "execution_failed": "PATH:sm_execution_failed"}

# ---- LLM-02: JSON schemas (elements.json llm_outputs HM-02_bootstrap / HM-05_modification) ----
_STR = {"type": "string"}
_SOURCE_TEXT = {"type": "string", "minLength": 1}
REFERENCE_SKILL_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "document_routes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"document_id": {**_SOURCE_TEXT, "description": "Copy a document_id from the Search catalog; this selects a document, not a text citation."},
                           "purpose": _SOURCE_TEXT, "search_hint": _SOURCE_TEXT},
            "required": ["document_id", "purpose", "search_hint"]}},
        "interface_facts": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"source_id": {**_SOURCE_TEXT, "description": "A source unit_id whose text was read, or the job_id of a successful nonmutating target probe; not a document_id or source rule_id."},
                           "fact": _SOURCE_TEXT},
            "required": ["source_id", "fact"]}},
        "failure_guidance": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"source_event_id": {**_SOURCE_TEXT, "description": "Copy the exact supplied failure event ID; not a source, requirement, or execution ID."},
                           "note": _SOURCE_TEXT},
            "required": ["source_event_id", "note"]}},
    },
    "required": ["document_routes", "interface_facts"],
}
MODEL_REFERENCE_SKILL_SCHEMA = copy.deepcopy(REFERENCE_SKILL_SCHEMA)
MODEL_REFERENCE_SKILL_SCHEMA["properties"].pop("failure_guidance")
MODEL_GUIDES_SCHEMA = copy.deepcopy(GUIDES_SCHEMA)
_part = MODEL_GUIDES_SCHEMA["items"]["properties"]["rules"]["items"]["properties"]["parts"]["items"]
_part_properties = _part["properties"]
_part.clear()
_part["anyOf"] = [
    {"type": "object", "additionalProperties": False,
     "required": ["unit_id", *pair],
     "properties": {key: _part_properties[key] for key in ("unit_id", *pair)}}
    for pair in (("start", "end"), ("start_text", "end_text"))
]

# Model-facing map entries are converted back to the unchanged Search configuration.
SOURCE_WEIGHTS_SCHEMA = {"type": "array", "items": {
    "type": "object", "additionalProperties": False,
    "required": ["glob", "weight"],
    "properties": {"glob": {"type": "string", "minLength": 1},
                   "weight": {"type": "number", "exclusiveMinimum": 0}}}}


def _prepare_search_config(content, reference_index):
    """Convert one model proposal to Search's exact contract before submission."""
    jsonschema.validate(content, BOOTSTRAP_SCHEMA["properties"]["search_config"])
    weights = {}
    for entry in content["source_weights"]:
        glob = entry["glob"]
        if glob in weights:
            raise ValueError(f"duplicate source weight pattern: {glob!r}")
        weights[glob] = entry["weight"]
    result = {**content, "source_weights": weights}
    removed = []
    if "document_guides" in content:
        guides = []
        for original in content["document_guides"]:
            guide = copy.deepcopy(original)
            if guide.get("rules") and reference_index.get(guide["document_id"]) == "complete":
                removed.append({"document_id": guide["document_id"], "rule_links": len(guide["rules"])})
                del guide["rules"]
            guides.append(guide)
        result["document_guides"] = guides
    errors = validate_config(result)
    if errors:
        raise ValueError("; ".join(errors))
    return result, {"omitted_redundant_rule_links": removed}


BOOTSTRAP_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "search_config": {"type": "object"},
        "skill_sections": {"type": "object", "additionalProperties": False,
                           "properties": {a: MODEL_REFERENCE_SKILL_SCHEMA for a in REFERENCE_SKILL_AGENTS}, "required": list(REFERENCE_SKILL_AGENTS)},
    },
    "required": ["search_config", "skill_sections"],
}
BOOTSTRAP_SCHEMA["properties"]["search_config"] = {
    "type": "object", "additionalProperties": False,
    "required": ["source_weights", "exclude_sources", "default_k", "rerank"],
    "properties": {"source_weights": SOURCE_WEIGHTS_SCHEMA,
                   "exclude_sources": {"type": "array", "items": _STR},
                   "default_k": {"anyOf": [{"type": "integer"}, {"type": "null"}]}, "rerank": {"type": "boolean"},
                   "candidate_k": {"type": "integer", "minimum": 1}, "document_guides": MODEL_GUIDES_SCHEMA}}

FAILURE_ANALYSIS_SCHEMA = {"type": "object", "additionalProperties": False,
    "required": ["guidance"], "properties": {"guidance": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["source_event_id", "note"],
        "properties": {"source_event_id": {**_SOURCE_TEXT, "description": "Copy the exact supplied failure event ID."},
                       "note": {"type": "string", "minLength": 1}}}}}}


def bootstrap_schema(pending, *, include_rule_links=True):
    """Expose only unregistered bootstrap outputs during a validation retry."""
    schema = copy.deepcopy(BOOTSTRAP_SCHEMA)
    if not include_rule_links:
        guides = schema["properties"]["search_config"]["properties"]["document_guides"]
        guides["items"]["properties"].pop("rules", None)
    agents = [agent for agent in REFERENCE_SKILL_AGENTS if f"skill:{agent}" in pending]
    schema["required"] = [key for key in ("search_config",) if key in pending]
    if agents:
        schema["required"].append("skill_sections")
        skill_sections = schema["properties"]["skill_sections"]
        skill_sections["properties"] = {agent: skill_sections["properties"][agent] for agent in agents}
        skill_sections["required"] = agents
    schema["properties"] = {key: schema["properties"][key] for key in schema["required"]}
    return schema
def _now() -> str:
    """HM-07/DM-01: Record timestamp."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _v7_repeated_scope_contexts(prior: list[dict], triggered: list[dict]) -> list[dict]:
    """Use one latest failed candidate per scope, only when a new scope joins the set."""
    first_by_scope = {}
    latest_by_scope = {}
    for item in prior:
        if item["failure_kind"] != "candidate_failed" or not item.get("scope"):
            continue
        scope = item["scope"]
        first_by_scope.setdefault(scope, item["source_event_id"])
        latest_by_scope[scope] = item
    if len(latest_by_scope) < 2:
        return []
    for item in triggered:
        if item["trigger"] != "candidate_failed":
            continue
        content = (item["record"] or {}).get("content") or {}
        scope = (content.get("failure_context") or {}).get("scope")
        if scope and first_by_scope.get(scope) == f"{item['event']['record_id']}#candidate_failed":
            return list(latest_by_scope.values())[-20:]
    return []


class _Relay:
    """HM-02/LLM-01: Bootstrap search cap (D7 bootstrap_search), returning the LLM-04 limit message; otherwise unchanged ToolRelay behavior."""

    def __init__(self, relay: ToolRelay, search_cap: int | None, bootstrap_rule: str | None = None,
                 bootstrap_versions: dict | None = None):
        """HM-02: search_cap = D7 bootstrap_search during bootstrap, None for unlimited search during watch."""
        self.relay = relay
        self.search_cap = search_cap
        self.search_calls = 0
        self.bootstrap_rule = bootstrap_rule
        self.bootstrap_versions = bootstrap_versions

    async def call(self, name, args, ctx):
        """LLM-01: Same contract as ToolRelay.call."""
        if name == "execute":
            if ctx.stage != "bootstrap" or self.bootstrap_rule is None or self.bootstrap_versions is None:
                return {"error": "unknown_tool", "tool": name}
            probe_ctx = CallContext(ctx.component, self.bootstrap_rule, self.bootstrap_versions,
                                    stage="bootstrap", executions=ctx.executions)
            return await self.relay.call(name, args, probe_ctx)
        if name == "search" and self.search_cap is not None:
            if self.search_calls >= self.search_cap:
                raise ToolLimitReached("bootstrap search budget exhausted")
            self.search_calls += 1
        return await self.relay.call(name, args, ctx)


class SkillManager:
    """Skill Manager state is waiting, watching, or modifying."""

    def __init__(self, llm, servers: Mapping, mcp_tools: Mapping, skills, run_id: str, language: str, budgets: Mapping, limits: Mapping,
                 clock=_now, product: str | None = None, workflow_version: str = "4.1"):
        """HM-02: Expose search, fetch, dashboard_query converted from MCP listings; budgets = D7."""
        self.llm = llm
        self.servers = dict(servers)
        self.tools = llm_tools_for(COMPONENT, mcp_tools)
        self.bootstrap_tools = [tool for tool in self.tools
                                if workflow_version != "7" or tool.name != "lookup_rules"]
        if workflow_version in ("4.2", "5"):
            executor_tools = {tool.name: tool for tool in mcp_tools["executor"]}
            self.bootstrap_tools.append(to_llm_tool("execute", executor_tools["execute"]))
        self.skills = skills
        self.run_id = run_id
        self.language = language
        self.product = product
        self.workflow_version = workflow_version
        self.budgets = dict(budgets)
        self.limits = dict(limits)
        self.clock = clock
        self.state = "waiting"
        self._stop = asyncio.Event()
        self._pending = asyncio.Event()
        self._processing_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self.on_failure = None  # GLB-12: async(exception) callback; Admin stops the run when watch fails.

    # ---------------- Shared helpers ----------------
    async def _call(self, server: str, tool: str, args: dict):
        """HM-08: Code-issued calls for reads, events, activity records, and submissions."""
        return await call_server(self.servers, server, tool, args)

    async def _session(self, stage: str, search_cap: int | None, tool_cap: int) -> tuple:
        """HM-02/04: LLM session with current Skill Manager skill (no pinned rule), three tools, current Search version, and no rule in context.
        tool_cap limits total calls (watch: D7 watch_tool_calls), returning the LLM-04 message at the limit."""
        skill = self.skills.load(COMPONENT, self.skills.current(COMPONENT))
        role = ("skill_manager_7" if self.workflow_version == "7" else
                "skill_manager_6" if self.workflow_version == "6" else
                "skill_manager_51" if self.workflow_version == "5.1" else
                "skill_manager_5" if self.workflow_version == "5" else
                "skill_manager_42" if self.workflow_version == "4.2" else COMPONENT)
        session = Session(load_system(role), ToolBudget(tool_cap, tool_cap),
                          skill_text=skill.get("reference_text", skill["text"]))
        search_state = await self._call("search", "versions", {})
        ctx = CallContext(COMPONENT, None, {"search": search_state["current"]}, stage=stage)
        bootstrap_versions = ({"search": search_state["current"],
                               "skills": {COMPONENT: self.skills.current(COMPONENT)},
                               "index_id": search_state["index_id"]}
                              if stage == "bootstrap" and self.workflow_version in ("4.2", "5") else None)
        offered = self.bootstrap_tools if stage == "bootstrap" else self.tools
        return session, ctx, _Relay(ToolRelay(self.servers, offered), search_cap,
                                    f"{self.run_id}:bootstrap" if bootstrap_versions else None,
                                    bootstrap_versions)

    async def _submit(self, target: str, content, reason, source_events) -> dict:
        """HM-05: Submit Search configuration or a skill product section. Return validation and version."""
        if target == "search_config":
            try:
                needs_index = any(isinstance(guide, dict) and guide.get("rules")
                                  for guide in content.get("document_guides", [])) if isinstance(content, dict) else False
                index = await self._reference_index_status() if needs_index else {}
                content, audit = _prepare_search_config(content, index)
            except (KeyError, TypeError, ValueError, jsonschema.ValidationError) as exc:
                return {"ok": False, "reasons": [str(exc)], "version": None}
            out = await self._call("search", "submit_config", {"content": content, "reason": reason, "source_events": list(source_events)})
            if any(audit.values()):
                out = {**out, **audit}
        elif target.startswith("skill:") and target.split(":", 1)[1] in REFERENCE_SKILL_AGENTS:
            agent = target.split(":", 1)[1]
            try:
                jsonschema.validate(content, MODEL_REFERENCE_SKILL_SCHEMA)
            except jsonschema.ValidationError as exc:
                return {"ok": False, "reasons": [f"invalid reference skill: {exc.message}"],
                        "version": None}
            try:
                section = json.dumps(content, ensure_ascii=False, indent=2)
                jsonschema.validate(json.loads(section), REFERENCE_SKILL_SCHEMA)
            except (ValueError, jsonschema.ValidationError) as exc:
                return {"ok": False, "reasons": [str(exc)], "version": None}
            out = self.skills.submit(agent, section, reason, list(source_events))
        else:
            return {"ok": False, "reasons": [f"unknown target {target!r}; expected one of {list(TARGETS)}"], "version": None}
        log.info("PATH:sm_version_validation_fail") if not out.get("ok") else None
        return out

    async def _reference_index_status(self):
        """Read Search's complete document catalog once to identify its built-in rule indexes."""
        cached = getattr(self, "_reference_status", None)
        if cached is not None:
            return cached
        status, cursor = {}, 0
        while True:
            page = await self._call("search", "catalog", {"cursor": cursor, "limit": 50,
                "version": "v000", "rule": None, "component": COMPONENT, "stage": self.state})
            for document in page.get("documents") or []:
                status[document["document_id"]] = document.get("reference_index")
            cursor = page.get("next_cursor")
            if cursor is None:
                break
        self._reference_status = status
        return status

    async def _activity(self, events_seen: list, decision, submissions: list) -> None:
        """HM-07: Record wake time, observed event IDs, modification decision/reason, submitted versions, and validation results. Rejected submissions have no version (GUIDE §4),
        so submissions[{target, version, validation}] contains registered versions only; decision.rejected_submissions retains rejected validation results."""
        registered = [{key: s[key] for key in ("target", "version", "validation")}
                      for s in submissions if s.get("version")]
        rejected = [{"target": s["target"], "validation": s["validation"]} for s in submissions if not s.get("version")]
        decision = dict(decision, rejected_submissions=rejected) if isinstance(decision, dict) else decision
        if isinstance(decision, dict):
            decision["normalized_search_guides"] = [
                {"version": s.get("version"),
                 "omitted_redundant_rule_links": s.get("omitted_redundant_rule_links") or []}
                for s in submissions if s.get("omitted_redundant_rule_links")]
        payload = {"run": self.run_id, "ts": self.clock(), "events_seen": list(events_seen), "decision": decision, "submissions": registered}
        await self._call("dashboard_manager", "write", {"kind": "activity", "payload": payload})

    # ---------------- HM-02 Bootstrap (ADM-04) ----------------
    async def bootstrap(self) -> dict:
        """HM-02/ADM-04: Admin awaits before the first rule. LLM proposes Search settings and two used reference sections; code submits each, including empty values. Retry only invalid items with reasons
        within D7 version_retry. Return {ok: True} when all register, or {ok: False, reason} on LLM-03 exhaustion/repeated parse failure or exhausted submission retries."""
        self.state = "modifying"
        try:
            session, ctx, relay = await self._session("bootstrap", int(self.budgets["bootstrap_search"]), int(self.budgets.get("bootstrap_tool_calls", 30)))
            inventory = await self._call("search", "catalog", {"cursor": 0, "limit": 50,
                "version": ctx.versions["search"], "rule": None, "component": COMPONENT, "stage": "bootstrap"})
            card = {"language": self.language, "task": "bootstrap", "product": self.product,
                    "document_catalog": inventory,
                    "registration_retries_available": int(self.budgets["version_retry"]),
                    "instruction": "Review the catalog (follow next_cursor), describe document purpose from source text, "
                    "and create short source-linked search guides plus reusable management-interface facts. "
                    "For the Generator, identify a reusable way to read native command or interface usage and options. "
                    + ("Confirm an uncertain pattern from source text; cite its exact source unit ID. "
                     if self.workflow_version in ("5.1", "6", "7") else
                     "Confirm an uncertain pattern with a nonmutating execute probe; put the concise pattern first in generator.interface_facts with its exact source unit ID or successful probe job ID. If no reliable pattern is found, omit that fact. ")
                    + "Keep detailed guides in search_config.document_guides. Put only source-linked document routes "
                    "and confirmed interface facts in skill_sections; each section has document_routes and interface_facts arrays. "
                    "Do not add failure_guidance during bootstrap. "
                    "Do not put agent instructions, evidence policy or decisions in these reference data fields. Inspect source sections for document purpose "
                    "and navigation; do not research feature-specific configuration, validation or activation "
                    "procedures before a rule needs them. Return search_config and the "
                    "skill_sections for the offered agents in the final JSON. Missing knowledge means empty arrays inside the required "
                    "structures, never omitted required fields. Express source_weights as an array of "
                    "glob/weight entries (empty array when none); the host converts it to the Search map. "
                    "A document guide requires at least one "
                    "verified evidence_units ID; omit a guide when none is available. "
                    + ("Do not retrieve, map, or summarize earlier STIG rules during bootstrap. "
                       "Document guides describe document navigation only."
                       if self.workflow_version == "7" else
                       "Only documents without a complete built-in rule index need rules entries. "
                       "For such unstructured prior rules, rules entries must cite exact unit_id/start/end source spans "
                       "and verbatim rule_id/control_ids; never invent missing references.")}
            bootstrap_context = card
            pending = {"search_config", *(f"skill:{a}" for a in REFERENCE_SKILL_AGENTS)}
            submissions, retries = [], 0
            while True:
                try:
                    out = await self.llm.run_stage(session, json.dumps(card, ensure_ascii=False, separators=(",", ":")),
                                                   bootstrap_schema(pending, include_rule_links=self.workflow_version != "7"), StageKind.BOOTSTRAP,
                                                   self.bootstrap_tools, relay, ctx, resume_card=lambda: json.dumps(bootstrap_context, ensure_ascii=False, separators=(",", ":")))
                except (LLMFailure, LLMUnavailable) as exc:  # ADM-04: Bootstrap LLM failures, including API unavailability, fail run startup.
                    reason = exc.reason if isinstance(exc, LLMFailure) else exc.message
                    await self._activity([], {"bootstrap": True, "ok": False, "reason": reason}, submissions)
                    return {"ok": False, "reason": f"LLM: {reason}"}
                items = {key: out[key] for key in ("search_config",) if key in out}
                items.update({f"skill:{agent}": value for agent, value in out.get("skill_sections", {}).items()})
                failed = {}
                for target in sorted(pending):
                    res = await self._submit(target, items[target], "bootstrap", [])
                    submissions.append({"target": target, "version": res.get("version"),
                                        "validation": {"ok": bool(res.get("ok")), "reasons": res.get("reasons") or []},
                                        "omitted_redundant_rule_links": res.get("omitted_redundant_rule_links") or []})
                    if not res.get("ok"):
                        failed[target] = res.get("reasons") or []
                pending = set(failed)
                if not pending:
                    await self._activity([], {"bootstrap": True, "ok": True}, submissions)
                    return {"ok": True}
                if retries >= int(self.budgets["version_retry"]):
                    await self._activity([], {"bootstrap": True, "ok": False, "reason": "validation retry limit", "failed": failed}, submissions)
                    return {"ok": False, "reason": f"validation failed after {retries} retries: {failed}"}
                retries += 1
                card = {"language": self.language, "task": "bootstrap", "validation_failed": failed,
                        "registration_retries_available": int(self.budgets["version_retry"]) - retries,
                        "note": "Return only validation_failed targets: top-level search_config or the named agents in skill_sections. "
                                "Accepted targets are retained; do not regenerate them. For search_config, "
                                "source_weights is an array of glob/weight entries."}
        finally:
            self.state = "waiting"

    # ---------------- HM-01/03 Failure-driven analysis ----------------
    def notify_failure(self) -> None:
        """HM-03: Schedule analysis after a failure record is persisted."""
        self._pending.set()

    def start(self) -> asyncio.Task:
        """HM-01: Start the worker and recover unacknowledged failure records."""
        self._task = asyncio.create_task(self.run())
        self._pending.set()
        return self._task

    async def stop(self) -> None:
        """HM-01: Wake the worker and drain remaining failures before shutdown."""
        self._stop.set()
        self._pending.set()
        if self._task is not None:
            await self._task
        else:
            await self.process_pending()

    async def run(self) -> None:
        """HM-03: Process failures when signalled, plus a final drain on shutdown.
        GLB-12: Report tool and API failures to Admin instead of exiting silently."""
        try:
            while not self._stop.is_set():
                await self._pending.wait()
                self._pending.clear()
                if not self._stop.is_set():
                    await self.process_pending()
            await self.process_pending()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — GLB-12
            self.state = "waiting"
            if self.on_failure is None:
                raise
            await self.on_failure(exc)

    async def process_pending(self) -> bool:
        """HM-03: Analyze failures; acknowledge unrelated records without model calls."""
        async with self._processing_lock:
            return await self._process_pending_locked()

    async def _process_pending_locked(self) -> bool:
        self.state = "waiting"
        events = await self._call("dashboard_manager", "events", {"since": None})
        if not events:
            return False
        if not any(event["kind"] in TRIGGER_PATHS for event in events):
            await self._call("dashboard_manager", "ack", {"ids": [event["event_id"] for event in events]})
            return False
        await self._wake(events)
        self.state = "waiting"
        return True

    # ---------------- HM-04 Modification conditions ----------------
    async def _record(self, record_id: str) -> dict | None:
        """HM-04: Retrieve an event's source record by record_id."""
        for kind in ("execution", "evidence"):
            recs = await self._call("dashboard_manager", "query", {"kind": kind, "filter": {"record_id": record_id}})
            if recs:
                return recs[0]
        return None

    async def _triggers(self, events: list, records=None) -> tuple:
        """Select only candidate and rule failures as learning signals."""
        triggered = []
        others = []
        for ev in events:
            if ev["kind"] in TRIGGER_PATHS:
                log.info(TRIGGER_PATHS[ev["kind"]])
                record = (records or {}).get(ev["record_id"]) if records is not None else await self._record(ev["record_id"])
                content = (record or {}).get("content") or {}
                if isinstance(content, dict) and content.get("denied_by_human"):
                    others.append(ev["event_id"])
                else:
                    triggered.append({"event": ev, "record": record, "trigger": ev["kind"]})
            else:
                others.append(ev["event_id"])
        return triggered, [], others

    # ---------------- HM-05 Modification submission ----------------
    async def _wake(self, events: list) -> None:
        """Analyze code-signalled failures; code alone updates Generator guidance."""
        self.state = "watching"
        seen = [e["event_id"] for e in events]
        triggered, _, others = await self._triggers(events)
        if others:
            await self._call("dashboard_manager", "ack", {"ids": others})
        if not triggered:
            await self._activity(seen, {"modification_requested": False, "reason": "no failure signal"}, [])
            return
        self.state = "modifying"
        submissions = []
        contexts = []
        for item in triggered:
            record = item["record"] or {}
            content = record.get("content") or {}
            context = content.get("failure_context") or {}
            if not isinstance(context, dict):
                context = {}
            contexts.append({"source_event_id": item["event"]["event_id"],
                             "rule": record.get("rule"), "candidate": content.get("candidate_id"),
                             "failure_kind": item["trigger"],
                             "reason": context.get("reason") or content.get("reason") or content.get("model_failure"),
                             "rationale": context.get("rationale"),
                             "check_commands": context.get("check_commands") or [],
                             "fix_commands": context.get("fix_commands") or [],
                             "execution_job_ids": context.get("execution_job_ids") or []})
        if getattr(self, "workflow_version", None) in ("6", "7"):
            history = await self._call("dashboard_manager", "query", {"kind": "evidence", "filter": {}})
            prior = []
            for record in history:
                kind = record.get("event_type")
                if kind not in TRIGGER_PATHS:
                    continue
                content = record.get("content") or {}
                failure = content.get("failure_context") or {}
                if content.get("denied_by_human"):
                    continue
                prior.append({"source_event_id": f"{record['record_id']}#{kind}",
                              "rule": record.get("rule"), "candidate": record.get("candidate"),
                              "scope": failure.get("scope"), "failure_kind": kind,
                              "reason": failure.get("reason") or content.get("reason"),
                              "rationale": failure.get("rationale"),
                              "check_commands": failure.get("check_commands") or [],
                              "fix_commands": failure.get("fix_commands") or [],
                              "execution_job_ids": failure.get("execution_job_ids") or []})
            if self.workflow_version == "7":
                contexts = _v7_repeated_scope_contexts(prior, triggered)
            else:
                distinct = {item.get("candidate") or item.get("scope") or item.get("rule") for item in prior}
            if (self.workflow_version == "7" and not contexts) or (self.workflow_version != "7" and len(distinct) < 2):
                await self._call("dashboard_manager", "ack", {"ids": [t["event"]["event_id"] for t in triggered]})
                await self._activity(seen, {"modification_requested": False, "reason": "failure not repeated across scopes"}, [])
                self.state = "waiting"
                return
            if self.workflow_version != "7":
                contexts = prior[-20:]
        try:
            session, ctx, relay = await self._session("watch", None, int(self.budgets["watch_tool_calls"]))
            card = {"language": self.language, "task": "analyze_failures", "failures": contexts,
                    "instruction": "Identify a failure pattern repeated across different scopes. If no supported common cause exists, return an empty guidance array. Use Search only when source evidence is needed. "
                                   "Return at most one short, reusable caution per failure, or an empty array when no reliable lesson follows. "
                                   "Do not paste Check/Fix commands, raw observations, or a finalized rule. "
                                   "Do not propose changes to Search configuration or any skill file."}
            out = await self.llm.run_stage(session, json.dumps(card, ensure_ascii=False, default=str, separators=(",", ":")),
                                           FAILURE_ANALYSIS_SCHEMA, StageKind.SM_WATCH, self.tools, relay, ctx,
                                           resume_card=lambda: json.dumps(card, ensure_ascii=False, default=str, separators=(",", ":")))
            known = {item["source_event_id"]: item for item in contexts}
            current = json.loads(self.skills.product_section("generator", self.skills.current("generator")))
            notes = list(current.get("failure_guidance") or [])
            existing = {item["source_event_id"] for item in notes}
            for item in out["guidance"]:
                event_id, note = item["source_event_id"], item["note"].strip()
                if event_id not in known or event_id in existing or not note or "\n" in note or "```" in note:
                    continue
                commands = known[event_id]["check_commands"] + known[event_id]["fix_commands"]
                if any(command.strip() and (command.strip() in note or
                       SequenceMatcher(None, note.lower(), command.lower(), autojunk=False)
                       .find_longest_match().size >= 32) for command in commands):
                    continue
                notes.append({"source_event_id": event_id, "note": note})
                existing.add(event_id)
            if notes != current.get("failure_guidance", []):
                current["failure_guidance"] = notes
                section = json.dumps(current, ensure_ascii=False, indent=2)
                if notes != json.loads(self.skills.product_section("generator", self.skills.current("generator"))).get("failure_guidance", []):
                    result = self.skills.submit("generator", section, "analyzed failure guidance", [
                        item["source_event_id"] for item in notes])
                    submissions.append({"target": "skill:generator", "version": result.get("version"),
                                        "validation": {"ok": bool(result.get("ok")), "reasons": result.get("reasons") or []}})
        except LLMFailure as exc:
            await self._activity(seen, {"modification_requested": True, "llm_failed": exc.reason, "acked": False}, submissions)
            return
        await self._call("dashboard_manager", "ack", {"ids": [t["event"]["event_id"] for t in triggered if t["event"]["event_id"] in seen]})
        await self._activity(seen, {"modification_requested": True,
                                    "modified": any(s.get("version") for s in submissions)}, submissions)
