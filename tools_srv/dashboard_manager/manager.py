"""DM-01~05, GLB-04, GLB-09: Dashboard Manager implementation: the sole read/write interface to the Dashboard (records.jsonl, dashboard.md, acked.json under the run directory).
write validates and appends records; query applies filters and DM-05 scope; events/ack derive and acknowledge DM-03 events; export returns all JSON and Markdown.
Only this package opens Dashboard files (GLB-04). Execution records are append-only; there is no update API (GUIDE section 5)."""
import json
import os
import pathlib
import shutil

from app.state import ENUMS
from tools_srv.dashboard_manager.render import admin_conflict_pairs, normalize_target, record_effects, render_md
from tools_srv.errors import InvalidArgument

RECORDS_FILE = "records.jsonl"
ACKED_FILE = "acked.json"
MD_FILE = "dashboard.md"

RECORD_KINDS: tuple[str, ...] = tuple(ENUMS["record_kind"])  # evidence, execution, activity, version (GUIDE section 3 English identifiers)

# Fields transcribed from elements.json records. Fields with |null are NULLABLE.
EVIDENCE_FIELDS = ("run", "rule", "candidate", "stage", "component", "content", "event_type", "ts")
EVIDENCE_NULLABLE = ("rule", "candidate", "event_type")
EXECUTION_FIELDS = ("run", "rule", "candidate", "job_id", "job_kind", "steps", "stopped_at", "job_status", "denied_reason", "versions", "index_id", "ts")
EXECUTION_NULLABLE = ("candidate", "stopped_at", "denied_reason")
STEP_FIELDS = ("name", "commands", "observations", "exec_status")
COMMAND_FIELDS = ("idx", "text", "purpose")
ACTIVITY_FIELDS = ("run", "ts", "events_seen", "decision", "submissions")
SUBMISSION_FIELDS = ("target", "version", "validation")
VERSION_FIELDS = ("tool", "version", "validation", "applied_at", "submitted_by", "source_events")
VERSIONS_REQUIRED = ("search", "skills")
VERSIONS_ALLOWED = ("search", "skills", "models", "skill_hashes", "index_id")

# DM-02 filter keys = elements.json apis.dashboard_manager.query.filter_keys: record_id, rule, candidate, stage, event_type, job_id, exec_status,
# Finalized effect target = target (+target_match in {exact, partial}); version = version.
FILTER_KEYS = ("record_id", "rule", "candidate", "stage", "event_type", "job_id", "exec_status", "target", "target_match", "version")
TARGET_MATCH_MODES = ("exact", "partial")

# DM-03 event kinds from direct execution records and explicit evidence events.
EVENT_KIND_STEP_EXEC_FAILED = "step_exec_failed"
EVENT_KIND_STEP_UNCLASSIFIED = "step_unclassified"
EVENT_KIND_JOB_DENIED = "job_denied"

# DM-05: Allowed scope.component values (the three components with LLMs).
SCOPE_COMPONENTS = ("generator", "verifier", "skill_manager")


class RecordRejected(ValueError):
    """DM-01: Required-field validation failure; reasons contains the violations."""

    def __init__(self, reasons: list):
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


class QueryRejected(InvalidArgument):
    """DM-02/DM-05: Invalid kind/filter/scope (GLB-12(c): return dashboard_query argument-rejection messages to the LLM)."""


def _is_exec_status(v) -> bool:
    """DM-01: Accept only statuses produced by direct Executor calls."""
    return isinstance(v, str) and v in ENUMS["exec_status"]


def _check_fields(obj, fields, nullable, where, reasons) -> bool:
    """DM-01: Required fields present, no unknown fields, and non-null values unless |null is allowed."""
    if not isinstance(obj, dict):
        reasons.append(f"{where}: must be an object")
        return False
    initial = len(reasons)
    for f in fields:
        if f not in obj:
            reasons.append(f"{where}: missing field {f!r}")
        elif obj[f] is None and f not in nullable:
            reasons.append(f"{where}: field {f!r} must not be null")
    for f in obj:
        if f not in fields:
            reasons.append(f"{where}: unknown field {f!r}")
    return len(reasons) == initial


