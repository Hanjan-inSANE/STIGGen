"""Executor: one FIFO path from Generator commands to the real target and durable observations."""
import asyncio
import datetime
import hashlib
import shlex
import time
import uuid


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class ConnectionLost(Exception):
    """The target was unavailable before or during an execution job."""


class RebootPending(ConnectionLost):
    """The reboot command was sent and SSH dropped, but reconnection is pending."""

    def __init__(self, command: dict, reason: str):
        super().__init__(reason)
        self.command = command


def _power_action(command_text: str) -> str | None:
    """EX-05: Identify isolated reboots for the existing reconnection workflow."""
    try:
        words = shlex.split(command_text)
    except ValueError:
        return None
    if words[:1] == ["sudo"]:
        words = words[1:]
        while words and words[0] in ("-n", "-E", "--"):
            words = words[1:]
    names = [word.rsplit("/", 1)[-1] for word in words]
    if names == ["reboot"] or names == ["shutdown", "-r", "now"] or names == ["shutdown", "--reboot", "now"]:
        return "reboot"
    if any(name in {"reboot", "shutdown", "poweroff", "halt"} for name in names):
        return "unsupported"
    return None


class Executor:
    """Execute exact submitted commands, subject to command approval and target timeouts."""

    def __init__(self, target, dashboard, admin, run_id: str, always_approve: bool = False,
                 command_timeout_s: float = 120.0, clock=_now, workflow_version: str = "4.1"):
        self.target, self.dashboard, self.admin = target, dashboard, admin
        self.run_id, self.always_approve = run_id, bool(always_approve)
        self.command_timeout_s, self.clock = float(command_timeout_s), clock
        self.workflow_version = workflow_version
        self._rebooting = False
        self._reboot_resume_pending = False
        self._queue = None
        self._worker = None

    def _ensure_worker(self):
        if self._worker is None or self._worker.done():
            self._queue = asyncio.Queue()
            self._worker = asyncio.create_task(self._work())

    async def _work(self):
        while True:
            runner, future = await self._queue.get()
            try:
                result = await runner()
            except asyncio.CancelledError:
                if not future.done():
                    future.cancel()
                raise
            except BaseException as exc:
                if not future.done():
                    future.set_exception(exc)
            else:
                if not future.done():
                    future.set_result(result)

    async def _enqueue(self, runner):
        self._ensure_worker()
        future = asyncio.get_running_loop().create_future()
        await self._queue.put((runner, future))
        return await future

    async def _approve(self, job_id, purpose, commands, component):
        if self.always_approve:
            return True, None
        response = await self.admin.request_command_approval({
            "run": self.run_id, "job_id": job_id, "component": component,
            "commands": [{"text": command["text"], "purpose": purpose} for command in commands]})
        if response.get("status") == "APPROVED":
            return True, None
        if response.get("status") == "DENIED":
            return False, response.get("reason")
        raise ValueError("COMMAND approval response must be APPROVED or DENIED")

    async def _run_command(self, command, purpose="fix"):
        start = time.monotonic()
        power_action = _power_action(command["text"]) if self.workflow_version in ("4.2", "5") else None
        if power_action == "reboot" and purpose != "fix":
            raw = {"exit": 2, "stdout": "", "stderr": "A reboot can only be executed as a Fix command.",
                   "seconds": 0.0}
        elif power_action == "unsupported":
            raw = {"exit": 2, "stdout": "", "stderr": "Place a supported reboot command in its own Fix command.",
                   "seconds": 0.0}
        else:
            try:
                if power_action == "reboot":
                    reboot = getattr(self.target, "run_reboot", None)
                    if reboot is None:
                        raw = {"exit": 2, "stdout": "", "stderr": "Target does not support managed reboot.",
                               "seconds": 0.0}
                    else:
                        self._rebooting = True
                        raw = await asyncio.to_thread(reboot, command["text"])
                else:
                    raw = await asyncio.wait_for(asyncio.to_thread(self.target.run, command["text"]),
                                                 timeout=self.command_timeout_s)
            except asyncio.TimeoutError:
                abort = getattr(self.target, "abort", None)
                if abort:
                    abort()
                verify = getattr(self.target, "verify_alive", None)
                if verify:
                    try:
                        await asyncio.to_thread(verify)
                    except ConnectionError as exc:
                        raise ConnectionLost(str(exc)) from exc
                raw = {"exit": None, "stdout": "", "stderr": "", "seconds": self.command_timeout_s,
                       "timed_out": True}
            except ConnectionError as exc:
                if power_action == "reboot" and getattr(self.target, "_reboot_disconnect_seen", False):
                    self._reboot_resume_pending = True
                    raise RebootPending(command, str(exc)) from exc
                raise ConnectionLost(str(exc)) from exc
            finally:
                if power_action == "reboot":
                    self._rebooting = False
        seconds = float(raw.get("seconds", time.monotonic() - start))
        result = {"idx": command["idx"], "exit": raw.get("exit"), "stdout": raw.get("stdout") or "",
                  "stderr": raw.get("stderr") or "", "seconds": seconds,
                  "timed_out": bool(raw.get("timed_out")) or seconds > self.command_timeout_s}
        if raw.get("reboot_reconnected"):
            result["reboot_reconnected"] = True
            result["timed_out"] = False
        result["exec_status"] = ("ok" if result.get("reboot_reconnected") else
                                 "timed_out" if result["timed_out"] else
                                 "ok" if result["exit"] == 0 and not result["stderr"].strip() else "unclassified")
        return result

    async def _record(self, job_id, rule, candidate, versions, steps, job_status, denied_reason=None):
        await asyncio.to_thread(self.dashboard.write, "execution", {
            "run": self.run_id, "rule": rule, "candidate": candidate, "job_id": job_id,
            "job_kind": "execute", "steps": steps, "stopped_at": None,
            "job_status": job_status, "denied_reason": denied_reason,
            "versions": versions, "index_id": versions.get("index_id"), "ts": self.clock()})

    async def execute(self, commands: list[dict], purpose: str, rule: str, candidate: str | None,
                      versions: dict, component: str = "generator") -> dict:
        if self.workflow_version == "5.1":
            raise ValueError("per-rule target execution is disabled in workflow 5.1")
        if purpose not in ("probe", "check", "fix"):
            raise ValueError("purpose must be probe, check, or fix")
        if component not in ("generator", "skill_manager") or (component == "skill_manager" and purpose != "probe"):
            raise ValueError("skill_manager may use only probe execution")
        if not isinstance(commands, list) or not commands:
            raise ValueError("commands must be a nonempty list")
        if any(not isinstance(c, dict) or type(c.get("idx")) is not int or
               not isinstance(c.get("text"), str) or not c["text"].strip() for c in commands):
            raise ValueError("each command must contain integer idx and nonempty text")
        if len({c["idx"] for c in commands}) != len(commands):
            raise ValueError("command idx values must be unique")
        job_id = f"job-{uuid.uuid4().hex[:12]}"
        approved, reason = await self._approve(job_id, purpose, commands, component)
        if not approved:
            await self._record(job_id, rule, candidate, versions, [], "denied", reason)
            return {"job_id": job_id, "job_status": "denied", "steps": [],
                    "stopped_at": None, "denied_reason": reason}

        async def run_job():
            steps = []
            try:
                if self.workflow_version not in ("6", "7"):
                    await asyncio.to_thread(self.target.connect)
                observations = []
                for command in commands:
                    observation = await self._run_command(command, purpose)
                    observations.append(observation)
                    if (observation["timed_out"] or (observation["exit"] is None and not observation.get("reboot_reconnected"))
                            or (self.workflow_version in ("4.2", "5", "6", "7") and purpose == "fix" and observation["exit"] != 0)):
                        break
                statuses = [item["exec_status"] for item in observations]
                status = ("timed_out" if "timed_out" in statuses else
                          "unclassified" if "unclassified" in statuses else "ok")
                steps.append({"name": purpose,
                              "commands": [{"idx": c["idx"], "text": c["text"], "purpose": purpose}
                                           for c in commands],
                              "observations": observations, "exec_status": status})
                if self.workflow_version in ("4.2", "5") or (self.workflow_version in ("6", "7") and purpose == "fix"):
                    verify_alive = getattr(self.target, "verify_alive", None)
                    if verify_alive is not None:
                        try:
                            await asyncio.to_thread(verify_alive)
                        except ConnectionError as exc:
                            raise ConnectionLost(str(exc)) from exc
            except RebootPending as exc:
                assert purpose == "fix" and self.workflow_version in ("4.2", "5")
                observations.append({"idx": exc.command["idx"], "exit": None, "stdout": "",
                                     "stderr": str(exc), "seconds": 0.0, "timed_out": False,
                                     "exec_status": "unclassified", "reboot_requested": True,
                                     "reboot_disconnected": True})
                steps.append({"name": purpose,
                              "commands": [{"idx": c["idx"], "text": c["text"], "purpose": purpose}
                                           for c in commands],
                              "observations": observations, "exec_status": "unclassified"})
                await self._record(job_id, rule, candidate, versions, steps, "connection_failed")
                # The Generator verifies this durable record, raises RunPaused,
                # and Admin halts the run. Return first so Admin does not close
                # this Executor's MCP session before its response is delivered.
                self._reboot_resume_pending = False
                return {"job_status": "connection_failed", "steps": steps,
                        "stopped_at": None, "denied_reason": None}
            except (ConnectionError, ConnectionLost) as exc:
                await self._record(job_id, rule, candidate, versions, steps, "connection_failed")
                if self.workflow_version not in ("6", "7"):
                    await self.admin.notify_connection_failed({
                        "run": self.run_id, "job_id": job_id, "job_kind": "execute", "rule": rule,
                        "reason": str(exc)})
                return {"job_status": "connection_failed", "steps": steps,
                        "stopped_at": None, "denied_reason": str(exc)}
            await self._record(job_id, rule, candidate, versions, steps, "done")
            return {"job_status": "done", "steps": steps,
                    "stopped_at": None, "denied_reason": None}

        result = await self._enqueue(run_job)
        return {"job_id": job_id, **result}

    async def apply_script(self, script: str, versions: dict) -> dict:
        """Apply one approved run-wide script once; repeat requests return its durable result."""
        if self.workflow_version not in ("5.1", "7") or not isinstance(script, str) or not script.strip():
            raise ValueError("apply_script requires a nonempty 5.1 or 7 script")
        digest = hashlib.sha256(script.encode("utf-8")).hexdigest()
        job_id = f"job-batch-{digest[:24]}"
        prior = await asyncio.to_thread(self.dashboard.query, "execution", {"job_id": job_id})
        if prior:
            record = prior[0]
            if record.get("run") != self.run_id:
                raise ValueError("batch execution record belongs to a different run")
            return {"job_id": job_id, "job_status": record["job_status"],
                    "steps": record["steps"], "denied_reason": record.get("denied_reason")}
        command = {"idx": 1, "text": script}
        approved, reason = await self._approve(job_id, "fix", [command], "admin")
        if not approved:
            await self._record(job_id, self.run_id, None, versions, [], "denied", reason)
            return {"job_id": job_id, "job_status": "denied", "steps": [], "denied_reason": reason}

        async def run_job():
            steps = []
            try:
                await asyncio.to_thread(self.target.connect)
                lines = script.splitlines(keepends=True)
                last = lines[-1].strip() if lines else ""
                reboot = last if _power_action(last) == "reboot" else None
                body = "".join(lines[:-1]) if reboot else script
                timeout_s = self.command_timeout_s * max(1, len(body.splitlines()))
                try:
                    raw = await asyncio.wait_for(asyncio.to_thread(self.target.run_script, body),
                                                 timeout=timeout_s)
                except asyncio.TimeoutError:
                    abort = getattr(self.target, "abort", None)
                    if abort:
                        abort()
                    raw = {"exit": None, "stdout": "", "stderr": "batch script timed out",
                           "seconds": timeout_s, "timed_out": True}
                seconds = float(raw.get("seconds", 0))
                observation = {"idx": 1, "exit": raw.get("exit"), "stdout": raw.get("stdout") or "",
                               "stderr": raw.get("stderr") or "", "seconds": seconds,
                               "timed_out": bool(raw.get("timed_out")),
                               "exec_status": ("timed_out" if raw.get("timed_out") else
                                               "ok" if raw.get("exit") == 0 else "unclassified")}
                commands = [{"idx": 1, "text": body, "purpose": "fix"}]
                observations = [observation]
                steps = [{"name": "fix", "commands": commands, "observations": observations,
                          "exec_status": observation["exec_status"]}]
                if reboot and observation["exec_status"] == "ok":
                    managed = getattr(self.target, "run_reboot", None)
                    if managed is None:
                        raise ValueError("target has no managed reboot operation")
                    commands.append({"idx": 2, "text": reboot, "purpose": "fix"})
                    reboot_result = await asyncio.to_thread(managed, reboot)
                    observations.append({"idx": 2, "exit": reboot_result.get("exit"),
                                         "stdout": reboot_result.get("stdout") or "",
                                         "stderr": reboot_result.get("stderr") or "",
                                         "seconds": float(reboot_result.get("seconds", 0)),
                                         "timed_out": False,
                                         "reboot_reconnected": bool(reboot_result.get("reboot_reconnected")),
                                         "exec_status": "ok" if reboot_result.get("reboot_reconnected") else "unclassified"})
                    steps[0]["exec_status"] = observations[-1]["exec_status"]
                if steps[0]["exec_status"] == "ok":
                    verify = getattr(self.target, "verify_alive", None)
                    if verify:
                        await asyncio.to_thread(verify)
            except ConnectionError as exc:
                await self._record(job_id, self.run_id, None, versions, steps, "connection_failed")
                if self.workflow_version != "7":
                    await self.admin.notify_connection_failed({"run": self.run_id, "job_id": job_id,
                                                               "job_kind": "execute", "rule": self.run_id,
                                                               "reason": str(exc)})
                return {"job_status": "connection_failed", "steps": steps}
            await self._record(job_id, self.run_id, None, versions, steps, "done")
            return {"job_status": "done", "steps": steps}

        return {"job_id": job_id, **(await self._enqueue(run_job))}

    async def confirm_reboot(self, original_job_id: str, rule: str, candidate: str,
                             versions: dict) -> dict:
        """Continue an approved Fix after a recorded reboot request and fresh SSH connection."""
        if self.workflow_version not in ("4.2", "5"):
            raise ValueError("reboot continuation requires workflow 4.2 or 5")
        records = await asyncio.to_thread(self.dashboard.query, "execution", {"job_id": original_job_id})
        if len(records) != 1:
            raise ValueError("original reboot job was not found")
        original = records[0]
        if (original.get("run") != self.run_id or original.get("rule") != rule
                or original.get("candidate") != candidate or original.get("versions") != versions
                or original.get("job_status") != "connection_failed" or len(original.get("steps") or []) != 1):
            raise ValueError("original reboot job does not match this candidate")
        step = original["steps"][0]
        commands = step["commands"]
        previous = step["observations"]
        if (step.get("name") != "fix" or not previous or len(previous) > len(commands)
                or not previous[-1].get("reboot_requested")
                or not previous[-1].get("reboot_disconnected")
                or any(item.get("idx") != command.get("idx") for item, command in zip(previous, commands))
                or _power_action(commands[len(previous) - 1]["text"]) != "reboot"):
            raise ValueError("original job has no verified pending reboot")
        job_id = f"job-{uuid.uuid4().hex[:12]}"

        async def run_job():
            observations = [dict(item) for item in previous]
            observations[-1].update({"stderr": "", "reboot_reconnected": True,
                                     "recovery_of": original_job_id, "exec_status": "ok"})
            steps = []
            try:
                await asyncio.to_thread(self.target.connect)
                verify = getattr(self.target, "verify_alive", None)
                if verify is not None:
                    await asyncio.to_thread(verify)
                for command in commands[len(previous):]:
                    observation = await self._run_command(command, "fix")
                    observations.append(observation)
                    if observation["timed_out"] or observation["exit"] != 0:
                        break
                status = ("timed_out" if any(o["timed_out"] for o in observations) else
                          "unclassified" if any(o["exec_status"] != "ok" for o in observations) else "ok")
                steps.append({"name": "fix", "commands": commands,
                              "observations": observations, "exec_status": status})
                if verify is not None:
                    await asyncio.to_thread(verify)
            except (ConnectionError, ConnectionLost) as exc:
                await self._record(job_id, rule, candidate, versions, steps, "connection_failed")
                await self.admin.notify_connection_failed({"job_id": job_id, "job_kind": "execute",
                                                           "rule": rule, "reason": str(exc)})
                return {"job_status": "connection_failed", "steps": steps}
            await self._record(job_id, rule, candidate, versions, steps, "done")
            return {"job_status": "done", "steps": steps}

        return {"job_id": job_id, **(await self._enqueue(run_job))}

    async def status(self):
        if self._rebooting or self._reboot_resume_pending:
            return {"connected": True, "rebooting": True}
        try:
            if self.workflow_version not in ("6", "7"):
                await asyncio.to_thread(self.target.connect)
            verify = getattr(self.target, "verify_alive", None)
            if verify is not None:
                await asyncio.to_thread(verify)
        except ConnectionError as exc:
            return {"connected": False, "reason": str(exc)}
        return {"connected": True}


