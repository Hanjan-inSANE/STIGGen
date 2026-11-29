"""Keep each v7 run's VMware state separate when one target is reused."""

import hashlib
import json
import os
from pathlib import Path

from app.components.vmware_handler import LATEST, VMwareHandler


class VMRunState:
    def __init__(self, runs_root: Path, config):
        self.runs_root = Path(runs_root)
        self.config = config
        self.vmx_key = str(Path(config.vmx_path).resolve()).casefold()
        digest = hashlib.sha256(self.vmx_key.encode("utf-8")).hexdigest()[:24]
        self.path = self.runs_root / "_vm_states" / f"{digest}.json"

    def _run_config(self, run_id: str) -> dict | None:
        path = self.runs_root / run_id / "run_config.json"
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            if (config.get("workflow_version") == "7" and
                    str(Path(config.get("vmx_path", "")).resolve()).casefold() == self.vmx_key):
                return config
        except (OSError, ValueError, TypeError):
            pass
        return None

    def _run_dirs(self):
        for path in self.runs_root.iterdir():
            if path.is_dir() and self._run_config(path.name) is not None:
                yield path

    def _infer_active(self, requested: str, fresh: bool) -> str | None:
        """One-time migration: last run with recorded activity owns the current VM."""
        activity = []
        for path in self._run_dirs():
            if fresh and path.name == requested:
                continue
            records = path / "dashboard" / "records.jsonl"
            if records.exists() and records.stat().st_size:
                activity.append((records.stat().st_mtime_ns, path.name))
        return max(activity)[1] if activity else None

    def _legacy_owner(self, snapshot: str) -> str | None:
        """Associate a pre-upgrade latest snapshot with the run that recorded it."""
        matches = []
        for path in self._run_dirs():
            records = path / "dashboard" / "records.jsonl"
            if not records.exists():
                continue
            with records.open(encoding="utf-8") as stream:
                for line in stream:
                    if snapshot not in line or '"new_snapshot"' not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if (record.get("stage") == "recovering" and
                            record.get("content", {}).get("new_snapshot") == snapshot):
                        matches.append((record.get("ts", ""), path.name))
        return max(matches)[1] if matches else None

    def _load(self, requested: str, fresh: bool) -> dict:
        if self.path.exists():
            state = json.loads(self.path.read_text(encoding="utf-8"))
            if state.get("vmx_key") != self.vmx_key:
                raise ValueError("VM state file belongs to another target")
            return state
        names = VMwareHandler(self.config.vmrun_path, self.config.vmx_path,
                              self.config.baseline_snapshot).snapshots()
        legacy = [name for name in names if LATEST.fullmatch(name)]
        if len(legacy) > 1:
            raise ValueError("more than one legacy latest snapshot exists")
        snapshot = legacy[0] if legacy else None
        state = {"vmx_key": self.vmx_key,
                 "active_run_id": self._infer_active(requested, fresh),
                 "legacy_snapshot": snapshot,
                 "legacy_owner": self._legacy_owner(snapshot) if snapshot else None,
                 "phase": "active"}
        self._save(state)
        return state

    def _save(self, state: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.path)

    def handler(self, run_id: str) -> VMwareHandler:
        state = self._load(run_id, False)
        legacy = state.get("legacy_snapshot") if state.get("legacy_owner") == run_id else None
        return VMwareHandler(self.config.vmrun_path, self.config.vmx_path,
                             self.config.baseline_snapshot, run_id=run_id,
                             legacy_snapshot=legacy)

    def _ledger_count(self, run_id: str) -> int:
        path = self.runs_root / run_id / "output" / "fix_data.json"
        if not path.exists():
            return 0
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError(f"invalid fix_data for {run_id}")
        return len(data)

    def activate(self, run_id: str, *, fresh: bool,
                 unsafe_owner_ids: frozenset[str] = frozenset()) -> str:
        """Save the current run, then restore the requested run's target state."""
        state = self._load(run_id, fresh)
        if state.get("phase") == "switching":
            pending = state["next_run_id"]
            self.handler(pending).revert(state["next_snapshot"])
            state = {**state, "active_run_id": pending, "phase": "active"}
            state.pop("next_run_id", None)
            state.pop("next_snapshot", None)
            self._save(state)
        if state.get("active_run_id") == run_id:
            return "current"
        target = self.handler(run_id)
        snapshot, _checkpoint = target.checkpoint()
        if fresh:
            snapshot = target.baseline
        elif (snapshot == target.baseline and self._ledger_count(run_id)
              and run_id not in unsafe_owner_ids):
            raise ValueError(f"run {run_id} has finalized fixes but no saved VM snapshot")
        owner = state.get("active_run_id")
        if owner:
            if self._run_config(owner) is None:
                raise ValueError(f"current VM owner has no matching v7 run: {owner}")
            if owner not in unsafe_owner_ids:
                current = self.handler(owner)
                old, _checkpoint = current.checkpoint()
                current.replace_latest(old, self._ledger_count(owner))
        state.update(phase="switching", next_run_id=run_id, next_snapshot=snapshot)
        self._save(state)
        target.revert(snapshot)
        state.update(active_run_id=run_id, phase="active")
        state.pop("next_run_id", None)
        state.pop("next_snapshot", None)
        self._save(state)
        return snapshot