def _enum(value, name, where, reasons, nullable=False):
    if value is None and nullable:
        return
    if value not in ENUMS[name]:
        reasons.append(f"{where}: {value!r} not in {name}")


def validate_record(kind: str, payload) -> list:
    """DM-01: Validate required fields and enums for each record kind. Return violations (empty means valid)."""
    reasons: list = []
    if kind not in RECORD_KINDS:
        return [f"unknown kind {kind!r}"]
    if kind in ("evidence", "agent_call"):
        if kind == "agent_call" and payload.get("event_type") is not None:
            reasons.append("agent_call.event_type must be null")
        if _check_fields(payload, EVIDENCE_FIELDS, EVIDENCE_NULLABLE, "evidence", reasons):
            _enum(payload["stage"], "stage", "evidence.stage", reasons)
            _enum(payload["component"], "component", "evidence.component", reasons)
            _enum(payload["event_type"], "event_type", "evidence.event_type", reasons, nullable=True)
            if not isinstance(payload["ts"], str):
                reasons.append("evidence.ts: must be a string")
    elif kind == "execution":
        if _check_fields(payload, EXECUTION_FIELDS, EXECUTION_NULLABLE, "execution", reasons):
            _enum(payload["job_kind"], "job_kind", "execution.job_kind", reasons)
            _enum(payload["job_status"], "job_status", "execution.job_status", reasons)
            _enum(payload["stopped_at"], "stopped_at", "execution.stopped_at", reasons, nullable=True)
            if not isinstance(payload["ts"], str):
                reasons.append("execution.ts: must be a string")
            versions = payload["versions"]
            if not isinstance(versions, dict):
                reasons.append("execution.versions: must be an object")
            else:
                for k in VERSIONS_REQUIRED:
                    if k not in versions:
                        reasons.append(f"execution.versions: missing {k!r}")
                for k in versions:
                    if payload["job_kind"] == "execute" and k not in VERSIONS_ALLOWED:
                        reasons.append(f"execution.versions: unknown field {k!r}")
            steps = payload["steps"]
            if not isinstance(steps, list):
                reasons.append("execution.steps: must be a list")
            else:
                for i, step in enumerate(steps):
                    where = f"execution.steps[{i}]"
                    if not _check_fields(step, STEP_FIELDS, (), where, reasons):
                        continue
                    _enum(step["name"], "step_name", where + ".name", reasons)
                    if not _is_exec_status(step["exec_status"]):
                        reasons.append(f"{where}.exec_status: {step['exec_status']!r} not in exec_status")
                    if not isinstance(step["commands"], list) or not isinstance(step["observations"], list):
                        reasons.append(f"{where}: commands and observations must be lists")
                        continue
                    for j, cmd in enumerate(step["commands"]):
                        if _check_fields(cmd, COMMAND_FIELDS, (), f"{where}.commands[{j}]", reasons):
                            _enum(cmd["purpose"], "purpose", f"{where}.commands[{j}].purpose", reasons)
    elif kind == "activity":
        if _check_fields(payload, ACTIVITY_FIELDS, (), "activity", reasons):
            if not isinstance(payload["ts"], str):
                reasons.append("activity.ts: must be a string")
            if not isinstance(payload["events_seen"], list):
                reasons.append("activity.events_seen: must be a list")
            subs = payload["submissions"]
            if not isinstance(subs, list):
                reasons.append("activity.submissions: must be a list")
            else:
                for i, s in enumerate(subs):
                    _check_fields(s, SUBMISSION_FIELDS, (), f"activity.submissions[{i}]", reasons)
    elif kind == "version":
        if _check_fields(payload, VERSION_FIELDS, (), "version", reasons):
            _enum(payload["tool"], "version_tool", "version.tool", reasons)
            if not isinstance(payload["source_events"], list):
                reasons.append("version.source_events: must be a list")
    return reasons


def _finalized_conditions(rec: dict) -> list:
    """GLB-07/VER-07: Current effects and historical conditions from finalization evidence."""
    return record_effects(rec)


def project_finalized(rec: dict) -> dict:
    """DM-05/GLB-07: Only fields permitted from another rule's FINALIZED candidate: rule ID, STIG ID, and condition target/operator/value/persistence."""
    content = rec.get("content") if isinstance(rec.get("content"), dict) else {}
    return {
        "rule": rec.get("rule"),
        "stig_id": content.get("stig_id"),
        "conditions": [
            {"target": c.get("target"), "operator": c.get("operator"), "value": c.get("value"), "persistence": c.get("persistence")}
            for c in _finalized_conditions(rec)
        ],
    }


