"""Durable, ordered record of human-approved or automatically finalized fixes."""
import json
import os
import shlex
from pathlib import Path


class FixLedger:
    def __init__(self, run_dir: Path):
        self.path = Path(run_dir) / "output" / "fix_data.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._write([])

    def read(self) -> list[dict]:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("fix_data must be a JSON array")
        for number, item in enumerate(data, 1):
            if item.get("number") != number or not isinstance(item.get("fix_commands"), list):
                raise ValueError("fix_data is not an ordered finalized-rule record")
            if "applied" in item and not isinstance(item["applied"], bool):
                raise ValueError("fix_data applied must be a boolean")
            if "recovery_skipped" in item and not isinstance(item["recovery_skipped"], dict):
                raise ValueError("fix_data recovery_skipped must be an object")
        return data

    def _write(self, items: list[dict]) -> None:
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)

    def append(self, *, candidate_id: str, rule_id: str, scope: str,
               check_commands: list[str], fix_commands: list[str], versions: dict,
               applied: bool = True) -> dict:
        items = self.read()
        existing = next((item for item in items if item["candidate_id"] == candidate_id), None)
        proposed = {"candidate_id": candidate_id, "rule_id": rule_id, "scope": scope,
                    "check_commands": list(check_commands), "fix_commands": list(fix_commands),
                    "versions": versions}
        if existing:
            if ({key: existing[key] for key in proposed} != proposed or
                    existing.get("applied", True) != applied):
                raise ValueError("a finalized candidate has conflicting fix_data")
            return existing
        entry = {"number": len(items) + 1, **proposed, "applied": applied}
        self._write([*items, entry])
        return entry

    def mark_recovery_skipped(self, number: int, *, job_id: str, exit_code: int) -> dict:
        """Persist a replay failure so future restores omit this finalized Fix."""
        items = self.read()
        if not 1 <= number <= len(items):
            raise ValueError("recovery item is not in fix_data")
        item = items[number - 1]
        if not item.get("recovery_skipped"):
            item["recovery_skipped"] = {"job_id": job_id, "exit_code": exit_code}
            self._write(items)
        return item

    def script(self) -> str:
        commands = [command for item in self.read() if not item.get("recovery_skipped")
                    for command in item["fix_commands"] if command != "already satisfies"]
        return "#!/bin/sh\nset -e\n" + "\n".join(commands) + ("\n" if commands else "")

    def recovery_script(self, checkpoint: int) -> tuple[str, list[int]]:
        """Replay applied fixes after a snapshot as one ordered Bash script."""
        items = self.read()
        if checkpoint < 0 or checkpoint > len(items):
            raise ValueError("snapshot checkpoint exceeds finalized fix_data")
        lines = ["#!/usr/bin/env bash", "set -e"]
        replayed = []
        for item in items[checkpoint:]:
            if item.get("applied") is False or item.get("recovery_skipped"):
                continue
            commands = [command for command in item["fix_commands"]
                        if command not in ("already satisfies", "# (already compliant)")]
            if not commands:
                continue
            replayed.append(item["number"])
            lines.append(f"printf '__STIGER_REPLAY_START__{item['number']}\\n'")
            lines.extend("bash -c " + shlex.quote(command) for command in commands)
            lines.append(f"printf '__STIGER_REPLAY_DONE__{item['number']}\\n'")
        return "\n".join(lines) + "\n", replayed
