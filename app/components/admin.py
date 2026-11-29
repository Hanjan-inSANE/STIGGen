"""ADM-01~09, GLB-08: Admin handles run creation (SRG loading ADM-03, directories GLB-06), bootstrap wait (ADM-04), rule scheduling/concurrency (ADM-05, D5),
approval queues (only COMMAND/FINALIZE, ADM-06/GLB-08), SSE progress (ADM-07), XCCDF/Dashboard/conflict outputs (ADM-08), and pause/resume (ADM-09).
It does not control Generator/Verifier/Skill Manager internal flows (ARCH §3); it supplies rules and receives resulting statuses.

engine_factory(run context) creates an Engine with tool connections and three components. Production ProcessEngineFactory launches four streamable-http
tool processes and connects via MCP (GUIDE §3). Tests inject in-process implementations with the same contract."""
import asyncio
import datetime
import json
import logging
import os
import pathlib
import sqlite3
import subprocess
import sys
import threading
import time
import concurrent.futures
import contextlib
import traceback
import uuid
from dataclasses import dataclass, field

from app import db as dbm
from app.activity import activity_view, merge_activity, protect_activity
from app.components.workflow import Candidate, call_server
from app.infra import InfraError, RunPaused
from app.components.xccdf_io import build_output_xccdf, parse_xccdf_groups
from tools_srv.dashboard_manager.render import HUMAN_MD_MARKER, admin_conflict_pairs, render_md
from app.config import AGENTS, RunConfig
from app.run_dir import create_run_dir
from app.state import ENUMS

log = logging.getLogger(__name__)

RULE_TERMINAL = ("DONE", "FAILED")
APPROVAL_KINDS: tuple[str, ...] = tuple(ENUMS["approval_kind"])  # GLB-08: COMMAND, FINALIZE
FINALIZE_FIELDS = ("title", "discussion", "check_commands", "finding_statement", "fix_commands", "severity", "cci")  # ADM-06
IMMUTABLE_FINALIZE_FIELDS = ("severity", "cci")
RUN_CONFIG_FILE = "run_config.json"  # ADM-09: Public settings without API keys/secrets.
LOG_DIR = "logs"  # GLB-12: Tool server stdout/stderr at runs/<run_id>/logs/<tool>.log.
OUTPUT_DIR = "output"  # ADM-08: Outputs remain downloadable after engine shutdown.
WATCH_SECONDS = 1.0  # Poll target connection and tool process liveness while a run is active.
LOG_TAIL_LINES = 40  # GLB-12: Tool log tail lines attached to incident details.


def log_tail(path, n: int = LOG_TAIL_LINES) -> str:
    """GLB-12: Last n log lines, or empty string if absent."""
    try:
        lines = pathlib.Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-n:])


def _terminate_tool_process(proc) -> None:
    """Stop a launched tool and its children, including the Windows venv Python child."""
    if os.name == "nt" and isinstance(proc, subprocess.Popen):
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10, check=False, creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            log.exception("tool process tree termination failed")
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)

# ADM-07: Group candidate statuses into generation, final approval, and terminal counts.
CANDIDATE_BUCKETS: dict[str, tuple[str, ...]] = {
    "generating": ("ASSEMBLE",),
    "reviewing": ("AWAITING_FINALIZE",),
    "finalized": ("FINALIZED",),
    "failed": ("FAILED",),
}


class RunStateError(ValueError):
    """ADM-10: Removal/regeneration/deletion while RUNNING, or nonexistent rule/candidate."""


def _now() -> str:
    """ADM-05/06: Record timestamp."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class ApprovalError(ValueError):
    """ADM-06: Invalid approval response type, format, or noneditable field."""


# ============================== ADM-06 Approval queue ==============================
class ApprovalQueue:
    """ADM-06/GLB-08: Only COMMAND/FINALIZE approval kinds. COMMAND with always_approve or FINALIZE with always_finalize (revision 29)
    returns APPROVED without queuing. Otherwise persist a PENDING approval_request and asynchronously await human respond()."""

    def __init__(self, conn, run_id: str, broker, always_approve: bool, clock=_now, always_finalize: bool = False):
        """ADM-06: always_approve controls commands; always_finalize controls rule finalization. Both can be toggled in the GUI."""
        self.conn = conn
        self.run_id = run_id
        self.broker = broker
        self.always_approve = bool(always_approve)
        self.always_finalize = bool(always_finalize)
        self.clock = clock
        self._waiters: dict[str, asyncio.Future] = {}

    async def request(self, kind: str, payload: dict, rule_id=None, candidate_id=None) -> dict:
        """ADM-06: Request → response: COMMAND {status: APPROVED|DENIED, reason}; FINALIZE {status: APPROVED} or {status: EDITED, fields}."""
        archived = self.conn.execute("SELECT archived FROM run WHERE run_id=?", (self.run_id,)).fetchone()
        if archived is None or archived[0]:
            raise ApprovalError("legacy run is read-only")
        if kind not in APPROVAL_KINDS:
            raise ApprovalError(f"approval kind must be one of {APPROVAL_KINDS}: {kind!r}")
        if kind == "COMMAND" and self.always_approve:
            return {"status": "APPROVED", "reason": None}
        if kind == "FINALIZE" and self.always_finalize:  # GLB-08 (revision 29).
            return {"status": "APPROVED"}
        approval_id = None
        if kind == "FINALIZE" and candidate_id is not None:  # ADM-09: Reuse requests pending before resume.
            row = self.conn.execute("SELECT approval_id FROM approval_request WHERE run_id=? AND kind='FINALIZE' AND candidate_id=? AND status='PENDING'",
                                    (self.run_id, candidate_id)).fetchone()
            if row:
                approval_id = row[0]
                self.conn.execute("UPDATE approval_request SET payload_json=? WHERE approval_id=?", (json.dumps(payload, ensure_ascii=False), approval_id))
        if approval_id is None:
            approval_id = f"a-{uuid.uuid4().hex[:10]}"
            self.conn.execute("INSERT INTO approval_request(approval_id, run_id, rule_id, candidate_id, kind, payload_json, status, created_at) "
                              "VALUES (?,?,?,?,?,?,?,?)", (approval_id, self.run_id, rule_id, candidate_id, kind, json.dumps(payload, ensure_ascii=False),
                                                           "PENDING", self.clock()))
        self.conn.commit()
        fut = asyncio.get_running_loop().create_future()
        self._waiters[approval_id] = fut
        self.broker.publish(self.run_id, "approval", {"approval_id": approval_id, "kind": kind, "rule": rule_id, "candidate": candidate_id})
        try:
            return await fut
        finally:
            self._waiters.pop(approval_id, None)

    def row(self, approval_id: str) -> dict | None:
        """ADM-06: One approval request."""
        cur = self.conn.execute("SELECT * FROM approval_request WHERE approval_id=?", (approval_id,))
        r = cur.fetchone()
        return dict(zip([d[0] for d in cur.description], r)) if r else None

    def pending(self) -> list:
        """ADM-06/07: Pending requests for this run, excluding candidates removed under ADM-10."""
        cur = self.conn.execute("SELECT * FROM approval_request WHERE run_id=? AND status='PENDING' AND (candidate_id IS NULL OR candidate_id NOT IN "
                                "(SELECT candidate_id FROM candidate WHERE removed_at IS NOT NULL)) ORDER BY created_at", (self.run_id,))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    @staticmethod
    def validate_response(kind: str, payload: dict, response: dict) -> dict:
        """ADM-06: COMMAND → APPROVED/DENIED. FINALIZE → APPROVED/EDITED/DENIED; severity and CCI cannot be edited."""
        status = response.get("status")
        if kind == "COMMAND":
            if status == "APPROVED":
                return {"status": "APPROVED", "reason": None}
            if status == "DENIED":
                reason = response.get("reason")
                return {"status": "DENIED", "reason": (str(reason) if reason else None)}
            raise ApprovalError("COMMAND response must be APPROVED or DENIED")
        if status == "APPROVED":
            return {"status": "APPROVED"}
        if status == "DENIED":
            reason = response.get("reason")
            return {"status": "DENIED", "reason": str(reason) if reason else None}
        if status != "EDITED":
            raise ApprovalError("FINALIZE response must be APPROVED, EDITED, or DENIED")
        fields = dict(response.get("fields") or {})
        missing = [f for f in FINALIZE_FIELDS if f not in fields]
        if missing:
            raise ApprovalError(f"EDITED must carry the same fields: missing {missing}")
        original = payload.get("fields") or {}
        for f in IMMUTABLE_FINALIZE_FIELDS:
            if fields[f] != original.get(f):
                raise ApprovalError(f"{f} cannot be edited")
        for f in ("check_commands", "fix_commands"):
            if not isinstance(fields[f], list) or not all(isinstance(x, str) for x in fields[f]):
                raise ApprovalError(f"{f} must be a list of command strings")
        return {"status": "EDITED", "fields": {f: fields[f] for f in FINALIZE_FIELDS}}

    def respond(self, approval_id: str, response: dict) -> dict:
        """ADM-06: Validate and record a human response, then return it to the waiting request."""
        row = self.row(approval_id)
        if row is None:
            raise ApprovalError(f"no approval request {approval_id}")
        archived = self.conn.execute("SELECT archived FROM run WHERE run_id=?", (self.run_id,)).fetchone()
        if archived is None or archived[0]:
            raise ApprovalError("legacy run is read-only")
        if row["status"] != "PENDING":
            raise ApprovalError(f"approval request {approval_id} is already {row['status']}")
        resp = self.validate_response(row["kind"], json.loads(row["payload_json"]), response)
        self.conn.execute("UPDATE approval_request SET status=?, response_json=?, resolved_at=? WHERE approval_id=?",
                          (resp["status"], json.dumps(resp, ensure_ascii=False), self.clock(), approval_id))
        self.conn.commit()
        fut = self._waiters.get(approval_id)
        if fut is not None and not fut.done():
            fut.set_result(resp)
        self.broker.publish(self.run_id, "approval_resolved", {"approval_id": approval_id, "status": resp["status"]})
        return resp


class ExecutorAdminBridge:
    """EX-03/EX-05 ↔ ADM-06/09: In-process Executor-facing Admin interface; HTTP /internal/approval and /internal/notify use the same methods."""

    def __init__(self, admin: "Admin", run_id: str):
        """EX-03/EX-05: admin, run_id."""
        self.admin = admin
        self.run_id = run_id

    async def request_command_approval(self, payload: dict) -> dict:
        """EX-03: COMMAND approval."""
        return await self.admin.runs[self.run_id].queue.request("COMMAND", payload)

    async def notify_connection_failed(self, info: dict) -> None:
        """EX-05/GLB-12: Connection failure stops the entire run; record Executor's reason in the incident."""
        await self.admin.notify_connection_failed(self.run_id, info)


class VerifierAdminBridge:
    """VER-07 ↔ ADM-06: In-process Verifier FINALIZE requests."""

    def __init__(self, admin: "Admin", run_id: str):
        """ADM-06: admin, run_id."""
        self.admin = admin
        self.run_id = run_id

    async def request_finalize(self, payload: dict) -> dict:
        """ADM-06: FINALIZE returns immediate APPROVED with automatic finalization, otherwise asks a human (GLB-08/D10 revision 29)."""
        return await self.admin.runs[self.run_id].queue.request("FINALIZE", payload, payload.get("rule"), payload.get("candidate"))


# ============================== Engine ==============================
@dataclass
class Engine:
    """ADM-05: Per-run engine: tool servers, three components, skill library. Clean up with close()."""
    servers: dict
    skills: object
    generator: object
    verifier: object
    skill_manager: object
    closers: list = field(default_factory=list)
    procs: dict = field(default_factory=dict)  # GLB-12: Tool name → (Popen, log path); empty for in-process engines.

    def dead_servers(self) -> list:
        """GLB-12: Exited tool processes as (name, exit code, log path)."""
        return [(name, proc.returncode, log_path) for name, (proc, log_path) in self.procs.items() if proc.poll() is not None]

    def close(self) -> None:
        """ADM-04/GUIDE §3: Clean up connections/processes in reverse order; terminate processes and await exit."""
        # Stop tool work before waiting for MCP client threads to close. A client
        # can otherwise spend its entire join timeout on an active tool request.
        for proc, _log_path in self.procs.values():
            try:
                _terminate_tool_process(proc)
            except Exception:
                log.exception("engine process termination failed")
        for c in reversed(self.closers):
            try:
                c()
            except Exception:  # noqa: BLE001 — Continue all cleanup.
                log.exception("engine close step failed")


@dataclass
class RunContext:
    """ADM-01/05: In-memory active run state: settings including unpersisted API keys/secrets, engine, approval queue, and scheduler task."""
    run_id: str
    config: RunConfig
    run_dir: pathlib.Path
    queue: ApprovalQueue
    engine: Engine | None = None
    supply_task: asyncio.Task | None = None
    rule_tasks: dict = field(default_factory=dict)
    paused: bool = False
    watch_task: asyncio.Task | None = None  # GLB-12: Tool server liveness monitor.
    startup: dict | None = None  # ADM-07 (revision 31): Startup/resume progress {stage, server, t0}.
    needs_secrets: bool = False  # ADM-09 (revision 31): Reconstructed public settings awaiting API keys/target secret.
    startup_task: asyncio.Task | None = None
    stop_task: asyncio.Task | None = None
    lifecycle_generation: int = 0  # ADM-09: Stop invalidates in-flight startup/resume/completion work.
    activity_rows: dict = field(default_factory=dict)
    activity_active: dict = field(default_factory=dict)
    activity_loaded: bool = False
    status_versions: dict | None = None
    target_status: dict | None = None
    target_probe: asyncio.Task | None = None
    vm_restored: bool = False  # A run switch may need boot time before Executor SSH is ready.

    def set_startup(self, stage: str, server: str | None = None) -> None:
        """ADM-07 (revision 31): Update startup/resume stage; elapsed time starts at the first stage."""
        t0 = self.startup["t0"] if self.startup else time.monotonic()
        self.startup = {"stage": stage, "server": server, "t0": t0}