def _versions_values(versions) -> list:
    """DM-02 version filter: Flatten all stored version values, including legacy records."""
    out = []
    if isinstance(versions, dict):
        for v in versions.values():
            out.extend(_versions_values(v) if isinstance(v, dict) else [v])
    return out


def _matches(rec: dict, flt: dict) -> bool:
    """DM-02: Match all filters (AND); a filter inapplicable to the record kind does not match."""
    kind = rec["kind"]
    for key, value in flt.items():
        if key == "target_match":
            continue
        if key == "record_id":
            if rec.get("record_id") != value:
                return False
        elif key == "rule":
            if rec.get("rule") != value:
                return False
        elif key == "candidate":
            if rec.get("candidate") != value:
                return False
        elif key == "stage":
            if kind != "evidence" or rec.get("stage") != value:
                return False
        elif key == "event_type":
            if kind != "evidence" or rec.get("event_type") != value:
                return False
        elif key == "job_id":
            content = rec.get("content") if kind == "evidence" and isinstance(rec.get("content"), dict) else {}
            if not ((kind == "execution" and rec.get("job_id") == value) or (kind == "evidence" and content.get("job_id") == value)):
                return False
        elif key == "exec_status":
            if kind != "execution" or not any(s.get("exec_status") == value for s in rec.get("steps", [])):
                return False
        elif key == "target":
            if kind != "evidence" or rec.get("event_type") != "rule_finalized":
                return False
            mode = flt.get("target_match", "exact")
            want = normalize_target(value)
            targets = [normalize_target(c.get("target")) for c in _finalized_conditions(rec)]
            if not any((t == want) if mode == "exact" else (want in t) for t in targets):
                return False
        elif key == "version":
            if kind == "execution":
                ok = value in _versions_values(rec.get("versions"))
            elif kind == "version":
                ok = rec.get("version") == value
            elif kind == "activity":
                ok = any(isinstance(s, dict) and s.get("version") == value for s in rec.get("submissions", []))
            else:
                ok = False
            if not ok:
                return False
    return True


def _apply_scope(records: list, scope: dict) -> list:
    """DM-05: Generator/Verifier see all own-rule records, and only FINALIZED candidate target state fields from other rules (activity/version records are outside rules and excluded, GLB-07).
    Skill Manager sees all execution/activity/version records and evidence records with event_type."""
    component, rule = scope["component"], scope.get("rule")
    out = []
    for rec in records:
        kind = rec["kind"]
        if component == "skill_manager":
            if kind != "evidence" or rec.get("event_type") is not None:
                out.append(rec)
        else:
            if kind not in ("evidence", "execution"):
                continue
            if rule is not None and rec.get("rule") == rule:
                out.append(rec)
            elif kind == "evidence" and rec.get("event_type") == "rule_finalized":
                out.append(project_finalized(rec))
    return out


