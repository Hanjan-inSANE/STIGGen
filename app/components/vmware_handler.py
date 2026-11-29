"""Code-owned recovery of a VMware Workstation target; never exposed to an agent."""
import pathlib
import re
import subprocess
import time


LATEST = re.compile(r"^latest_(\d+)$")


class VMwareHandler:
    def __init__(self, executable: str, vmx_path: str, baseline: str,
                 run_id: str | None = None, legacy_snapshot: str | None = None):
        self.executable = pathlib.Path(executable)
        self.vmx_path = pathlib.Path(vmx_path)
        self.baseline = baseline
        self.run_id = run_id
        self.legacy_snapshot = legacy_snapshot
        if not self.executable.is_file() or not self.vmx_path.is_file():
            raise ValueError("VMware executable and VMX file must exist")

    def _run(self, *args: str) -> str:
        completed = subprocess.run([str(self.executable), "-T", "ws", *args],
                                   capture_output=True, text=True,
                                   timeout=1800 if args[0] == "snapshot" else 600, check=False)
        if completed.returncode:
            raise RuntimeError(f"vmrun {args[0]} failed: {(completed.stderr or completed.stdout).strip()}")
        return completed.stdout

    def snapshots(self) -> list[str]:
        lines = self._run("listSnapshots", str(self.vmx_path)).splitlines()
        return [line.strip() for line in lines[1:] if line.strip()]

    def checkpoint(self) -> tuple[str, int]:
        names = self.snapshots()
        if self.baseline not in names:
            raise ValueError(f"immutable baseline snapshot is missing: {self.baseline}")
        pattern = (re.compile(rf"^latest_{re.escape(self.run_id)}_(\d+)$")
                   if self.run_id else LATEST)
        latest = [(name, int(match.group(1))) for name in names if (match := pattern.fullmatch(name))]
        if len(latest) > 1:
            raise ValueError("more than one latest snapshot exists for this run")
        if not latest and self.legacy_snapshot in names:
            match = LATEST.fullmatch(self.legacy_snapshot)
            if match:
                latest = [(self.legacy_snapshot, int(match.group(1)))]
        return latest[0] if latest else (self.baseline, 0)

    def latest_name(self, number: int) -> str:
        if self.run_id:
            return f"latest_{self.run_id}_{number:04d}"
        return f"latest_{number:04d}"

    def revert(self, snapshot: str) -> None:
        if snapshot not in self.snapshots():
            raise ValueError(f"snapshot disappeared: {snapshot}")
        self._run("revertToSnapshot", str(self.vmx_path), snapshot)
        running = self._run("list")
        if str(self.vmx_path).casefold() not in running.casefold():
            self._run("start", str(self.vmx_path), "nogui")

    def replace_latest(self, old: str, number: int) -> str:
        new_name = self.latest_name(number)
        if new_name in self.snapshots() and new_name != old:
            raise ValueError(f"managed snapshot name already exists: {new_name}")
        running = str(self.vmx_path).casefold() in self._run("list").casefold()
        if not running:
            raise RuntimeError("VM must be running before the latest snapshot is replaced")
        if old != self.baseline:
            self._run("deleteSnapshot", str(self.vmx_path), old)
        self._run("snapshot", str(self.vmx_path), new_name)
        return new_name