class Admin:
    """ADM-01~09: runs maps run IDs to RunContext instances opened in this process."""

    def __init__(self, db_path, runs_root, broker, engine_factory, clock=_now):
        """ADM-05: db_path = Admin SQLite(§5-A), runs_root = runs/, engine_factory(admin, ctx, bootstrap: bool) → Engine."""
        # Web server and engine share a connection; request handling is sequential on the event loop, with no concurrent writes.
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.execute("PRAGMA foreign_keys = ON")
        dbm.init_db(self.conn)
        self.runs_root = pathlib.Path(runs_root)
        self.broker = broker
        self.engine_factory = engine_factory
        self.clock = clock
        self.runs: dict[str, RunContext] = {}
        self._dm_lock = asyncio.Lock()  # ADM-08 (revision 32): Only one temporary Dashboard Manager for stopped-run output queries at a time.
        self._vm_switch_locks: dict[str, asyncio.Lock] = {}
        self._failure_tooltip_cache: dict[str, tuple[tuple, dict[str, str]]] = {}
        # Reconcile statuses written by older versions that marked a source rule
        # FAILED even though at least one of its generated rules was finalized.
        self.conn.execute(
            "UPDATE rule_item SET status='DONE' WHERE status='FAILED' "
            "AND EXISTS (SELECT 1 FROM run r WHERE r.run_id=rule_item.run_id AND r.archived=0) "
            "AND EXISTS "
            "(SELECT 1 FROM candidate c WHERE c.rule_id=rule_item.rule_id "
            "AND c.status='FINALIZED' AND c.removed_at IS NULL)"
        )
        self.conn.commit()
        for row in self._rows("SELECT run_id FROM run WHERE status='RUNNING'"):  # GLB-12(g): Runs left RUNNING without an engine.
            if self.has_queued(row["run_id"]):
                self._record_incident(row["run_id"], InfraError("admin_restarted", "admin", "the Admin process was restarted while the run was running"))
            self._set_run_status(row["run_id"], "PAUSED")

    # ---------------- GLB-12 Incidents ----------------
    def _record_incident(self, run_id: str, err: BaseException, rule_id=None, candidate_id=None) -> dict:
        """GLB-12: Record an Admin SQLite incident and log. Noninfrastructure exceptions use internal_error with traceback details."""
        if isinstance(err, InfraError):
            kind, component, message, detail = err.kind, err.component, err.message, err.detail
        else:
            kind, component, message = "internal_error", "engine", f"{type(err).__name__}: {err}"
            detail = "".join(traceback.format_exception(type(err), err, err.__traceback__))
        if isinstance(err, InfraError) and err.__cause__ is not None:
            detail = (detail or "") + "\n" + "".join(traceback.format_exception(type(err.__cause__), err.__cause__, err.__cause__.__traceback__))
        row = {"incident_id": f"i-{uuid.uuid4().hex[:10]}", "run_id": run_id, "ts": self.clock(), "kind": kind, "component": component,
               "rule_id": rule_id, "candidate_id": candidate_id, "message": message, "detail": detail}
        self.conn.execute("INSERT INTO incident(incident_id, run_id, ts, kind, component, rule_id, candidate_id, message, detail) VALUES "
                          "(:incident_id, :run_id, :ts, :kind, :component, :rule_id, :candidate_id, :message, :detail)", row)
        self.conn.commit()
        log.error("GLB-12 incident %s run=%s %s %s rule=%s: %s", row["incident_id"], run_id, kind, component, rule_id, message)
        self.broker.publish(run_id, "incident", {k: row[k] for k in ("incident_id", "kind", "component", "rule_id", "message")})
        return row

    def embedding_db(self, run_id: str) -> dict | None:
        """ADM-07 (revision 31): Embedding DB metadata {name, path, built_at, model, documents, chunks}: loaded DB or this run's runs/<id>/search.
        Return None if not built yet."""
        from tools_srv.search.index import db_info

        ctx = self.context(run_id)
        if ctx.config.dev_artifacts_path:
            row = self.run_row(run_id)
            if row and row.get("index_id"):
                info = db_info(self.runs_root / "_search_cache" / row["index_id"])
                if info is not None:
                    return info
        return db_info(ctx.config.embedding_db_path or (ctx.run_dir / "search"))

    def startup_progress(self, run_id: str | None = None) -> dict | None:
        """ADM-07 (revision 31): Startup/resume progress {run_id, stage, server, elapsed_s, search}. Search progress comes from
        runs/<id>/search/progress.json {phase, done, total, item} (SR-01) only during Search startup. Missing run_id selects the starting run; return None when idle."""
        ctxs = [self.runs[run_id]] if run_id in self.runs else [] if run_id else list(self.runs.values())
        ctx = next((c for c in ctxs if c.startup), None)
        if ctx is None:
            return None
        st = dict(ctx.startup)
        out = {"run_id": ctx.run_id, "stage": st["stage"], "server": st["server"], "elapsed_s": int(time.monotonic() - st["t0"]), "search": None}
        if st["server"] == "search":
            try:
                out["search"] = json.loads((ctx.run_dir / "search" / "progress.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return out

    def incidents(self, run_id: str, open_only: bool = False) -> list:
        """GLB-12: Incidents, newest first; open_only selects those not yet resumed."""
        sql = "SELECT * FROM incident WHERE run_id=?" + (" AND resolved_at IS NULL" if open_only else "") + " ORDER BY ts DESC"
        return self._rows(sql, (run_id,))

    async def halt(self, run_id: str, err: BaseException, rule_id=None, candidate_id=None) -> None:
        """GLB-12: Record the first infrastructure incident and stop the run, without reporting shutdown failures as new incidents."""
        ctx = self.context(run_id)
        if ctx.paused:
            return  # In-flight calls can fail after the first incident begins shutdown.
        if isinstance(err, InfraError) and err.kind == "mcp_connection" and ctx.engine is not None:
            server = getattr(ctx.engine, "procs", {}).get(err.component)
            if server is not None:
                proc, log_path = server
                exit_code = proc.poll()
                state = f"tool process {err.component}: pid={proc.pid}, exit_code={exit_code if exit_code is not None else 'running'}"
                tail = log_tail(log_path)
                err.detail = "\n".join(part for part in (state, err.detail, tail) if part)
        try:
            self._record_incident(run_id, err, rule_id, candidate_id)
        finally:
            # GLB-12: Incident-storage failure must never prevent shutdown.
            if not ctx.paused or ctx.engine is not None:
                await self._stop(ctx, "halted")

    async def notify_connection_failed(self, run_id: str, info: dict) -> None:
        """EX-05/GLB-12(a): Halt on Executor connection-failure notification."""
        self._writable_run(run_id)
        log.info("PATH:connection_failed")
        await self.halt(run_id, RunPaused(info.get("job_id"), f"connection to the target system failed during {info.get('job_kind')}: {info.get('reason')}"),
                        rule_id=info.get("rule"))

    async def _stop(self, ctx: RunContext, event: str) -> None:
        """GLB-12/ADM-09: Set PAUSED, stop active rules, pending FINALIZE tasks, and monitors, then terminate all tool processes, preventing queued Executor jobs
        from executing. Close pending COMMAND approvals as DENIED with run halted."""
        me = asyncio.current_task()
        if ctx.stop_task is not None and ctx.stop_task is not me and not ctx.stop_task.done():
            await ctx.stop_task
            return
        ctx.stop_task = me
        ctx.paused = True
        ctx.lifecycle_generation += 1
        self._set_run_status(ctx.run_id, "PAUSED")
        tasks = [t for t in ctx.rule_tasks.values()]
        # A rule task can call halt() from inside the supply task's gather().
        # Cancelling that parent here also cancels this halt operation before
        # the incident and tool cleanup have completed.
        called_from_rule = me in ctx.rule_tasks.values()
        if ctx.supply_task is not None and not called_from_rule:
            tasks.append(ctx.supply_task)
        if ctx.startup_task is not None:
            tasks.append(ctx.startup_task)
        if ctx.engine is not None:
            tasks += [t for ts in ctx.engine.verifier.pending.values() for t in ts]
            hm_task = getattr(ctx.engine.skill_manager, "_task", None)
            if hm_task is not None:
                tasks.append(hm_task)
        if ctx.watch_task is not None:
            tasks.append(ctx.watch_task)
        if ctx.target_probe is not None:
            tasks.append(ctx.target_probe)
        cancelled = [t for t in tasks if t is not me and not t.done()]
        for t in cancelled:
            t.cancel()
        if cancelled:
            _done, pending = await asyncio.wait(cancelled, timeout=5)
            if pending:
                log.warning("run tasks did not stop within five seconds; terminating tool processes")
        for row in ctx.queue.pending():
            if row["kind"] == "COMMAND":
                try:
                    ctx.queue.respond(row["approval_id"], {"status": "DENIED", "reason": "run halted"})
                except ApprovalError:
                    pass
        if ctx.engine is not None:
            try:
                self._sync_finalized(ctx)
                self._xccdf_from_memory(ctx.run_id, ctx.engine)
            except Exception:
                log.exception("could not prepare the stopped run's XCCDF download")
        eng, ctx.engine = ctx.engine, None
        ctx.target_status = None
        ctx.target_probe = None
        try:
            if eng is not None:
                await asyncio.to_thread(eng.close)
            self.broker.publish(ctx.run_id, event, {"run_id": ctx.run_id})
        finally:
            ctx.stop_task = None

    def _start_watch(self, ctx: RunContext) -> None:
        """GLB-12: Monitor liveness and target state without blocking dashboard requests."""
        async def watch() -> None:
            while True:
                await asyncio.sleep(WATCH_SECONDS)
                eng = ctx.engine
                dead = eng.dead_servers() if eng is not None else []
                if dead:
                    name, code, log_path = dead[0]
                    err = InfraError("tool_server_exited", name, f"the {name} process exited with code {code}", log_tail(log_path))
                    ctx.watch_task = None
                    await self.halt(ctx.run_id, err)
                    return
                if eng is not None and ctx.config.workflow_version not in ("6", "7"):
                    if ctx.target_probe is None:
                        ctx.target_probe = asyncio.create_task(call_server(eng.servers, "executor", "status", {}))
                    elif ctx.target_probe.done():
                        probe, ctx.target_probe = ctx.target_probe, None
                        try:
                            target = probe.result()
                        except Exception as exc:
                            if ctx.engine is eng and not ctx.paused:
                                ctx.watch_task = None
                                await self.halt(ctx.run_id, exc)
                            return
                        ctx.target_status = target
                        if ctx.engine is eng and not target.get("connected") and ctx.config.workflow_version not in ("6", "7"):
                            ctx.watch_task = None
                            await self.halt(ctx.run_id, RunPaused(reason="target connection check failed"))
                            return
        if ctx.watch_task is not None and not ctx.watch_task.done():
            ctx.watch_task.cancel()
        ctx.watch_task = asyncio.create_task(watch())

    # ---------------- SQLite ----------------
    def _rows(self, sql: str, args=()) -> list:
        """ADM-05: SELECT results as a list of dictionaries."""
        cur = self.conn.execute(sql, args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def run_row(self, run_id: str) -> dict | None:
        """ADM-07: One run."""
        rows = self._rows("SELECT * FROM run WHERE run_id=?", (run_id,))
        return rows[0] if rows else None

    def list_runs(self) -> list:
        """ADM-07: Show only runs created for the current workflow."""
        return self._rows("SELECT * FROM run WHERE archived=0 ORDER BY created_at DESC")

    def legacy_runs(self) -> list:
        """Preserve prior runs for read-only analysis outside the ordinary GUI list."""
        return self._rows("SELECT * FROM run WHERE archived=1 ORDER BY created_at DESC")

    def rules(self, run_id: str) -> list:
        """ADM-05/07: Rules in seq order."""
        return self._rows("SELECT * FROM rule_item WHERE run_id=? ORDER BY seq", (run_id,))

    async def rule_failure_reasons(self, run_id: str, rows: list | None = None) -> dict[str, str]:
        """Show the last recorded failure for each failed rule without reading Dashboard storage directly."""
        failed = {row["rule_id"]: row for row in (rows if rows is not None else self.rules(run_id))
                  if row["status"] == "FAILED"}
        ctx = self.context(run_id)
        run_status = self.run_row(run_id)["status"]
        signature = (run_status, ctx.engine is not None,
                     tuple((rule_id, row.get("closed_at"), row.get("failure_reason"))
                           for rule_id, row in failed.items()))
        cached = self._failure_tooltip_cache.get(run_id)
        if cached is not None and cached[0] == signature:
            return cached[1]
        reasons = {rule_id: row["failure_reason"] for rule_id, row in failed.items()
                   if row.get("failure_reason")}
        if failed:
            try:
                if ctx.engine is not None:
                    records = []
                    for event_type in ("candidate_failed", "rule_failed"):
                        records.extend(await call_server(ctx.engine.servers, "dashboard_manager", "query", {
                            "kind": "evidence", "filter": {"event_type": event_type}}) or [])
                elif run_status == "COMPLETED":
                    summary = ctx.run_dir / OUTPUT_DIR / "failure_reasons.json"
                    if summary.exists():
                        reasons.update({rule_id: reason for rule_id, reason in
                                        json.loads(summary.read_text(encoding="utf-8")).items() if rule_id in failed})
                        records = []
                    else:
                        records = [record for record in self._exported_records(run_id) or []
                                   if record.get("kind") == "evidence" and
                                   record.get("event_type") in ("candidate_failed", "rule_failed")]
                else:
                    records = []
                for record in sorted(records, key=lambda item: item.get("record_id", "")):
                    rule_id = record.get("rule")
                    if rule_id not in failed:
                        continue
                    content = record.get("content") or {}
                    context = content.get("failure_context") or {}
                    reason = content.get("model_failure") or context.get("reason") or content.get("reason")
                    if reason:
                        stage = record.get("stage")
                        reasons[rule_id] = f"{stage.replace('_', ' ').title()}: {reason}" if stage and stage != "failed" else str(reason)
            except Exception:
                log.exception("could not load failure tooltip evidence for run %s", run_id)
        self._failure_tooltip_cache[run_id] = (signature, reasons)
        return reasons

    def candidates(self, run_id: str) -> list:
        """ADM-07: Candidates excluding ADM-10 removals."""
        return self._rows("SELECT c.* FROM candidate c JOIN rule_item r ON c.rule_id=r.rule_id WHERE r.run_id=? AND c.removed_at IS NULL "
                          "ORDER BY r.seq, c.ordinal", (run_id,))

    def _rule_candidates(self, rule_id: str) -> list:
        """ADM-09/10: Nonremoved candidates of a rule in sequence."""
        return self._rows("SELECT * FROM candidate WHERE rule_id=? AND removed_at IS NULL ORDER BY ordinal", (rule_id,))

    def reboot_checkpoint(self, run_id: str, rule_id: str) -> dict | None:
        """Load the durable v4.2 continuation for one interrupted reboot."""
        rows = self._rows("SELECT payload_json FROM reboot_checkpoint WHERE run_id=? AND rule_id=?", (run_id, rule_id))
        return json.loads(rows[0]["payload_json"]) if rows else None

    def save_reboot_checkpoint(self, run_id: str, rule_id: str, payload: dict | None) -> None:
        """Persist the exact candidate state before a reboot; clear it after completion."""
        if payload is None:
            self.conn.execute("DELETE FROM reboot_checkpoint WHERE run_id=? AND rule_id=?", (run_id, rule_id))
        else:
            value = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            self.conn.execute("""INSERT INTO reboot_checkpoint(rule_id,run_id,payload_json,updated_at)
                VALUES (?,?,?,?) ON CONFLICT(rule_id) DO UPDATE SET
                payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
                (rule_id, run_id, value, self.clock()))
        self.conn.commit()

    def selected_rules(self, run_id: str) -> list:
        """ADM-03 (revision 29): Selected rules in seq order."""
        return [r for r in self.rules(run_id) if r.get("selected", 1)]

    def _set_run_status(self, run_id: str, status) -> None:
        """ADM-05/07: Persist run_state and publish SSE."""
        self.conn.execute("UPDATE run SET status=? WHERE run_id=?", (status, run_id))
        self.conn.commit()
        self.broker.publish(run_id, "run", {"status": status})

    # ---------------- ADM-01/03 Run creation ----------------
    def create_run(self, cfg: RunConfig) -> str:
        """ADM-01/03, GLB-06: Validate settings → load SRG with v1 parser → create v000 run directory → run/rule_item rows. Persist public settings only, without API keys."""
        reasons = cfg.validate()
        if reasons:
            raise ValueError("; ".join(reasons))
        if cfg.workflow_version in ("6", "7"):
            from tools_srv.search.index import INDEX_FILE, db_info, index_id_for, scan
            info = db_info(cfg.embedding_db_path)
            if info is None or info["name"] != cfg.embedding_db_name:
                raise ValueError("workflow 6 requires the selected complete existing embedding DB")
            if not pathlib.Path(cfg.dev_artifacts_path).is_dir():
                raise ValueError(f"Dev. Artifacts folder not found: {cfg.dev_artifacts_path}")
            files, _ = scan(cfg.dev_artifacts_path)
            if index_id_for([(source, digest) for source, _, digest in files], info["model"]) != info["name"]:
                raise ValueError("existing embedding DB does not match the current Dev. Artifacts; v6 will not re-embed")
            cfg.search_models["embedding_model"] = info["model"]
        elif cfg.dev_artifacts_path.strip():
            if not pathlib.Path(cfg.dev_artifacts_path).is_dir():
                raise ValueError(f"Dev. Artifacts folder not found: {cfg.dev_artifacts_path}")
            cfg.embedding_db_path = ""
            cfg.embedding_db_name = ""
        elif cfg.embedding_db_path.strip():  # Legacy runs may load a selected DB when source artifacts are unavailable.
            from tools_srv.search.index import db_info

            info = db_info(cfg.embedding_db_path.strip())
            if info is None:
                raise ValueError(f"No complete, compatible embedding DB at {cfg.embedding_db_path}; rebuild it from Dev. Artifacts")
            if info["name"] != cfg.embedding_db_name.strip():
                raise ValueError(f"Embedding DB name does not match: {info['name']} in {cfg.embedding_db_path}")
            cfg.embedding_db_path, cfg.embedding_db_name = info["path"], info["name"]
            cfg.search_models["embedding_model"] = info["model"]
        srg_path = pathlib.Path(cfg.library_path or ".") / cfg.srg_file
        rules = parse_xccdf_groups(srg_path)
        run_id = self._next_run_id()
        run_dir = create_run_dir(self.runs_root, run_id, workflow_version=cfg.workflow_version)
        if cfg.workflow_version in ("6", "7"):
            from app.components.fix_data import FixLedger
            FixLedger(run_dir)
        (run_dir / RUN_CONFIG_FILE).write_text(json.dumps(cfg.public(), ensure_ascii=False, indent=2), encoding="utf-8")
        self.conn.execute("INSERT INTO run(run_id, created_at, status, product_name, srg_file, language, always_approve, always_finalize, budgets_json, "
                          "index_id, dashboard_dir, archived) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          (run_id, self.clock(), None, cfg.product_name, cfg.srg_file, cfg.language, int(cfg.always_approve), int(cfg.always_finalize),
                           json.dumps(cfg.budgets()), None, str(run_dir / "dashboard"), 0))
        for seq, r in enumerate(rules):  # ADM-03 (revision 31): With SRG selection enabled, initially select no rules, matching the existing GUI.
            self.conn.execute("INSERT INTO rule_item(rule_id, run_id, seq, group_id, srg_rule_json, status, selected) VALUES (?,?,?,?,?,?,?)",
                              (f"{run_id}:{r.group_id}", run_id, seq, r.group_id,
                               json.dumps(dict(r.srg(), group_title=r.group_title, rule_version=r.rule_version), ensure_ascii=False), None,
                               0 if cfg.select_rules else 1))
        self.conn.commit()
        self.runs[run_id] = RunContext(run_id, cfg, run_dir, ApprovalQueue(self.conn, run_id, self.broker, cfg.always_approve, self.clock,
                                                                         cfg.always_finalize),
                                       needs_secrets=bool(self._missing_credentials(cfg)))
        return run_id

    def _next_run_id(self) -> str:
        """ADM-01 (revision 31, user decision): Run ID = RUN<YYYYMMDD>-<NN>, using local creation date and daily sequence from 01.
        Deleted list entries retain run directories; inspect both DB and runs/ to choose a never-used next number."""
        prefix = "RUN" + datetime.datetime.now().astimezone().strftime("%Y%m%d") + "-"
        used = {r["run_id"] for r in self._rows("SELECT run_id FROM run WHERE run_id LIKE ?", (prefix + "%",))}
        if self.runs_root.is_dir():
            used |= {p.name for p in self.runs_root.iterdir() if p.name.startswith(prefix)}
        n = max((int(u[len(prefix):]) for u in used if u[len(prefix):].isdigit()), default=0) + 1
        return f"{prefix}{n:02d}"

    def srg_ids(self, run_id: str) -> dict:
        """ADM-07 (revision 31): Map internal rule_id to the full display source control identifier."""
        out = {}
        for r in self.rules(run_id):
            srg = json.loads(r["srg_rule_json"] or "{}")
            out[r["rule_id"]] = srg.get("rule_version") or srg.get("group_title") or r["group_id"]
        return out

    def context(self, run_id: str, cfg: RunConfig | None = None) -> RunContext:
        """ADM-09: Get process-local run context; after restart, reconstruct from public settings and reentered secrets."""
        ctx = self.runs.get(run_id)
        if ctx is None:
            row = self.run_row(run_id)
            if row is None:
                raise KeyError(run_id)
            run_dir = pathlib.Path(row["dashboard_dir"]).parent
            from_saved = cfg is None
            if from_saved:
                cfg = RunConfig.from_public(json.loads((run_dir / RUN_CONFIG_FILE).read_text(encoding="utf-8")))
            ctx = RunContext(run_id, cfg, run_dir, ApprovalQueue(self.conn, run_id, self.broker, bool(row["always_approve"]), self.clock,
                                                                 bool(row.get("always_finalize"))), needs_secrets=from_saved)
            self.runs[run_id] = ctx
        return ctx

    def enter_secrets(self, run_id: str, api_keys: dict, target_secret: str, sudo_secret: str = "") -> None:
        """ADM-09 (revision 31): Store reentered API keys/target secret only in memory; leave empty inputs unchanged."""
        self._writable_run(run_id)
        ctx = self.context(run_id)
        for a in AGENTS:
            if api_keys.get(a):
                ctx.config.llm[a].api_key = api_keys[a]
        if target_secret:
            ctx.config.target.secret = target_secret
        if sudo_secret:
            ctx.config.target.sudo_secret = sudo_secret
        ctx.needs_secrets = bool(self._missing_credentials(ctx.config))

    @staticmethod
    def _missing_credentials(cfg: RunConfig) -> list[str]:
        """ADM-01/09: Check in-memory credentials before launching any tool server."""
        from app.llm.client import PROVIDER_ADAPTERS

        missing = []
        if cfg.workflow_version in ("6", "7"):
            if not cfg.target.secret or not pathlib.Path(cfg.target.secret).is_file():
                missing.append("existing target SSH private-key path")
            if cfg.workflow_version == "6" and not cfg.target.sudo_secret:
                missing.append("target sudo password")
        elif not cfg.target.secret:
            missing.append("target password or key file path")
        for agent, llm in cfg.llm.items():
            if getattr(PROVIDER_ADAPTERS.get(llm.provider), "key_required", True) and not llm.api_key:
                missing.append(f"{agent} API key")
        return missing

    def _save_public_config(self, ctx: RunContext) -> None:
        """ADM-09: Update public settings without API keys/secrets so resume after process restart reads changed settings."""
        (ctx.run_dir / RUN_CONFIG_FILE).write_text(json.dumps(ctx.config.public(), ensure_ascii=False, indent=2), encoding="utf-8")

    def set_always_approve(self, run_id: str, enabled: bool) -> None:
        """ADM-01/06: Set automatic command approval, including during execution."""
        self._writable_run(run_id)
        ctx = self.context(run_id)
        ctx.queue.always_approve = bool(enabled)
        ctx.config.always_approve = bool(enabled)
        self.conn.execute("UPDATE run SET always_approve=? WHERE run_id=?", (int(enabled), run_id))
        self.conn.commit()
        self._save_public_config(ctx)

    def set_always_finalize(self, run_id: str, enabled: bool) -> None:
        """GLB-08/ADM-06 (revision 29): Set automatic finalization during execution; enabling also approves pending FINALIZE requests."""
        self._writable_run(run_id)
        ctx = self.context(run_id)
        ctx.queue.always_finalize = bool(enabled)
        ctx.config.always_finalize = bool(enabled)
        self.conn.execute("UPDATE run SET always_finalize=? WHERE run_id=?", (int(enabled), run_id))
        self.conn.commit()
        self._save_public_config(ctx)
        if enabled:
            for row in ctx.queue.pending():
                if row["kind"] == "FINALIZE":
                    ctx.queue.respond(row["approval_id"], {"status": "APPROVED"})

    def select_rules(self, run_id: str, group_ids: list, d5: int | None = None) -> int:
        """ADM-03 (revision 31): Persist selected rules before startup on every dashboard change. Never open unselected rules. d5 is concurrent rule count.
        Return the number of selected rules."""
        if self._writable_run(run_id)["status"] is not None:
            raise RunStateError("rules can be selected only before the run starts")
        chosen = set(group_ids)
        for r in self.rules(run_id):
            self.conn.execute("UPDATE rule_item SET selected=? WHERE rule_id=?", (int(r["group_id"] in chosen), r["rule_id"]))
        self.conn.commit()
        if d5:
            ctx = self.context(run_id)
            ctx.config.d5_concurrent_rules = int(d5)
            self.conn.execute("UPDATE run SET budgets_json=? WHERE run_id=?", (json.dumps(ctx.config.budgets()), run_id))
            self.conn.commit()
            self._save_public_config(ctx)
        return len(self.selected_rules(run_id))

    # ---------------- Candidate notifications (ADM-07, ADM-09) ----------------
    def _on_candidate(self, run_id: str):
        """ADM-07/09: Build this run's Generator on_candidate/Candidate.listener callback."""
        def listener(cand) -> None:
            """ADM-07/09: Candidate registration/transition updates persisted candidate rows and publishes count SSE."""
            budgets = {f"{k[0]}:{k[1]}": v for k, v in (cand.budgets_used or {}).items()}
            self.conn.execute(
                "INSERT INTO candidate(candidate_id, rule_id, ordinal, status, stig_id, target_state_json, check_json, fix_json, precondition_json, "
                "budgets_used_json, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id) DO UPDATE SET status=excluded.status, stig_id=excluded.stig_id, "
                "target_state_json=excluded.target_state_json, check_json=excluded.check_json, fix_json=excluded.fix_json, "
                "precondition_json=excluded.precondition_json, budgets_used_json=excluded.budgets_used_json, updated_at=excluded.updated_at",
                (cand.candidate_id, cand.rule_id, cand.ordinal, cand.state, cand.stig_id, json.dumps(cand.target_state, ensure_ascii=False),
                 json.dumps(cand.check, ensure_ascii=False), json.dumps(cand.fix, ensure_ascii=False), json.dumps(cand.precondition, ensure_ascii=False),
                 json.dumps(budgets), self.clock()))
            self.conn.commit()
            self.broker.publish(run_id, "candidates", self.candidate_counts(run_id))
        return listener

    def _on_stage(self, run_id: str):
        """ADM-07: Persist and publish the real active stage of an SRG candidate."""
        def listener(rule_id: str, stage: str, candidate_id: str | None) -> None:
            self.conn.execute("UPDATE rule_item SET active_stage=?, active_candidate=? WHERE rule_id=?",
                              (stage, candidate_id, rule_id))
            self.conn.commit()
            self.broker.publish(run_id, "rule", dict(self.rule_progress(run_id), rule=rule_id,
                                                    stage=stage, candidate_id=candidate_id))
        return listener

    def _attach(self, ctx: RunContext) -> None:
        """ADM-09: Connect Skill Manager and Verifier failure callbacks."""
        engine = ctx.engine

        async def hm_failed(exc: BaseException) -> None:
            """GLB-12: Halt after Skill Manager watch exits with an exception."""
            if ctx.engine is engine:
                await self.halt(ctx.run_id, exc)
        ctx.engine.skill_manager.on_failure = hm_failed

        async def finalize_failed(exc: BaseException, rule_id: str, candidate_id: str) -> None:
            """GLB-12: Do not defer background approval failures until all candidates finish."""
            if ctx.engine is engine:
                await self.halt(ctx.run_id, exc, rule_id=rule_id, candidate_id=candidate_id)
        ctx.engine.verifier.on_failure = finalize_failed

    def candidate_counts(self, run_id: str) -> dict:
        """ADM-07: Candidate counts grouped by generation, final approval, and terminal status."""
        by_state: dict = {}
        for c in self.candidates(run_id):
            by_state[c["status"]] = by_state.get(c["status"], 0) + 1
        buckets = {b: sum(by_state.get(s, 0) for s in states) for b, states in CANDIDATE_BUCKETS.items()}
        return dict(buckets, by_state=by_state, total=sum(by_state.values()))

    def rule_progress(self, run_id: str) -> dict:
        """ADM-07: Progress for selected rules only (ADM-03)."""
        rules = self.selected_rules(run_id)
        by = {}
        for r in rules:
            by[r["status"] or "WAITING"] = by.get(r["status"] or "WAITING", 0) + 1
        terminal = sum(by.get(s, 0) for s in RULE_TERMINAL)
        return {"total": len(rules), "terminal": terminal, "by_status": by}

    async def status(self, run_id: str) -> dict:
        """ADM-07: Return persisted progress and the monitor's last health snapshot without waiting for MCP."""
        ctx = self.context(run_id)
        out = {"run": self.run_row(run_id)["status"], "rules": self.rule_progress(run_id), "candidates": self.candidate_counts(run_id),
               "sm": None, "target": ctx.target_status, "tokens": self.token_usage(run_id)}
        eng = ctx.engine
        if eng is not None:
            versions = ctx.status_versions or {"search": "-", "skills": {a: eng.skills.versions(a)["current"] for a in AGENTS}}
            out["sm"] = {"state": eng.skill_manager.state, "versions": versions}
        out["run"] = self.run_row(run_id)["status"]
        return out

    def token_usage(self, run_id: str) -> dict:
        """Provider-reported token counts; cached input is included in input_tokens."""
        rows = self._rows("SELECT * FROM run_token_usage WHERE run_id=?", (run_id,))
        return rows[0] if rows else {"input_tokens": 0, "output_tokens": 0,
                                     "cached_input_tokens": 0, "cache_creation_input_tokens": 0,
                                     "reported_calls": 0, "unreported_calls": 0}

    def record_token_usage(self, run_id: str, usage: dict) -> None:
        reported = bool(usage.get("usage_reported"))
        values = (run_id, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0),
                  int(usage.get("cached_input_tokens") or 0),
                  int(usage.get("cache_creation_input_tokens") or 0), int(reported), int(not reported))
        self.conn.execute("""INSERT INTO run_token_usage VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(run_id) DO UPDATE SET
            input_tokens=input_tokens+excluded.input_tokens,
            output_tokens=output_tokens+excluded.output_tokens,
            cached_input_tokens=cached_input_tokens+excluded.cached_input_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens+excluded.cache_creation_input_tokens,
            reported_calls=reported_calls+excluded.reported_calls,
            unreported_calls=unreported_calls+excluded.unreported_calls""", values)
        self.conn.commit()

    async def _record_agent_activity(self, ctx, servers, agent, generation, event):
        """ADM-07/DM-01: Persist exact calls separately from evidence, then update live projection."""
        event = protect_activity({**event, "agent": agent, "ts": _now()},
                                    [cfg.api_key for cfg in ctx.config.llm.values()] + [ctx.config.target.secret, ctx.config.target.sudo_secret])
        await call_server(servers, "dashboard_manager", "write", {"kind": "agent_call", "payload": {
            "run": ctx.run_id, "rule": event["rule"], "candidate": event["candidate"],
            "stage": event["stage"] or "bootstrap", "component": agent, "event_type": None,
            "ts": event["ts"], "content": {"agent_activity": event}}})
        if event.get("kind") == "model" and event.get("phase") == "cancelled":
            self.record_token_usage(ctx.run_id, {"usage_reported": False})
        merge_activity(ctx.activity_rows, event)
        if event["phase"] == "started":
            ctx.activity_active[event["id"]] = generation
        else:
            ctx.activity_active.pop(event["id"], None)


    async def agent_activity(self, run_id: str) -> dict:
        """ADM-07: Restore trace through Dashboard Manager once; live callbacks maintain the projection."""
        ctx = self.context(run_id)
        error = None
        if not ctx.activity_loaded:
            if self.run_row(run_id)["status"] is None and ctx.engine is None:
                records = []
            else:
                try:
                    async with self._dashboard_servers(run_id) as servers:
                        records = (await call_server(servers, "dashboard_manager", "query", {"kind": "agent_call", "filter": {}})
                                   if servers is not None else self._exported_records(run_id)) or []
                    restored = {}
                    for record in records:
                        event = (record.get("content") or {}).get("agent_activity")
                        if event:
                            merge_activity(restored, event)
                    for key, row in restored.items():
                        ctx.activity_rows.setdefault(key, row)
                    ctx.activity_loaded = True
                except Exception as exc:
                    error = f"Activity history unavailable: {type(exc).__name__}"
        return {"items": activity_view(ctx.activity_rows, ctx.activity_active, ctx.lifecycle_generation,
                                       not ctx.paused and (ctx.engine is not None or ctx.startup is not None)), "error": error}

    async def publish_status(self, run_id: str) -> dict:
        """ADM-07: Publish current state through SSE."""
        st = await self.status(run_id)
        for key, event in (("rules", "rule"), ("candidates", "candidates"), ("sm", "sm"), ("target", "target")):
            self.broker.publish(run_id, event, st[key])
        return st

    async def _current_versions(self, eng: Engine) -> dict:
        """ADM-05/07: Current Search and skill versions."""
        sr = await call_server(eng.servers, "search", "versions", {})
        return {"search": sr["current"], "skills": {a: eng.skills.versions(a)["current"] for a in AGENTS},
                "index_id": sr.get("index_id")}

    # ---------------- ADM-04/05 Run startup and scheduling ----------------
    def _other_running(self, run_id: str) -> str | None:
        """ADM-05 (revision 25): Only one run executes at once; return another RUNNING run's ID if present."""
        others = [r["run_id"] for r in self._rows("SELECT run_id FROM run WHERE status='RUNNING'")
                  if r["run_id"] != run_id]
        others += [rid for rid, ctx in self.runs.items() if rid != run_id and ctx.startup is not None]
        return others[0] if others else None

    def schedule_start_run(self, run_id: str) -> dict:
        """Reserve startup synchronously and run bootstrap after the HTTP response can redirect to the dashboard."""
        ctx = self.context(run_id)
        if self.run_row(run_id)["archived"]:
            return {"ok": False, "reason": "legacy run is read-only"}
        if ctx.startup is not None or self.run_row(run_id)["status"] is not None:
            return {"ok": False, "reason": "run already started or starting; use Resume for a paused run"}
        other = self._other_running(run_id)
        if other:
            return {"ok": False, "reason": f"another run is running: {other}"}
        missing = self._missing_credentials(ctx.config)
        ctx.needs_secrets = bool(missing)
        if missing:
            return {"ok": False, "reason": "Credentials not in memory: " + ", ".join(missing) + ". Enter them and candidate again."}
        ctx.startup = None
        ctx.set_startup("servers")
        ctx.startup_task = asyncio.create_task(self._run_scheduled_start(ctx, run_id))
        return {"ok": True}

    async def _run_scheduled_start(self, ctx: RunContext, run_id: str) -> dict:
        """Finish a scheduled startup and preserve failures on the run dashboard."""
        try:
            return await self._start(ctx, run_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — Keep background startup failures visible.
            if ctx.engine is not None:
                eng, ctx.engine = ctx.engine, None
                await asyncio.to_thread(eng.close)
            if self.run_row(run_id)["status"] == "RUNNING":
                self._set_run_status(run_id, "PAUSED")
                ctx.paused = True
            self._record_incident(run_id, InfraError("internal_error", "admin",
                                                    "Run startup failed", f"{type(exc).__name__}: {exc}"))
            self.broker.publish(run_id, "run", {"status": None, "bootstrap_failed": str(exc)})
            return {"ok": False, "reason": f"startup_error: {type(exc).__name__}: {exc}"}
        finally:
            ctx.startup = None
            ctx.startup_task = None

    async def start_run(self, run_id: str) -> dict:
        """ADM-04: Await startup for non-HTTP callers; the GUI schedules it and redirects immediately."""
        result = self.schedule_start_run(run_id)
        if not result.get("ok"):
            return result
        return await self.context(run_id).startup_task

    async def _activate_v7_target(self, ctx: RunContext, *, fresh: bool) -> None:
        """Load this run's baseline or latest without saving the previous run."""
        if ctx.config.workflow_version != "7":
            ctx.vm_restored = False
            return
        from app.components.vm_run_state import VMRunState
        ctx.set_startup("restoring")
        key = str(pathlib.Path(ctx.config.vmx_path).resolve()).casefold()
        lock = self._vm_switch_locks.setdefault(key, asyncio.Lock())
        async with lock:
            switch = asyncio.create_task(asyncio.to_thread(
                VMRunState(self.runs_root, ctx.config).activate, ctx.run_id,
                fresh=fresh))
            try:
                restored = await asyncio.shield(switch)
            except asyncio.CancelledError:
                # Finish the VMware operation before another run can touch this VM.
                await switch
                raise
        ctx.vm_restored = restored != "current" or fresh
        log.info("VM target for %s: %s", ctx.run_id, restored)

    async def _start(self, ctx: RunContext, run_id: str) -> dict:
        """ADM-04: start_run implementation; start_run manages startup-progress cleanup (ADM-07)."""
        generation = ctx.lifecycle_generation
        await self._activate_v7_target(ctx, fresh=True)
        if generation != ctx.lifecycle_generation:
            return {"ok": False, "reason": "startup stopped"}
        try:
            engine = await self.engine_factory(self, ctx, True)
            if generation != ctx.lifecycle_generation:
                await asyncio.to_thread(engine.close)
                return {"ok": False, "reason": "startup stopped"}
            ctx.engine = engine
        except ConnectionError as exc:  # ADM-04 (revision 27): Engine-creation failures use bootstrap failure shape without hm_bootstrap_fail path marker.
            if generation != ctx.lifecycle_generation:
                return {"ok": False, "reason": "startup stopped"}
            ctx.engine = None
            # GLB-12: Tool startup failure is infrastructure failure; record its log tail in Dashboard incidents, preserving prestart run status.
            self._record_incident(run_id, InfraError("tool_server_exited", getattr(exc, "stiggen_server", "admin"),
                                                     f"the run did not start: {exc}".split(" | ")[0], getattr(exc, "stiggen_detail", None) or str(exc)))
            self.broker.publish(run_id, "run", {"status": None, "bootstrap_failed": str(exc)})
            return {"ok": False, "reason": str(exc)}
        self.conn.execute("UPDATE incident SET resolved_at=? WHERE run_id=? AND resolved_at IS NULL", (self.clock(), run_id))  # Restarted.
        self.conn.commit()
        self._attach(ctx)
        bootstrap_exc = None
        try:
            versions = await self._current_versions(ctx.engine)
            ctx.status_versions = versions
            if generation != ctx.lifecycle_generation:
                return {"ok": False, "reason": "startup stopped"}
            self.conn.execute("UPDATE run SET index_id=? WHERE run_id=?", (versions["index_id"], run_id))
            self.conn.commit()
            ctx.set_startup("bootstrap")
            boot = await ctx.engine.skill_manager.bootstrap()
        except Exception as exc:  # noqa: BLE001 — ADM-04 (revision 27): Post-creation exceptions also use bootstrap failure shape.
            bootstrap_exc = exc
            reason = f"bootstrap_error: {exc}"
            if isinstance(exc, InfraError) and exc.detail:
                reason += f" | {exc.detail}"
            boot = {"ok": False, "reason": reason}
        except BaseException:  # ADM-04: Close engine and propagate cancellation/interruption (CancelledError, KeyboardInterrupt, SystemExit).
            if ctx.engine is engine:
                ctx.engine = None
                await asyncio.to_thread(engine.close)
            raise
        if generation != ctx.lifecycle_generation:
            return {"ok": False, "reason": "startup stopped"}
        if not boot.get("ok"):
            log.info("PATH:hm_bootstrap_fail")
            self._record_incident(run_id, bootstrap_exc or InfraError("internal_error", "skill_manager",
                                  "Bootstrap failed; no rules started", str(boot.get("reason"))))
            self.broker.publish(run_id, "run", {"status": None, "bootstrap_failed": boot.get("reason")})
            eng, ctx.engine = ctx.engine, None
            await asyncio.to_thread(eng.close)
            return {"ok": False, "reason": boot.get("reason")}
        self._set_run_status(run_id, "RUNNING")
        ctx.engine.skill_manager.start()
        ctx.paused = False
        self._start_watch(ctx)
        ctx.supply_task = asyncio.create_task(self._supply(run_id))
        return {"ok": True}

    async def _pinned(self, ctx: RunContext) -> dict:
        """ADM-05/GLB-09: Pin three mutable versions, three model names, skill hashes, and index ID at rule opening (elements.json rule_pinned_versions)."""
        v = await self._current_versions(ctx.engine)
        ctx.status_versions = v
        return {"search": v["search"], "skills": dict(v["skills"]),
                "models": {a: ctx.config.llm[a].model for a in AGENTS},
                "skill_hashes": {a: ctx.engine.skills.load(a, v["skills"][a])["hash"] for a in AGENTS}, "index_id": v["index_id"]}

    async def _supply(self, run_id: str) -> None:
        """ADM-05: Open rules in seq order, at most D5 concurrently; replace completed rules with the next ones. Produce outputs when all terminate (ADM-08).
        GLB-12: Any error here, including output errors, halts the run instead of leaving it RUNNING."""
        ctx = self.context(run_id)
        generation = ctx.lifecycle_generation
        try:
            v6 = getattr(ctx.config, "workflow_version", None) in ("6", "7")
            sem = asyncio.Semaphore(1 if v6 else int(ctx.config.d5_concurrent_rules))
            selected = self.selected_rules(run_id)
            if ctx.config.workflow_version == "7" and selected:
                order_file = ctx.run_dir / "global_order.json"
                source_ids = self.srg_ids(run_id)
                if order_file.exists():
                    ordered_ids = json.loads(order_file.read_text(encoding="utf-8"))["ordered_rule_ids"]
                else:
                    ordered_ids = await ctx.engine.generator.order_rules([
                        {"item_key": index, "rule_id": row["rule_id"],
                         "srg_id": source_ids[row["rule_id"]],
                         "title": json.loads(row["srg_rule_json"])["title"],
                         "discussion": json.loads(row["srg_rule_json"]).get("discussion", "")}
                        for index, row in enumerate(selected, 1)])
                    order_file.write_text(json.dumps({"ordered_rule_ids": ordered_ids},
                                                     ensure_ascii=False, indent=2), encoding="utf-8")
                if (len(ordered_ids) != len(selected) or len(set(ordered_ids)) != len(selected)
                        or set(ordered_ids) != {row["rule_id"] for row in selected}):
                    raise ValueError("saved global order differs from selected rule items")
                positions = {rule_id: index for index, rule_id in enumerate(ordered_ids)}
                selected.sort(key=lambda row: positions[row["rule_id"]])
            pending = [r for r in selected if r["status"] not in RULE_TERMINAL]

            async def one(row):
                """ADM-05: Process one rule, then release its slot."""
                try:
                    await self._process_rule(ctx, row)
                finally:
                    sem.release()

            for row in pending:
                await sem.acquire()
                if ctx.paused or generation != ctx.lifecycle_generation:
                    sem.release()
                    break
                ctx.rule_tasks[row["rule_id"]] = asyncio.create_task(one(row))
                if v6:
                    await ctx.rule_tasks[row["rule_id"]]
            tasks = list(ctx.rule_tasks.values())
            if tasks:
                for res in await asyncio.gather(*tasks, return_exceptions=True):
                    if isinstance(res, Exception) and generation == ctx.lifecycle_generation:
                        await self.halt(run_id, res)
            if generation != ctx.lifecycle_generation:
                return
            ctx.rule_tasks.clear()
            if ctx.paused:
                return
            left = [r["rule_id"] for r in self.selected_rules(run_id) if r["status"] not in RULE_TERMINAL]
            if left:
                await self.halt(run_id, InfraError("internal_error", "admin", f"rules were left unfinished: {', '.join(left)}"))
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — GLB-12(e)
            if generation == ctx.lifecycle_generation:
                await self.halt(run_id, exc)
            return
        try:
            await self.finish_run(run_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — GLB-12(f): Output failure.
            err = InfraError("output_failed", "admin", f"writing the outputs failed: {type(exc).__name__}: {exc}",
                             "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
            if generation == ctx.lifecycle_generation:
                await self.halt(run_id, err)

    def _rule_dict(self, row: dict, pinned: dict, candidate_start: int = 1,
                   workflow_version: str | None = None) -> dict:
        """ADM-05: Keep output metadata internal; v7 Planner receives one SRG ID and four text fields."""
        srg = json.loads(row["srg_rule_json"])
        fields = ("title", "discussion", "check", "fix")
        source = {k: srg.get(k) for k in fields}
        if workflow_version == "6":
            source.update({k: srg.get(k) for k in ("cci", "severity")})
        if workflow_version == "7":
            source = {"id": srg.get("rule_version") or srg.get("group_title") or row["group_id"], **source}
        return {"rule_id": row["rule_id"], "srg_id": srg.get("rule_version") or srg.get("group_title") or row["group_id"],
                "srg": source, "output_metadata": {"severity": srg.get("severity"), "cci": srg.get("cci") or []},
                "pinned": pinned, "candidate_start": candidate_start}

    async def _process_rule(self, ctx: RunContext, row: dict) -> None:
        """ADM-05: Open rule, pin versions, and process sequential candidates to DONE or FAILED.
        GLB-12: Infrastructure/engine exceptions leave the rule OPEN and halt the run, recording the rule in the incident."""
        eng = ctx.engine
        try:
            if row["pinned_versions_json"]:
                pinned = json.loads(row["pinned_versions_json"])
            else:
                pinned = await self._pinned(ctx)
                self.conn.execute("UPDATE rule_item SET pinned_versions_json=? WHERE rule_id=?", (json.dumps(pinned), row["rule_id"]))
            self.conn.execute("UPDATE rule_item SET status='OPEN', opened_at=?, failure_reason=NULL WHERE rule_id=?", (self.clock(), row["rule_id"]))
            self.conn.commit()
            self.broker.publish(ctx.run_id, "rule", dict(self.rule_progress(ctx.run_id), rule=row["rule_id"], status="OPEN"))
            existing = self._rows("SELECT MAX(ordinal) AS m FROM candidate WHERE rule_id=?", (row["rule_id"],))[0]["m"] or 0
            rule = self._rule_dict(row, pinned, existing + 1, ctx.config.workflow_version)
            if ctx.config.workflow_version == "7" and row.get("active_stage") == "recovering":
                rule["resume_scopes"] = await self._planning_scopes(ctx, row["rule_id"])
            eng.verifier.open_rule(rule)
            res = await eng.generator.process_rule(rule)
            if ctx.config.workflow_version in ("6", "7"):
                await eng.skill_manager.process_pending()
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 — GLB-12: Infrastructure/engine exceptions halt the run.
            if ctx.engine is eng:
                await self.halt(ctx.run_id, exc, rule_id=row["rule_id"])
            return
        if ctx.paused or ctx.engine is not eng:
            return
        self._sync_finalized(ctx)
        finalized = self._rows(
            "SELECT 1 FROM candidate WHERE rule_id=? AND status='FINALIZED' "
            "AND removed_at IS NULL LIMIT 1", (row["rule_id"],)
        )
        status = "DONE" if finalized else "FAILED"
        failures = [item.get("reason") for item in res.get("candidates") or [] if item.get("reason")]
        failure_reason = (res.get("reason") or (failures[-1] if failures else None)) if status == "FAILED" else None
        self.conn.execute("UPDATE rule_item SET status=?, closed_at=?, failure_reason=? WHERE rule_id=?",
                          (status, self.clock(), failure_reason, row["rule_id"]))
        self.conn.commit()
        eng.verifier.close_rule(row["rule_id"])
        self.broker.publish(ctx.run_id, "rule", dict(self.rule_progress(ctx.run_id), rule=row["rule_id"], status=status))

    def _sync_finalized(self, ctx: RunContext) -> None:
        """VER-07/ADM-07: Copy finalized candidate STIG IDs into candidate rows."""
        for cid, info in (ctx.engine.verifier.finalized or {}).items():
            self.conn.execute("UPDATE candidate SET stig_id=? WHERE candidate_id=?", (info["stig_id"], cid))
        self.conn.commit()

    # ---------------- ADM-09 Pause/resume ----------------
    async def pause_run(self, run_id: str, reason: str = "user") -> None:
        """ADM-09/GLB-12: Pause stops processing and tools without reverting target state."""
        self._writable_run(run_id)
        ctx = self.context(run_id)
        if ctx.paused and ctx.startup is None:
            return
        await self._stop(ctx, "paused")

    async def update_snapshot(self, run_id: str) -> str:
        """Save the selected v7 run's stable target state on explicit request."""
        from app.components.vm_run_state import VMRunState

        ctx = self.context(run_id)
        if ctx.config.workflow_version != "7":
            raise RunStateError("snapshot updates require workflow v7")
        key = str(pathlib.Path(ctx.config.vmx_path).resolve()).casefold()
        lock = self._vm_switch_locks.setdefault(key, asyncio.Lock())
        async with lock:
            row = self._not_running(run_id)
            if row["status"] not in ("PAUSED", "COMPLETED") or ctx.startup is not None:
                raise RunStateError("pause or complete this run before updating its snapshot")
            if self._pending_v7_recovery(run_id) is not None:
                raise RunStateError("resume target recovery before updating its snapshot")
            if self._rows("SELECT 1 FROM rule_item WHERE run_id=? AND status='OPEN' "
                          "AND active_stage='executing_fix' LIMIT 1", (run_id,)):
                raise RunStateError("a Fix was interrupted; resume this run before updating its snapshot")
            update = asyncio.create_task(asyncio.to_thread(
                VMRunState(self.runs_root, ctx.config).update_snapshot, run_id))
            try:
                return await asyncio.shield(update)
            except asyncio.CancelledError:
                await update
                raise

    async def resume_run(self, run_id: str, cfg: RunConfig | None = None) -> dict:
        """ADM-09: Resume pending work; restart interrupted source rules in fresh sessions."""
        ctx = self.context(run_id, cfg)
        if ctx.stop_task is not None and ctx.stop_task is not asyncio.current_task():
            await ctx.stop_task
        if self.run_row(run_id)["archived"]:
            return {"ok": False, "reason": "legacy run is read-only"}
        status = self.run_row(run_id)["status"]
        if ctx.startup is not None or status not in ("PAUSED", "COMPLETED") or (status == "COMPLETED" and not self.has_queued(run_id)):
            return {"ok": False, "reason": "run is not paused or has no queued work to resume"}
        if cfg is not None:
            ctx.config = cfg
        missing = self._missing_credentials(ctx.config)
        ctx.needs_secrets = bool(missing)
        if missing:
            return {"ok": False, "reason": "Credentials not in memory: " + ", ".join(missing) + ". Enter them and candidate again."}
        other = self._other_running(run_id)
        if other:
            return {"ok": False, "reason": f"another run is running: {other}"}
        ctx.startup = None
        ctx.set_startup("servers")
        ctx.startup_task = asyncio.current_task()
        generation = ctx.lifecycle_generation
        try:
            await self._activate_v7_target(ctx, fresh=False)
            if generation != ctx.lifecycle_generation:
                return {"ok": False, "reason": "resume stopped"}
            return await self._resume(ctx, run_id, cfg)
        except asyncio.CancelledError:
            await self._stop(ctx, "paused")
            raise
        except Exception as exc:
            if generation != ctx.lifecycle_generation:
                return {"ok": False, "reason": "resume stopped"}
            await self.halt(run_id, exc)
            return {"ok": False, "reason": f"resume failed: {type(exc).__name__}: {exc}"}
        finally:
            ctx.startup = None
            ctx.startup_task = None

    async def _resume(self, ctx: RunContext, run_id: str, cfg: RunConfig | None) -> dict:
        """ADM-09: resume_run implementation; resume_run handles startup-progress cleanup (ADM-07)."""
        active = [row["rule_id"] for row in self.selected_rules(run_id) if row["status"] == "OPEN"]
        generation = ctx.lifecycle_generation
        if cfg is not None:
            ctx.config = cfg
            ctx.needs_secrets = False
        for t in list(ctx.rule_tasks.values()):
            if not t.done():
                t.cancel()
        if ctx.supply_task is not None and not ctx.supply_task.done():
            ctx.supply_task.cancel()
        if ctx.engine is None:
            try:
                engine = await self.engine_factory(self, ctx, False)
                if generation != ctx.lifecycle_generation:
                    await asyncio.to_thread(engine.close)
                    return {"ok": False, "reason": "resume stopped"}
                ctx.engine = engine
            except Exception as exc:  # noqa: BLE001 — ADM-04 shape: Engine failure rejects resume with a reason, not HTTP 500.
                return {"ok": False, "reason": str(exc)}
            self._attach(ctx)
        recovering_rule = self._pending_v7_recovery(run_id) if ctx.config.workflow_version == "7" else None
        if ctx.config.workflow_version == "7" and recovering_rule is None:
            snapshot, checkpoint = await asyncio.to_thread(ctx.engine.generator.vmware.checkpoint)
            finalized_count = len(ctx.engine.generator.ledger.read())
            if checkpoint < finalized_count:
                rows = self._rows("SELECT * FROM rule_item WHERE run_id=? AND pinned_versions_json IS NOT NULL "
                                  "ORDER BY seq DESC LIMIT 1", (run_id,))
                if not rows:
                    raise ValueError("finalized fixes have no pinned rule for recovery")
                pinned = json.loads(rows[0]["pinned_versions_json"])
                rule = self._rule_dict(rows[0], pinned, workflow_version="7")
                ctx.set_startup("recovering")
                await ctx.engine.generator._recover(rule, None, run_level=True)
        if recovering_rule is not None:
            ctx.set_startup("recovering")
            candidate_id = recovering_rule["active_candidate"]
            pinned = json.loads(recovering_rule["pinned_versions_json"])
            rule = self._rule_dict(recovering_rule, pinned, workflow_version="7")
            scopes = await self._planning_scopes(ctx, recovering_rule["rule_id"])
            candidate_rows = self._rows("SELECT ordinal FROM candidate WHERE candidate_id=?", (candidate_id,))
            if not candidate_rows or not 1 <= candidate_rows[0]["ordinal"] <= len(scopes):
                raise ValueError("interrupted candidate has no matching saved planning scope")
            await ctx.engine.generator._recover(rule, candidate_id)
            self.conn.execute("UPDATE candidate SET status='FAILED', updated_at=? WHERE candidate_id=?",
                              (self.clock(), candidate_id))
            self.conn.commit()
            await ctx.engine.generator._record(rule, candidate_id, "failed", {
                "failure_context": {"reason": "SSH disconnected during Fix; target restored",
                                    "scope": scopes[candidate_rows[0]["ordinal"] - 1]}},
                event_type="candidate_failed")
            self._reopen_rule(recovering_rule["rule_id"], from_scratch=False)
            self.broker.publish(run_id, "candidates", self.candidate_counts(run_id))
        ctx.set_startup("target")
        try:
            st = await call_server(ctx.engine.servers, "executor", "status", {})
        except InfraError as exc:
            st = {"connected": False, "error": exc.message}
        if generation != ctx.lifecycle_generation:
            return {"ok": False, "reason": "resume stopped"}
        if not st.get("connected"):  # Reject resume and close newly started servers so none remain while PAUSED (GLB-12).
            eng, ctx.engine = ctx.engine, None
            await asyncio.to_thread(eng.close)
            reason = st.get("reason") or st.get("error") or "target not connected"
            self.broker.publish(run_id, "resume_refused", {"reason": reason})
            return {"ok": False, "reason": reason}
        activities = await self._query(ctx, "activity", {})
        if generation != ctx.lifecycle_generation:
            return {"ok": False, "reason": "resume stopped"}
        if not any(isinstance(a.get("decision"), dict) and a["decision"].get("bootstrap")
                   and a["decision"].get("ok") is True for a in activities):
            # ADM-04/09: A stop during first startup must not bypass bootstrap on resume.
            ctx.set_startup("bootstrap")
            boot = await ctx.engine.skill_manager.bootstrap()
            if generation != ctx.lifecycle_generation:
                return {"ok": False, "reason": "resume stopped"}
            if not boot.get("ok"):
                engine, ctx.engine = ctx.engine, None
                await asyncio.to_thread(engine.close)
                return {"ok": False, "reason": boot.get("reason")}
        for rule_id in active:
            if recovering_rule is not None and rule_id == recovering_rule["rule_id"]:
                continue
            if ctx.config.workflow_version in ("4.2", "5") and self.reboot_checkpoint(run_id, rule_id):
                self._reopen_rule(rule_id, from_scratch=False)
                continue
            for candidate in self._rule_candidates(rule_id):
                if candidate["status"] != "FINALIZED":
                    self._remove_candidate_row(candidate["candidate_id"])
            self._reopen_rule(rule_id, from_scratch=True)
        if active:
            self.broker.publish(run_id, "candidates", self.candidate_counts(run_id))
        ctx.paused = False
        self.conn.execute("UPDATE incident SET resolved_at=? WHERE run_id=? AND resolved_at IS NULL", (self.clock(), run_id))  # GLB-12
        self.conn.commit()
        self._set_run_status(run_id, "RUNNING")
        eng = ctx.engine
        eng.skill_manager._stop = asyncio.Event()
        eng.skill_manager.start()
        self._start_watch(ctx)
        ctx.supply_task = asyncio.create_task(self._supply(run_id))
        return {"ok": True}

    async def _query(self, ctx: RunContext, kind: str, flt: dict) -> list:
        """ADM-09: Admin query through Dashboard Manager."""
        return await call_server(ctx.engine.servers, "dashboard_manager", "query", {"kind": kind, "filter": flt}) or []

    async def _planning_scopes(self, ctx: RunContext, rule_id: str) -> list[str]:
        records = await self._query(ctx, "evidence", {"rule": rule_id, "stage": "planning"})
        scopes = next((row["content"]["scopes"] for row in reversed(records)
                       if isinstance(row.get("content"), dict)
                       and isinstance(row["content"].get("scopes"), list)), None)
        if not scopes:
            raise ValueError("saved planning scopes are missing for interrupted rule")
        return scopes

    def _pending_v7_recovery(self, run_id: str) -> dict | None:
        rows = self._rows(
            "SELECT r.* FROM rule_item r WHERE r.run_id=? AND r.status='OPEN' "
            "AND r.active_candidate IS NOT NULL AND "
            "(r.active_stage='recovering' OR "
            "(r.active_stage='executing_fix' AND EXISTS "
            "(SELECT 1 FROM incident i WHERE i.run_id=r.run_id AND i.rule_id=r.rule_id "
            "AND i.resolved_at IS NULL AND i.kind='target_connection' "
            "AND i.message LIKE 'SSH connection lost during Fix%'))) "
            "ORDER BY r.seq", (run_id,))
        if len(rows) > 1:
            raise ValueError("more than one interrupted recovery was found")
        return rows[0] if rows else None

    # ---------------- ADM-10 Existing GUI features (unless RUNNING) ----------------
    def _not_running(self, run_id: str) -> dict:
        """ADM-10: Run row; raise RunStateError if RUNNING."""
        row = self._writable_run(run_id)
        if row["status"] == "RUNNING":
            raise RunStateError("pause the run first")
        return row

    def _writable_run(self, run_id: str) -> dict:
        """Reject mutations to archived runs, including live switches and approvals."""
        row = self.run_row(run_id)
        if row is None:
            raise RunStateError(f"no such run {run_id}")
        if row["archived"]:
            raise RunStateError("legacy run is read-only")
        return row

    def _rule_row(self, run_id: str, rule_id: str) -> dict:
        """ADM-10: Rule row, or RunStateError if absent."""
        rows = self._rows("SELECT * FROM rule_item WHERE run_id=? AND rule_id=?", (run_id, rule_id))
        if not rows:
            raise RunStateError(f"no such rule {rule_id}")
        return rows[0]

    def _remove_candidate_row(self, candidate_id: str) -> None:
        """ADM-09/10: Remove a candidate from Admin progress using removed_at; leave Dashboard records unchanged."""
        self.conn.execute("UPDATE candidate SET removed_at=? WHERE candidate_id=?", (self.clock(), candidate_id))
        self.conn.commit()

    def _reopen_rule(self, rule_id: str, from_scratch: bool) -> None:
        """ADM-10: Return a rule to pending; from_scratch also clears pinned versions."""
        if from_scratch:
            self.conn.execute("UPDATE rule_item SET status=NULL, pinned_versions_json=NULL, opened_at=NULL, closed_at=NULL, "
                              "active_stage=NULL, active_candidate=NULL, failure_reason=NULL "
                              "WHERE rule_id=?", (rule_id,))
            self.conn.execute("DELETE FROM session_state WHERE rule_id=?", (rule_id,))
        else:
            self.conn.execute("UPDATE rule_item SET status=NULL, closed_at=NULL WHERE rule_id=?", (rule_id,))
        self.conn.commit()

    def _remove_rule_candidates(self, run_id: str, rule_id: str) -> None:
        """ADM-10(b): Remove every candidate of a rule, retaining rule status."""
        self._not_running(run_id)
        self._rule_row(run_id, rule_id)
        for c in self._rule_candidates(rule_id):
            self._remove_candidate_row(c["candidate_id"])
        self.broker.publish(run_id, "candidates", self.candidate_counts(run_id))

    def retry_rule(self, run_id: str, rule_id: str) -> dict:
        """ADM-10(b): Remove all candidates and regenerate the rule from scratch on next Resume; pin versions when reopening."""
        self._remove_rule_candidates(run_id, rule_id)
        self.save_reboot_checkpoint(run_id, rule_id, None)
        self._reopen_rule(rule_id, from_scratch=True)
        self.broker.publish(run_id, "rule", dict(self.rule_progress(run_id), rule=rule_id, status=None))
        return {"ok": True, "rule_id": rule_id}

    def delete_rule(self, run_id: str, rule_id: str) -> dict:
        """Delete all generated output for a source rule and close it."""
        self._remove_rule_candidates(run_id, rule_id)
        self.save_reboot_checkpoint(run_id, rule_id, None)
        self.conn.execute("UPDATE rule_item SET status='FAILED', closed_at=?, active_stage=NULL, active_candidate=NULL, "
                          "failure_reason=NULL WHERE rule_id=?", (self.clock(), rule_id))
        self.conn.execute("DELETE FROM session_state WHERE rule_id=?", (rule_id,))
        self.conn.commit()
        self.broker.publish(run_id, "rule", dict(self.rule_progress(run_id), rule=rule_id, status="FAILED"))
        return {"ok": True, "rule_id": rule_id}

    def delete_run(self, run_id: str) -> dict:
        """ADM-10(b): Delete from Admin run list only; preserve Dashboard records and run directory (architecture §0/§9)."""
        self._not_running(run_id)
        ctx = self.runs.pop(run_id, None)
        if ctx is not None and ctx.engine is not None:
            ctx.engine.close()
        rule_ids = [r["rule_id"] for r in self.rules(run_id)]
        self.conn.execute("DELETE FROM reboot_checkpoint WHERE run_id=?", (run_id,))
        for rid in rule_ids:
            self.conn.execute("DELETE FROM session_state WHERE rule_id=?", (rid,))
            self.conn.execute("DELETE FROM candidate WHERE rule_id=?", (rid,))
        self.conn.execute("DELETE FROM approval_request WHERE run_id=?", (run_id,))
        self.conn.execute("DELETE FROM incident WHERE run_id=?", (run_id,))  # GLB-12 incidents are also Admin progress for this run.
        self.conn.execute("DELETE FROM rule_item WHERE run_id=?", (run_id,))
        self.conn.execute("DELETE FROM run WHERE run_id=?", (run_id,))
        self.conn.commit()
        return {"ok": True}

    def has_queued(self, run_id: str) -> bool:
        """ADM-10: Whether selected pending rules exist, including COMPLETED runs with queued regeneration."""
        return any(r["status"] not in RULE_TERMINAL for r in self.selected_rules(run_id))

    # ---------------- ADM-08 Outputs ----------------
    async def finish_run(self, run_id: str) -> dict:
        """HM-01/ADM-08: All rules terminated → stop HM with a final pending-event pass → XCCDF/export/conflict outputs → COMPLETED."""
        ctx = self.context(run_id)
        generation = ctx.lifecycle_generation
        log.info("PATH:run_end")
        await asyncio.wait_for(ctx.engine.skill_manager.stop(), timeout=600)
        if ctx.paused or generation != ctx.lifecycle_generation:  # GLB-12: Stop wins over delayed completion.
            return {"conflicts": []}
        out_dir = ctx.run_dir / OUTPUT_DIR
        out_dir.mkdir(exist_ok=True)
        if ctx.config.workflow_version in ("6", "7"):
            from app.components.fix_data import FixLedger
            (out_dir / "fix_data.sh").write_text(FixLedger(ctx.run_dir).script(), encoding="utf-8", newline="\n")
        if ctx.config.workflow_version == "5.1":
            from app.components.batch_script import assemble
            finalized = await self._finalized_records(run_id, ctx.engine.servers)
            live = {c["candidate_id"] for c in self.candidates(run_id)}
            ordered = {row["rule_id"]: row["seq"] for row in self.selected_rules(run_id)}
            script = assemble(finalized, ordered, live)
            if script:
                (out_dir / "apply.sh").write_text(script, encoding="utf-8", newline="\n")
                pinned = next((json.loads(row["pinned_versions_json"])
                               for row in self.selected_rules(run_id)
                               if row.get("pinned_versions_json")), None)
                if pinned is None:
                    raise ValueError("finalized rules have no pinned version record")
                result = await call_server(ctx.engine.servers, "executor", "apply_script",
                                           {"script": script, "versions": pinned})
                if ctx.paused or generation != ctx.lifecycle_generation:
                    return {"conflicts": []}
                step = (result.get("steps") or [None])[0]
                observations = step.get("observations") or [] if step else []
                if (result.get("job_status") != "done" or not observations
                        or any(item.get("exit") != 0 and not item.get("reboot_reconnected")
                               for item in observations)):
                    raise RunPaused(result.get("job_id"),
                                    "final Fix script was denied or did not exit successfully; see apply.sh and execution record")
        await asyncio.wait_for(call_server(ctx.engine.servers, "dashboard_manager", "export_to_files", {}), timeout=600)
        if generation != ctx.lifecycle_generation:
            return {"conflicts": []}
        xccdf = await self.xccdf(run_id)
        if generation != ctx.lifecycle_generation:
            return {"conflicts": []}
        (out_dir / "stig.xccdf.xml").write_bytes(xccdf)
        conflicts = json.loads((out_dir / "conflicts.json").read_text(encoding="utf-8"))
        if generation != ctx.lifecycle_generation:
            return {"conflicts": []}
        if ctx.watch_task is not None and not ctx.watch_task.done():
            ctx.watch_task.cancel()
        eng, ctx.engine = ctx.engine, None  # ADM-08 (revision 30): Stop servers so the next run cannot connect to this run's ports.
        await asyncio.to_thread(eng.close)
        if generation != ctx.lifecycle_generation:
            return {"conflicts": conflicts}
        self._set_run_status(run_id, "COMPLETED")
        self.broker.publish(run_id, "completed", {"conflicts": len(conflicts)})
        return {"conflicts": conflicts}

    async def complete_terminal_run(self, run_id: str) -> dict:
        """Finish outputs for a stopped run whose selected rules are all terminal."""
        ctx = self.context(run_id)
        if self.run_row(run_id)["status"] != "PAUSED" or ctx.engine is not None or self.has_queued(run_id):
            raise RunStateError("run must be stopped with all selected rules finished")
        out_dir = ctx.run_dir / OUTPUT_DIR
        out_dir.mkdir(exist_ok=True)
        async with self._dashboard_servers(run_id) as servers:
            await asyncio.wait_for(call_server(servers, "dashboard_manager", "export_to_files", {}), timeout=600)
        conflicts = json.loads((out_dir / "conflicts.json").read_text(encoding="utf-8"))
        xccdf = await self.xccdf(run_id)
        (out_dir / "stig.xccdf.xml").write_bytes(xccdf)
        self._set_run_status(run_id, "COMPLETED")
        self.broker.publish(run_id, "completed", {"conflicts": len(conflicts)})
        return {"conflicts": conflicts}

    def _exported_records(self, run_id: str) -> list | None:
        """ADM-08: Read output/export.json records without an engine, or None if absent."""
        path = self.context(run_id).run_dir / OUTPUT_DIR / "export.json"
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else data.get("records", [])

    @contextlib.asynccontextmanager
    async def _dashboard_servers(self, run_id: str):
        """ADM-08 (revision 32): Dashboard Manager for output queries: use the live engine connection, or None for COMPLETED runs with saved outputs.
        For stopped runs, briefly launch one Dashboard Manager to query then close it; only Dashboard Manager opens Dashboard files (GLB-04)."""
        ctx = self.context(run_id)
        if ctx.engine is not None:
            yield ctx.engine.servers
            return
        if self.run_row(run_id)["status"] == "COMPLETED" and (ctx.run_dir / OUTPUT_DIR / "export.json").exists():
            yield None
            return
        opener = getattr(self.engine_factory, "dashboard_only", None)
        if opener is None:
            raise RunStateError("outputs are available after the run completes")
        async with self._dm_lock:
            try:
                servers, close = await opener(ctx)
            except ConnectionError as exc:
                raise RunStateError(f"could not start the Dashboard Manager to read this run: {exc}") from exc
            try:
                yield servers
            finally:
                await asyncio.to_thread(close)

    async def _finalized_records(self, run_id: str, servers) -> list:
        """ADM-08: All rule_finalized records via connected Dashboard Manager, or export.json for completed runs."""
        if servers is None:
            recs = self._exported_records(run_id)
            if recs is None:
                raise RunStateError("outputs are available after the run completes")
            return [r for r in recs if r.get("kind") == "evidence" and r.get("event_type") == "rule_finalized"]
        return await call_server(servers, "dashboard_manager", "query", {"kind": "evidence", "filter": {"event_type": "rule_finalized"}})

    async def xccdf(self, run_id: str) -> bytes:
        """ADM-08(a): XCCDF from finalized rule_body records; Group/title = SRG ID, Rule/version = STIG ID, in rule seq/candidate order.
        Exclude candidates removed under ADM-10 (revision 29)."""
        signature = self._xccdf_signature(run_id)
        cached = self._read_xccdf_cache(run_id, signature)
        if cached is not None:
            return cached
        ctx = self.context(run_id)
        if ctx.engine is not None:
            generated = self._xccdf_from_memory(run_id, ctx.engine, signature)
            if generated is not None:
                return generated
        rows = {r["rule_id"]: r for r in self.rules(run_id)}
        live = {c["candidate_id"] for c in self.candidates(run_id)}
        items = []
        async with self._dashboard_servers(run_id) as servers:
            finalized = await self._finalized_records(run_id, servers)
        for rec in finalized:
            row = rows.get(rec["rule"])
            if row is None or rec.get("candidate") not in live:  # ADM-10: Exclude removed candidates.
                continue
            srg = json.loads(row["srg_rule_json"])
            content = rec["content"]
            ordinal = int(str(rec.get("candidate") or "0").rsplit("c", 1)[-1] or 0)
            # ADM-08 (revision 31): Group/title uses full input Rule/version source identifier, falling back to Group/title.
            srg_id = srg.get("rule_version") or srg.get("group_title")
            items.append((row["seq"], ordinal, {"group_title": srg_id, "stig_id": content["stig_id"], "rule_body": content["rule_body"]}))
        items.sort(key=lambda t: (t[0], t[1]))
        body = build_output_xccdf(self.run_row(run_id)["product_name"], [i[2] for i in items])
        self._write_xccdf_cache(run_id, signature, body)
        return body

    def _xccdf_signature(self, run_id: str) -> str:
        """Invalidate a download snapshot when its live candidates change."""
        candidates = self.candidates(run_id)
        return json.dumps([self.run_row(run_id)["product_name"], [
            [c["candidate_id"], c["status"], c["stig_id"], c["updated_at"]]
            for c in candidates]], ensure_ascii=False, separators=(",", ":"))

    def _read_xccdf_cache(self, run_id: str, signature: str) -> bytes | None:
        output = self.context(run_id).run_dir / OUTPUT_DIR
        path, marker = output / "stig.xccdf.xml", output / "stig.xccdf.meta.json"
        try:
            if json.loads(marker.read_text(encoding="utf-8"))["signature"] == signature:
                return path.read_bytes()
        except (OSError, ValueError, KeyError):
            pass
        return None

    def _write_xccdf_cache(self, run_id: str, signature: str, body: bytes) -> None:
        output = self.context(run_id).run_dir / OUTPUT_DIR
        output.mkdir(exist_ok=True)
        (output / "stig.xccdf.xml").write_bytes(body)
        (output / "stig.xccdf.meta.json").write_text(
            json.dumps({"signature": signature}, ensure_ascii=False), encoding="utf-8")

    def _xccdf_from_memory(self, run_id: str, eng: Engine, signature: str | None = None) -> bytes | None:
        """Use bodies recorded after finalization while the run's engine is available."""
        candidates = [c for c in self.candidates(run_id) if c["status"] == "FINALIZED"]
        finalized = eng.verifier.finalized
        if any(c["candidate_id"] not in finalized for c in candidates):
            return None
        rows = {r["rule_id"]: r for r in self.rules(run_id)}
        items = []
        for candidate in candidates:
            row = rows[candidate["rule_id"]]
            source = json.loads(row["srg_rule_json"])
            body = finalized[candidate["candidate_id"]]
            items.append((row["seq"], candidate["ordinal"], {
                "group_title": source.get("rule_version") or source.get("group_title"),
                "stig_id": body["stig_id"], "rule_body": body["rule_body"]}))
        items.sort(key=lambda item: (item[0], item[1]))
        result = build_output_xccdf(self.run_row(run_id)["product_name"], [item[2] for item in items])
        self._write_xccdf_cache(run_id, signature or self._xccdf_signature(run_id), result)
        return result

    async def export(self, run_id: str) -> dict:
        """ADM-08(b): Dashboard export {json, md}: current records for running/stopped runs (revision 32), saved outputs for completed runs."""
        ctx = self.context(run_id)
        async with self._dashboard_servers(run_id) as servers:
            if servers is not None:
                return await call_server(servers, "dashboard_manager", "export", {})
        out = ctx.run_dir / OUTPUT_DIR
        records = json.loads((out / "export.json").read_text(encoding="utf-8"))
        md_path = out / "export.md"
        if md_path.exists():
            with md_path.open("r", encoding="utf-8") as source:
                current = source.readline().strip() == HUMAN_MD_MARKER
        else:
            current = False
        if not current:
            updated = render_md(records, ctx.config.language)
            temp = md_path.with_suffix(".md.tmp")
            temp.write_text(updated, encoding="utf-8")
            os.replace(temp, md_path)
        return {"json": records, "md": md_path.read_text(encoding="utf-8")}

    async def conflicts(self, run_id: str) -> list:
        """ADM-08(c): Find condition pairs in finalized target states with equal normalized targets (collapsed spaces/lowercase) but different values via Dashboard Manager
        query(target, target_match=exact), matching Dashboard markdown conflict rules (DM-04). Completed runs use saved output-time conflicts."""
        ctx = self.context(run_id)
        async with self._dashboard_servers(run_id) as servers:
            if servers is not None:
                return await self._conflict_pairs(run_id, servers)
        path = ctx.run_dir / OUTPUT_DIR / "conflicts.json"
        if not path.exists():
            raise RunStateError("outputs are available after the run completes")
        return json.loads(path.read_text(encoding="utf-8"))

    async def _conflict_pairs(self, run_id: str, servers) -> list:
        """ADM-08(c): Compare finalized effects after one Dashboard query."""
        records = await self._finalized_records(run_id, servers)
        return admin_conflict_pairs(records)


# ============================== Production engine (GUIDE §3) ==============================
class AsyncMcpClient:
    """GUIDE §3/LLM-01: Engine-side streamable-http MCP client: call_tool(name, arguments) returns raw CallToolResult preserving isError; list_tools() lists tools.
    One coroutine in a background-thread event loop owns the session for anyio context rules; calls arrive through a queue, like tools_srv/mcp_http.py."""

    def __init__(self, url: str, connect_timeout_s: float = 60.0, connect_retries: int = 0):
        """GUIDE §3: url = http://127.0.0.1:<port>/mcp. Connection failures raise ConnectionError."""
        self.url = url
        self.connect_retries = connect_retries
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._error = None
        self._queue = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(connect_timeout_s) or self._error is not None:
            raise ConnectionError(f"MCP server not reachable at {url}: {self._error}")

    def _run(self) -> None:
        """GUIDE §3: Background event loop."""
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve())
        finally:
            self._loop.close()

    async def _serve(self) -> None:
        """ADM-05: This coroutine owns one connection/session and schedules queued calls concurrently on its loop, so waits such as EX-03 approval
        do not block other calls. Discard results for cancelled callers without closing the connection. On shutdown, cancel outstanding calls and
        send ConnectionError to waiting callers. Session open/close stays in this coroutine for anyio context rules."""
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        import httpx
        self._queue = asyncio.Queue()
        tasks: set = set()
        try:
            transport = httpx.AsyncHTTPTransport(retries=self.connect_retries)
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=None), transport=transport) as http_client:
                async with streamable_http_client(self.url, http_client=http_client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        self._ready.set()
                        while True:
                            item = await self._queue.get()
                            if item is None:
                                break
                            task = asyncio.create_task(self._handle(session, *item))
                            tasks.add(task)
                            task.add_done_callback(tasks.discard)
        except BaseException as exc:  # noqa: BLE001
            self._error = exc
            if not isinstance(exc, asyncio.CancelledError):
                log.exception("MCP client transport failed at %s", self.url)
            if not self._ready.is_set():
                self._ready.set()
        finally:
            for task in list(tasks):
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _handle(self, session, op: str, args, fut) -> None:
        """ADM-05: Deliver one call's result/error only to live callers; discard on caller cancellation. Connection shutdown cancellation returns ConnectionError."""
        try:
            res = await (session.list_tools() if op == "__list__" else session.call_tool(op, args))
        except asyncio.CancelledError:
            if not fut.done():
                detail = f": {type(self._error).__name__}: {self._error}" if self._error else ""
                fut.set_exception(ConnectionError(f"MCP client closed before the call finished{detail}"))
            raise
        except Exception as exc:  # noqa: BLE001 — Propagate to caller while preserving connection.
            if not fut.done():
                fut.set_exception(exc)
            return
        if not fut.done():
            fut.set_result(res)

    async def _submit(self, op: str, args):
        """LLM-01: Queue a call on the background loop and await its result."""
        if self._error is not None:
            raise ConnectionError(f"MCP transport failed: {type(self._error).__name__}: {self._error}") from self._error
        if not self._thread.is_alive():
            raise ConnectionError("MCP client is closed")
        fut: concurrent.futures.Future = concurrent.futures.Future()
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, (op, args, fut))
        except RuntimeError as exc:
            raise ConnectionError(f"MCP client event loop closed: {self._error or exc}") from exc
        return await asyncio.wrap_future(fut)

    async def call_tool(self, name: str, arguments: dict):
        """LLM-01: Call a tool and return its raw result."""
        return await self._submit(name, arguments)

    async def list_tools(self) -> list:
        """LLM-01: List MCP tools."""
        return list((await self._submit("__list__", None)).tools)

    def close(self) -> None:
        """GUIDE §3: Close the session."""
        if self._thread.is_alive() and self._queue is not None:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
            self._thread.join(timeout=10)


def llm_client_for(cfg: RunConfig, agent: str):
    """ADM-01/LLM-01/03: Production LLM client with component provider/model/API key and run D8 api_retry/backoff_base_s/llm_max_output_tokens
    (revision 31: actually pass the output limit) plus D6 cap_overrun_turns."""
    from app.llm.client import LLMClient, make_provider

    c = cfg.llm[agent]
    return LLMClient(make_provider(c.provider, c.model, c.api_key, c.base_url, max_output_tokens=int(cfg.d8["llm_max_output_tokens"])),
                     api_retry=int(cfg.d8["api_retry"]), backoff_base_s=float(cfg.d8["backoff_base_s"]), cap_overrun_turns=int(cfg.d6["cap_overrun_turns"]))


class ProcessEngineFactory:
    """Production engine launches Dashboard Manager, Search, and Executor in order. Pass the target secret only through
    STIGGEN_TARGET_SECRET; connect over MCP and create Generator/Verifier/HM. Executor approvals/notifications use Admin internal HTTP (--admin-url)."""

    SERVER_MODULES = {"dashboard_manager": "tools_srv.dashboard_manager.server",
                      "search": "tools_srv.search.server", "executor": "tools_srv.executor.server"}

    def __init__(self, root: pathlib.Path | None = None, llm_factory=None, server_extra_args: dict | None = None,
                 admin_port: int | None = None):
        """GUIDE §3: root is repository root; tool startup wait uses run D8 server_startup_timeout_s (ADM-04)."""
        self.root = root or pathlib.Path(__file__).resolve().parents[2]
        # TRACE-01 (GUIDE §6 M11): Test hooks enabled only via constructor arguments; defaults use configured providers and normal tool arguments.
        self.llm_factory = llm_factory  # (ctx, agent) → LLMClient
        self.server_extra_args = dict(server_extra_args or {})  # Tool name → additional CLI arguments.
        self.admin_port = admin_port  # Actual listening port; saved run settings may use an older port.

    def _spawn(self, name: str, module: str, ctx: RunContext, args: list | None = None):
        """ADM-04/GUIDE §3: Launch one tool process; target secret only in Executor environment. Default args come from run settings."""
        env = dict(os.environ)
        if name == "executor":
            env["STIGGEN_TARGET_SECRET"] = ctx.config.target.secret
            if ctx.config.workflow_version in ("6", "7"):
                env["STIGER_SUDO_SECRET"] = ctx.config.target.sudo_secret
        log_dir = ctx.run_dir / LOG_DIR  # GLB-12: Persist tool stdout/stderr in the run directory.
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{name}.log"
        with open(log_path, "ab") as out:
            proc = subprocess.Popen([sys.executable, "-m", module, *(self._args(name, ctx) if args is None else args), *self.server_extra_args.get(name, [])],
                                    cwd=str(self.root),
                                    env=env, stdout=out, stderr=subprocess.STDOUT)
        proc.stiggen_log = log_path
        return proc

    @staticmethod
    def _stopper(proc):
        """ADM-04: Terminate a process, wait, then kill if necessary."""
        def stop() -> None:
            _terminate_tool_process(proc)
        return stop

    @staticmethod
    def _close_all(closers: list) -> None:
        """ADM-04: Execute all cleanup callbacks in reverse order, continuing after failures."""
        for c in reversed(closers):
            try:
                c()
            except Exception:  # noqa: BLE001 — Complete all cleanup.
                log.exception("engine start cleanup step failed")

    @staticmethod
    async def _wait_listening(proc, port: int, timeout_s: float, progress=None) -> None:
        """ADM-04 (revision 31): Await the tool port. D8 server_startup_timeout_s measures time without progress, resetting whenever progress()
        changes (Search indexing, SR-01). Servers without progress count from startup. Timeout/early process exit raises ConnectionError."""
        import socket

        deadline = time.monotonic() + float(timeout_s)
        last = progress() if progress else None
        while True:
            if proc.poll() is not None:
                raise ConnectionError(f"tool server exited with {proc.returncode} before listening on {port}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    return
            except OSError:
                now = progress() if progress else None
                if now != last:
                    last, deadline = now, time.monotonic() + float(timeout_s)
                if time.monotonic() > deadline:
                    at = f" (last progress: {last})" if last else ""
                    raise ConnectionError(f"tool server did not listen on {port}: no progress for {timeout_s}s{at}") from None
                await asyncio.sleep(0.2)

    @staticmethod
    def _search_progress(ctx: RunContext):
        """ADM-04/07 (revision 31): Read Search progress from runs/<id>/search/progress.json (SR-01), returning a line such as embedding 1234/5322 or None."""
        path = ctx.run_dir / "search" / "progress.json"

        def read():
            try:
                p = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            return p["phase"] + (f" {p['done']}/{p['total']}" if p.get("total") is not None else "")
        return read

    def _args(self, name: str, ctx: RunContext) -> list:
        """GUIDE §3/ADM-01: Tool CLI arguments: ports, paths, and D8 values."""
        cfg, rd, eps = ctx.config, ctx.run_dir, ctx.config.endpoints()
        port = str(cfg.ports[name])
        if name == "dashboard_manager":
            return ["--dir", str(rd / "dashboard"), "--language", cfg.language, "--transport", "http", "--port", port]
        if name == "search":
            use_source_cache = bool(cfg.dev_artifacts_path) and pathlib.Path(cfg.dev_artifacts_path).is_dir()
            return ["--run", ctx.run_id, "--port", port, "--dashboard-url", eps["dashboard_manager"], "--docs", cfg.dev_artifacts_path,
                    "--index-dir", str(rd / "search"), "--config-dir", str(rd / "mutable" / "search"),
                    "--embedding-model", cfg.search_models["embedding_model"], "--reranker-model", cfg.search_models["reranker_model"],
                    "--device", cfg.search_models["device"]] + (  # GUIDE §3 D2: Configured model names and device.
                (["--load-db", cfg.embedding_db_path, "--load-db-name", cfg.embedding_db_name] if cfg.workflow_version in ("6", "7") else
                 ["--cache-root", str(rd.parent / "_search_cache")] if use_source_cache else
                 ["--load-db", cfg.embedding_db_path, "--load-db-name", cfg.embedding_db_name] if cfg.embedding_db_path else []))
        return ["--run", ctx.run_id, "--port", port, "--dashboard-url", eps["dashboard_manager"],
                "--admin-url", f"http://127.0.0.1:{self.admin_port or cfg.ports['admin']}", "--target-host", cfg.target.host, "--target-port", str(cfg.target.port),
                "--target-user", cfg.target.user, "--command-timeout", str(cfg.d8["command_timeout_s"]),
                "--workflow-version", cfg.workflow_version]

    async def dashboard_only(self, ctx: RunContext) -> tuple:
        """ADM-08 (revision 32): Query stopped-run outputs with a temporary Dashboard Manager on a free port, avoiding other runs; return (servers, close)."""
        import socket

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        name = "dashboard_manager"
        proc = self._spawn(name, self.SERVER_MODULES[name], ctx,
                           ["--dir", str(ctx.run_dir / "dashboard"), "--language", ctx.config.language, "--transport", "http", "--port", str(port)])
        closers = [self._stopper(proc)]
        try:
            timeout_s = float(ctx.config.d8["server_startup_timeout_s"])
            await self._wait_listening(proc, port, timeout_s)
            client = await asyncio.to_thread(AsyncMcpClient, f"http://127.0.0.1:{port}/mcp", timeout_s, 2)
            closers.append(client.close)
        except BaseException:
            self._close_all(closers)
            raise
        return {name: client}, lambda: self._close_all(closers)

    async def __call__(self, admin: Admin, ctx: RunContext, bootstrap: bool) -> Engine:
        """ADM-05: Create an engine."""
        from app.components.skill_manager import SkillManager
        from app.skills_lib.store import SkillStore
        if ctx.config.workflow_version == "7":
            from app.components.workflow_7 import Generator, Verifier
        elif ctx.config.workflow_version == "6":
            from app.components.workflow_6 import Generator, Verifier
        elif ctx.config.workflow_version == "5.1":
            from app.components.workflow_51 import Generator, Verifier
        elif ctx.config.workflow_version == "5":
            from app.components.workflow_5 import Generator, Verifier
        elif ctx.config.workflow_version == "4.2":
            from app.components.workflow_42 import Generator, Verifier
        elif ctx.config.workflow_version == "4.1":
            from app.components.workflow import Generator, Verifier
        else:
            raise ValueError(f"unsupported workflow version: {ctx.config.workflow_version}")

        closers, servers, catalog, procs = [], {}, {}, {}
        if self.llm_factory is not None:
            log.warning("TEST SEAM: llm_factory")
        if self.server_extra_args:
            log.warning("TEST SEAM: server_extra_args %s", sorted(self.server_extra_args))
        timeout_s = float(ctx.config.d8["server_startup_timeout_s"])
        stage = None
        try:
            for name, module in self.SERVER_MODULES.items():
                stage = name
                ctx.set_startup("servers", name)  # ADM-07 (revision 31).
                proc = self._spawn(name, module, ctx)
                closers.append(self._stopper(proc))
                procs[name] = (proc, proc.stiggen_log)
                await self._wait_listening(proc, int(ctx.config.ports[name]), timeout_s, self._search_progress(ctx) if name == "search" else None)
                client = await asyncio.to_thread(AsyncMcpClient, ctx.config.endpoints()[name], timeout_s,
                                                 2 if name == "dashboard_manager" else 0)
                closers.append(client.close)
                servers[name] = client
                catalog[name] = await client.list_tools()
            # ADM-04/EX-05: Listening is not proof of target connectivity.
            # Authenticate before constructing agents or allowing bootstrap model requests.
            stage = "executor"
            connected = await call_server(servers, "executor", "status", {})
            recovery_pending = (ctx.config.workflow_version == "7" and
                                admin._pending_v7_recovery(ctx.run_id) is not None)
            if ctx.vm_restored and not recovery_pending:
                deadline = time.monotonic() + max(300, ctx.config.reconnect_wait_s)
                while connected.get("connected") is not True and time.monotonic() < deadline:
                    ctx.set_startup("target")
                    await asyncio.sleep(ctx.config.reconnect_interval_s)
                    connected = await call_server(servers, "executor", "status", {})
            ctx.vm_restored = False
            if connected.get("connected") is not True and not recovery_pending:
                reason = connected.get("reason") or "SSH connection unavailable"
                raise ConnectionError(f"target connection failed before agent bootstrap: {reason}; no model requests started")
            from tools_srv.dashboard_manager.client import DashboardClient

            stage = "dashboard_manager"
            dm_sync = await asyncio.to_thread(DashboardClient, ctx.config.endpoints()["dashboard_manager"])  # SKF-03: Version-history recording.
            closers.append(dm_sync.close)
        except BaseException as exc:  # noqa: BLE001 — ADM-04 (revision 27): Close everything already launched on any stage failure.
            if not isinstance(exc, Exception):
                self._close_all(closers)  # On cancellation/interruption, clean up without another await, then propagate the original exception.
                raise
            await asyncio.to_thread(self._close_all, closers)
            tail = log_tail(procs[stage][1]) if stage in procs else ""
            last = tail.strip().splitlines()[-1] if tail.strip() else ""
            if stage == "executor" and str(exc).startswith("target connection failed before agent bootstrap:"):
                last = ""  # The Executor log's SSE shutdown line is unrelated to the SSH refusal.
            err = ConnectionError(f"tool_server_start_failed: {stage}: {exc}" + (f" | {last}" if last else ""))
            err.stiggen_server, err.stiggen_detail = stage, (f"{LOG_DIR}/{stage}.log\n{tail}" if tail else None)  # GLB-12: Incident details.
            raise err from exc

        def llm(agent):
            """ADM-01/LLM-01: Per-component provider/model/API-key LLM client, or injected llm_factory test hook."""
            client = self.llm_factory(ctx, agent) if self.llm_factory is not None else llm_client_for(ctx.config, agent)
            generation = ctx.lifecycle_generation

            async def record_activity(event):
                """ADM-07: Bind this engine generation and role to the activity recorder."""
                await admin._record_agent_activity(ctx, servers, agent, generation, event)

            client.on_activity = record_activity

            async def record_usage(usage):
                """LLM-01/DM-01: Persist provider usage through Dashboard Manager, including failed API attempts."""
                await call_server(servers, "dashboard_manager", "write", {"kind": "evidence", "payload": {
                    "run": ctx.run_id, "rule": usage["rule"], "candidate": usage["candidate"],
                    "stage": usage["stage"] or "bootstrap", "component": agent, "event_type": None,
                    "ts": _now(), "content": {"llm_usage": usage}}})
                admin.record_token_usage(ctx.run_id, usage)

            client.on_usage = record_usage
            return client

        cfg = ctx.config
        try:
            skills = SkillStore(self.root / "skills", ctx.run_dir / "mutable" / "skills", dm_sync)
            generation = ctx.lifecycle_generation

            async def record_executor_call(event):
                """ADM-07: Show code-issued target calls with their literal MCP arguments and result."""
                await admin._record_agent_activity(ctx, servers, "generator", generation, event)

            generator_callbacks = {"on_candidate": admin._on_candidate(ctx.run_id),
                                   "on_stage": admin._on_stage(ctx.run_id),
                                   "on_execute": record_executor_call}
            if cfg.workflow_version in ("6", "7"):
                from app.components.fix_data import FixLedger
                from app.components.vmware_handler import VMwareHandler
                ledger = FixLedger(ctx.run_dir)
                if cfg.workflow_version == "7":
                    from app.components.vm_run_state import VMRunState
                    vmware = VMRunState(admin.runs_root, cfg).handler(ctx.run_id)
                else:
                    vmware = VMwareHandler(cfg.vmrun_path, cfg.vmx_path, cfg.baseline_snapshot)
                await asyncio.to_thread(vmware.checkpoint)
                generator_callbacks.update(ledger=ledger, vmware=vmware,
                                           reconnect_wait_s=cfg.reconnect_wait_s,
                                           reconnect_interval_s=cfg.reconnect_interval_s)
            if cfg.workflow_version in ("4.2", "5"):
                generator_callbacks.update(
                    load_reboot_checkpoint=lambda rule_id: admin.reboot_checkpoint(ctx.run_id, rule_id),
                    save_reboot_checkpoint=lambda rule_id, payload: admin.save_reboot_checkpoint(ctx.run_id, rule_id, payload))
            gen = Generator(llm("generator"), servers, catalog, skills, None, ctx.run_id, cfg.product_name, cfg.language, cfg.d6, cfg.d8,
                            **generator_callbacks)
            ver = Verifier(llm("verifier"), servers, catalog, skills, VerifierAdminBridge(admin, ctx.run_id), ctx.run_id, cfg.product_name,
                           cfg.language, cfg.d6, cfg.d8, generator=gen,
                           **({"ledger": ledger} if cfg.workflow_version in ("6", "7") else {}))
            gen.verifier = ver
            hm = SkillManager(llm("skill_manager"), servers, catalog, skills, ctx.run_id, cfg.language, cfg.d7, cfg.d8,
                              product=cfg.product_name, workflow_version=cfg.workflow_version)
            gen.on_failure_event = hm.notify_failure
            ver.on_failure_event = hm.notify_failure
        except BaseException as exc:  # GLB-12/ADM-04: Post-startup failures such as LLM client creation must not leave processes running.
            await asyncio.to_thread(self._close_all, closers)
            if not isinstance(exc, Exception):
                raise
            raise ConnectionError(f"tool_server_start_failed: engine: {type(exc).__name__}: {exc}") from exc
        return Engine(servers=servers, skills=skills, generator=gen, verifier=ver, skill_manager=hm, closers=closers, procs=procs)