class DashboardManager:
    """DM-01~05: Manage one run's Dashboard directory. language is ko or en (DM-04 Markdown language)."""

    def __init__(self, dashboard_dir, language: str = "ko"):
        """DM-04: dashboard_dir = runs/<run_id>/dashboard; create if absent. Continue record_id after existing lines (ADM-09 resume)."""
        self.dir = pathlib.Path(dashboard_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        if language not in ("ko", "en"):
            raise ValueError(f"language must be ko or en: {language!r}")
        self.language = language
        self.records_path = self.dir / RECORDS_FILE
        self.acked_path = self.dir / ACKED_FILE
        self.md_path = self.dir / MD_FILE
        self._count = sum(1 for _ in self._iter_lines())

    # ---- Storage access (GLB-04: do not open these files outside this package) ----
    def _iter_lines(self):
        if not self.records_path.exists():
            return
        with open(self.records_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    yield json.loads(line)

    def _read_all(self) -> list:
        return list(self._iter_lines())

    def migrate_legacy_names(self) -> dict:
        """Convert copied v3 structural names; preserve literal model/command text as evidence."""
        names = {"harness_manager": "skill_manager", "skill:harness_manager": "skill:skill_manager",
                 "try_id": "candidate_id", "previous_tries": "previous_candidates", "tries": "candidates",
                 "active_try": "active_candidate"}

        def convert(value):
            if isinstance(value, dict):
                return {names.get(key, key): convert(item) for key, item in value.items()}
            if isinstance(value, list):
                return [convert(item) for item in value]
            if isinstance(value, str):
                return names.get(value, value)
            return value

        if not self.records_path.exists():
            return {"records": 0, "tokens": {}}
        totals = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0,
                  "cache_creation_input_tokens": 0, "reported_calls": 0, "unreported_calls": 0}
        model_started = set()
        model_finished = set()
        count = 0
        temp = self.records_path.with_suffix(".v4.tmp")
        with temp.open("w", encoding="utf-8") as dest:
            for record in self._iter_lines():
                record = convert(record)
                usage = (record.get("content") or {}).get("llm_usage") if record.get("kind") == "evidence" else None
                if isinstance(usage, dict):
                    reported = bool(usage.get("usage_reported"))
                    totals["reported_calls" if reported else "unreported_calls"] += 1
                    if reported:
                        for key in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_creation_input_tokens"):
                            totals[key] += int(usage.get(key) or 0)
                activity = (record.get("content") or {}).get("agent_activity") if record.get("kind") == "agent_call" else None
                if isinstance(activity, dict) and activity.get("kind") == "model":
                    identifier = activity.get("id")
                    if identifier and activity.get("phase") == "started":
                        model_started.add(identifier)
                    elif identifier and activity.get("phase") in ("returned", "cancelled", "error"):
                        model_finished.add(identifier)
                    if activity.get("phase") == "cancelled":
                        totals["unreported_calls"] += 1
                dest.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
                count += 1
        os.replace(temp, self.records_path)
        self._count = count
        totals["unreported_calls"] += len(model_started - model_finished)
        return {"records": count, "tokens": totals}

    def _read_acked(self) -> set:
        if not self.acked_path.exists():
            return set()
        return set(json.loads(self.acked_path.read_text(encoding="utf-8")))

    # ---- DM-01 ----
    def write(self, kind: str, payload: dict) -> dict:
        """DM-01: Validate, then append one {record_id, kind, ...payload} line to records.jsonl in append mode only. Invalid records raise RecordRejected. Returns {record_id}."""
        reasons = validate_record(kind, payload)
        if reasons:
            raise RecordRejected(reasons)
        self._count += 1
        record_id = f"r{self._count:06d}"
        line = json.dumps({"record_id": record_id, "kind": kind, **payload}, ensure_ascii=False, default=str)
        with open(self.records_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        return {"record_id": record_id}

    # ---- DM-02 / DM-05 ----
    def query(self, kind: str, filter: dict | None = None, scope: dict | None = None) -> list:
        """DM-02: Records of kind matching all filters: record_id, rule, candidate, stage, event_type, job_id, exec_status, target(+target_match), version.
        With scope={component, rule|null}, apply DM-05 and project other rules' finalized candidates to target state fields. No scope means a component-code/tool query."""
        if kind not in RECORD_KINDS:
            raise QueryRejected(f"unknown kind {kind!r}")
        if kind == "agent_call" and scope is not None:
            raise QueryRejected("agent_call is GUI telemetry, not model evidence")
        flt = dict(filter or {})
        unknown = [k for k in flt if k not in FILTER_KEYS]
        if unknown:
            raise QueryRejected(f"unknown filter keys {unknown}")
        if flt.get("target_match", "exact") not in TARGET_MATCH_MODES:
            raise QueryRejected(f"target_match must be one of {TARGET_MATCH_MODES}")
        if scope is not None:
            if not isinstance(scope, dict) or scope.get("component") not in SCOPE_COMPONENTS or set(scope) - {"component", "rule"}:
                raise QueryRejected(f"scope must be {{component ∈ {SCOPE_COMPONENTS}, rule|null}}: {scope!r}")
        records = [r for r in self._read_all() if r["kind"] == kind and _matches(r, flt)]
        if scope is not None:
            records = _apply_scope(records, scope)
        return records

    # ---- DM-03 ----
    def events(self, since: str | None = None) -> list:
        """DM-03: Chronological timeout, unclassified-result, denial, and evidence events. Only unacknowledged events after since(ts).
        Returns [{event_id, kind, record_id, ts}]. IDs are derived deterministically from record IDs and remain stable across resume."""
        acked = self._read_acked()
        out = []
        for rec in self._read_all():
            rid, ts, kind = rec["record_id"], rec.get("ts"), rec["kind"]
            found = []
            if kind == "execution":
                for i, step in enumerate(rec.get("steps", [])):
                    es = step.get("exec_status")
                    if es == "timed_out":
                        found.append((f"{rid}#step{i}#exec_failed", EVENT_KIND_STEP_EXEC_FAILED))
                    if es == "unclassified":
                        found.append((f"{rid}#step{i}#unclassified", EVENT_KIND_STEP_UNCLASSIFIED))
                if rec.get("job_status") == "denied":
                    found.append((f"{rid}#job_denied", EVENT_KIND_JOB_DENIED))
            elif kind == "evidence" and rec.get("event_type"):
                found.append((f"{rid}#{rec['event_type']}", rec["event_type"]))
            for event_id, ekind in found:
                if event_id in acked or (since is not None and ts < since):
                    continue
                out.append({"event_id": event_id, "kind": ekind, "record_id": rid, "ts": ts})
        out.sort(key=lambda e: e["ts"])
        return out

    def ack(self, ids: list) -> dict:
        """DM-03: Store handled event IDs in acked.json (persisted across ADM-09 resume). Returns {}."""
        acked = self._read_acked() | set(ids)
        self.acked_path.write_text(json.dumps(sorted(acked)), encoding="utf-8")
        return {}

    # ---- DM-04 ----
    def export(self) -> dict:
        """DM-04: Export complete JSON records and a readable, configured-language Markdown timeline."""
        records = self._read_all()
        md = render_md(records, self.language)
        self.md_path.write_text(md, encoding="utf-8")
        return {"json": records, "md": md}

    def export_to_files(self) -> dict:
        """Write complete exports without returning all records over MCP."""
        output = self.dir.parent / "output"
        output.mkdir(exist_ok=True)
        json_path = output / "export.json"
        md_path = output / "export.md"
        failure_path = output / "failure_reasons.json"
        conflict_path = output / "conflicts.json"
        json_temp = output / "export.json.tmp"
        md_temp = output / "export.md.tmp"
        failure_temp = output / "failure_reasons.json.tmp"
        conflict_temp = output / "conflicts.json.tmp"
        other_records = []
        failure_reasons = {}
        count = 0
        try:
            with json_temp.open("w", encoding="utf-8") as dest:
                dest.write("[\n")
                for record in self._iter_lines():
                    if count:
                        dest.write(",\n")
                    json.dump(record, dest, ensure_ascii=False, indent=2)
                    if record["kind"] != "agent_call":
                        other_records.append(record)
                        if record["kind"] == "evidence" and record.get("event_type") in ("candidate_failed", "rule_failed"):
                            content = record.get("content") or {}
                            context = content.get("failure_context") or {}
                            reason = content.get("model_failure") or context.get("reason") or content.get("reason")
                            if reason and record.get("rule"):
                                stage = record.get("stage")
                                failure_reasons[record["rule"]] = (
                                    f"{stage.replace('_', ' ').title()}: {reason}" if stage and stage != "failed" else str(reason))
                    count += 1
                dest.write("\n]\n")

            md_temp.write_text(render_md(other_records, self.language), encoding="utf-8")
            os.replace(json_temp, json_path)
            os.replace(md_temp, md_path)
            failure_temp.write_text(json.dumps(failure_reasons, ensure_ascii=False), encoding="utf-8")
            os.replace(failure_temp, failure_path)
            conflict_temp.write_text(json.dumps(admin_conflict_pairs(other_records), ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(conflict_temp, conflict_path)
            shutil.copyfile(md_path, self.md_path)
        finally:
            json_temp.unlink(missing_ok=True)
            md_temp.unlink(missing_ok=True)
            failure_temp.unlink(missing_ok=True)
            conflict_temp.unlink(missing_ok=True)
        return {"records": count}
