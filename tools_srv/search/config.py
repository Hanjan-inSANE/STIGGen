"""SR-03: Mutable Search configuration: source_weights, exclude_sources, default_k, rerank. Start with empty v000 (GLB-06). submit_config validates structure,
registers a new version without in-place edits, atomically replaces the pointer, and records history in Dashboard Manager. Search uses the supplied pinned version.
Storage: runs/<run_id>/mutable/search/vNNN.json + vNNN.meta.json (history, GUIDE section 4) + current.json."""
import datetime
import json
import os
import pathlib
import re

from app.run_dir import CURRENT_FILE
from app.state import ENUMS

CONFIG_ITEMS: tuple = tuple(ENUMS["search_config_items"])
DEFAULT_K = 8  # GUIDE section 3 D2: k=8 when configuration is empty.


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def validate_config(content) -> list:
    """SR-03: Validate four required retrieval settings and optional candidate-pool/navigation settings."""
    if not isinstance(content, dict):
        return ["content must be an object"]
    missing = [k for k in CONFIG_ITEMS if k not in content]
    extra = [k for k in content if k not in (*CONFIG_ITEMS, "candidate_k", "document_guides")]
    if missing or extra:
        return [f"config keys must be exactly {list(CONFIG_ITEMS)} plus optional candidate_k/document_guides (missing {missing}, unknown {extra})"]
    reasons = []
    w = content["source_weights"]
    if not isinstance(w, dict) or not all(isinstance(k, str) and k for k in w):
        reasons.append("source_weights must be an object {glob: weight}")
    else:
        for g, v in w.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                reasons.append(f"source_weights[{g!r}] must be a positive number")
    ex = content["exclude_sources"]
    if not isinstance(ex, list) or not all(isinstance(g, str) and g for g in ex):
        reasons.append("exclude_sources must be a list of glob strings")
    k = content["default_k"]
    if k is not None and (isinstance(k, bool) or not isinstance(k, int) or k < 1):
        reasons.append("default_k must be a positive integer or null")
    if not isinstance(content["rerank"], bool):
        reasons.append("rerank must be a boolean")
    if "candidate_k" in content and (isinstance(content["candidate_k"], bool) or not isinstance(content["candidate_k"], int) or content["candidate_k"] < 1):
        reasons.append("candidate_k must be a positive integer")
    if "document_guides" in content:
        from tools_srv.search.guides import validate_guides
        reasons.extend(validate_guides(content["document_guides"]))
    return reasons


class ConfigStore:
    """SR-03: Configuration version store. dashboard is the DM client for writing version history."""

    def __init__(self, config_dir, dashboard=None, submitted_by: str = "skill_manager", clock=_now):
        """GLB-06: config_dir = runs/<run_id>/mutable/search; v000 and current.json must exist."""
        self.dir = pathlib.Path(config_dir)
        self.dashboard = dashboard
        self.submitted_by = submitted_by
        self.clock = clock
        if not (self.dir / CURRENT_FILE).exists():
            raise FileNotFoundError(f"no {CURRENT_FILE} in {self.dir}")

    def current(self) -> str:
        """SR-03: Current-version pointer."""
        return json.loads((self.dir / CURRENT_FILE).read_text(encoding="utf-8"))["current"]

    def _versions(self) -> list:
        return sorted(p.stem for p in self.dir.glob("v[0-9][0-9][0-9].json"))

    def load(self, version: str) -> dict:
        """SR-03: Configuration for the specified version."""
        p = self.dir / f"{version}.json"
        if not re.fullmatch(r"v\d{3}", str(version)) or not p.exists():
            raise FileNotFoundError(f"search config version {version!r} not found")
        return json.loads(p.read_text(encoding="utf-8"))

    def versions(self) -> dict:
        """SR-03: {current, history[{version, validation, applied_at, submitted_by, reason, source_events}]}."""
        history = []
        for v in self._versions():
            meta = self.dir / f"{v}.meta.json"
            if meta.exists():
                history.append(json.loads(meta.read_text(encoding="utf-8")))
            else:  # v000: Empty structure created at run start (GLB-06).
                history.append({"version": v, "validation": {"ok": True, "reasons": []}, "applied_at": None, "submitted_by": None, "reason": None, "source_events": []})
        return {"current": self.current(), "history": history}

    def submit_config(self, content, reason, source_events) -> dict:
        """SR-03: Validate structure -> register version -> atomically replace pointer (HM-06) -> record history (DM-01 version, tool=search). Rejected submissions consume no number. Returns {ok, reasons[], version|null}."""
        reasons = validate_config(content)
        if reasons:
            return {"ok": False, "reasons": reasons, "version": None}
        existing = self._versions()
        version = f"v{int(existing[-1][1:]) + 1:03d}" if existing else "v001"
        (self.dir / f"{version}.json").write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")
        validation = {"ok": True, "reasons": []}
        meta = {"version": version, "validation": validation, "applied_at": self.clock(), "submitted_by": self.submitted_by,
                "reason": reason, "source_events": list(source_events or [])}
        (self.dir / f"{version}.meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp = self.dir / (CURRENT_FILE + ".tmp")
        tmp.write_text(json.dumps({"current": version}), encoding="utf-8")
        os.replace(tmp, self.dir / CURRENT_FILE)
        if self.dashboard is not None:
            self.dashboard.write("version", {"tool": "search", "version": version, "validation": validation, "applied_at": meta["applied_at"],
                                             "submitted_by": self.submitted_by, "source_events": meta["source_events"]})
        return {"ok": True, "reasons": [], "version": version}
