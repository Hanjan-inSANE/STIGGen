"""ADM-01: Run configuration (RunConfig): GUI inputs and defaults. D5-D8 defaults match REQ §13 (= elements.json budgets) and can be changed in the GUI (GUIDE §3).
API keys and target secrets (passwords/key paths) stay in memory and are neither saved nor logged; public() excludes them (ADM-01)."""
import copy
from dataclasses import dataclass, field

AGENTS: tuple[str, ...] = ("generator", "verifier", "skill_manager")
from app.llm.client import PROVIDER_ADAPTERS  # noqa: E402 — LLM-01: The adapter table defines supported providers; do not duplicate names.

PROVIDERS: tuple[str, ...] = tuple(PROVIDER_ADAPTERS)
# ADM-09 (revision 31): Previously saved configuration names mapped to current names when resuming.
RENAMED_PROVIDERS: dict = {"llama": "openai_compatible"}
RENAMED_D8: dict = {"anthropic_max_tokens": "llm_max_output_tokens"}
LANGUAGES: tuple[str, ...] = ("ko", "en")  # GLB-10
TOOLS: tuple[str, ...] = ("dashboard_manager", "search", "executor")
DEFAULT_LIBRARY = "assets/library"  # ADM-01 (revision 29): SRG/STIG Library bundled with the repository.

# ADM-01 (revision 23): Default ports, configurable in settings.
DEFAULT_PORTS: dict[str, int] = {"admin": 8000, "dashboard_manager": 8765, "search": 8767, "executor": 8768}

# REQ §13 D5-D8 defaults (match elements.json budgets; checked by T-ADM-05).
D5_CONCURRENT_RULES = 1
D6_DEFAULTS: dict[str, int] = {
    "tool_calls_per_rule": 30, "tool_calls_per_candidate": 20,
    "target_state_rewrite": 1,
    "check_rewrite": 2, "fix_rewrite": 2, "cap_overrun_turns": 3,
}
D7_DEFAULTS: dict[str, float] = {"bootstrap_search": 30, "bootstrap_tool_calls": 30, "version_retry": 2,
                                 "watch_tool_calls": 20}
D8_DEFAULTS: dict[str, float] = {
    "command_timeout_s": 120, "api_retry": 5, "backoff_base_s": 1.0,
    "llm_max_output_tokens": 64000, "server_startup_timeout_s": 600,
}

# GUIDE §3 D2: Search embedding/reranking model names and device are configurable settings.
SEARCH_MODEL_DEFAULTS: dict[str, str] = {"embedding_model": "Qwen/Qwen3-Embedding-0.6B", "reranker_model": "Qwen/Qwen3-Reranker-0.6B", "device": "cuda"}


@dataclass
class LlmConfig:
    """ADM-01: Provider, model, in-memory API key, and optional endpoint for one component. The user selects the provider; no default (revision 31)."""
    provider: str = ""
    model: str = ""
    api_key: str = field(default="", repr=False)
    base_url: str | None = None

    def public(self) -> dict:
        """ADM-01: Persistable settings, excluding the API key."""
        return {"provider": self.provider, "model": self.model, "base_url": self.base_url}


@dataclass
class TargetConfig:
    """ADM-01: Target System connection settings passed to Executor. The secret (password or key path) stays in memory."""
    host: str = ""
    port: int = 22
    user: str = ""
    secret: str = field(default="", repr=False)
    sudo_secret: str = field(default="", repr=False)

    def public(self) -> dict:
        """ADM-01: Persistable settings, excluding secrets."""
        return {"host": self.host, "port": self.port, "user": self.user}


@dataclass
class RunConfig:
    """ADM-01: Run settings. product_name is the STIG ID prefix and product name in the initial card (GEN-03, ADM-08 a)."""
    product_name: str = ""
    workflow_version: str = "7"
    library_path: str = DEFAULT_LIBRARY
    srg_file: str = ""
    dev_artifacts_path: str = ""
    embedding_db_path: str = ""  # ADM-01 (revision 31): Existing embedding DB directory; skips embedding Dev. Artifacts when set.
    embedding_db_name: str = ""  # Name (index ID) of the embedding DB to load.
    language: str = "en"  # ADM-01 (revision 29): English by default.
    always_approve: bool = False
    always_finalize: bool = False  # GLB-08 (revision 29): Always approve rule finalization.
    select_rules: bool = False  # ADM-03 (revision 29): Select rules on the dashboard after creating the run.
    llm: dict = field(default_factory=lambda: {a: LlmConfig() for a in AGENTS})
    ports: dict = field(default_factory=lambda: dict(DEFAULT_PORTS))
    search_models: dict = field(default_factory=lambda: dict(SEARCH_MODEL_DEFAULTS))  # GUIDE §3 D2
    target: TargetConfig = field(default_factory=TargetConfig)
    d5_concurrent_rules: int = D5_CONCURRENT_RULES
    d6: dict = field(default_factory=lambda: dict(D6_DEFAULTS))
    d7: dict = field(default_factory=lambda: dict(D7_DEFAULTS))
    d8: dict = field(default_factory=lambda: dict(D8_DEFAULTS))
    vmx_path: str = ""
    vmrun_path: str = ""
    baseline_snapshot: str = "noncompliant"
    reconnect_wait_s: int = 300
    reconnect_interval_s: int = 10

    def endpoints(self) -> dict:
        """ADM-01: Endpoints for the configured MCP tool servers."""
        return {t: f"http://127.0.0.1:{self.ports[t]}/mcp" for t in TOOLS}

    def budgets(self) -> dict:
        """GUIDE §5-A run.budgets_json: D5~D8."""
        return {"D5": self.d5_concurrent_rules, "D6": dict(self.d6), "D7": dict(self.d7), "D8": dict(self.d8)}

    def public(self) -> dict:
        """ADM-01: All settings safe to persist or log, excluding API keys and target secrets."""
        return {"product_name": self.product_name, "workflow_version": self.workflow_version,
                "library_path": self.library_path, "srg_file": self.srg_file,
                "dev_artifacts_path": self.dev_artifacts_path, "embedding_db_path": self.embedding_db_path, "embedding_db_name": self.embedding_db_name,
                "language": self.language, "always_approve": self.always_approve,
                "always_finalize": self.always_finalize, "select_rules": self.select_rules, "llm": {a: c.public() for a, c in self.llm.items()}, "ports": dict(self.ports), "search_models": dict(self.search_models), "target": self.target.public(),
                "vmx_path": self.vmx_path, "vmrun_path": self.vmrun_path,
                "baseline_snapshot": self.baseline_snapshot,
                "reconnect_wait_s": self.reconnect_wait_s,
                "reconnect_interval_s": self.reconnect_interval_s,
                "endpoints": self.endpoints(), **self.budgets()}

    def validate(self) -> list:
        """ADM-01: Required fields and value ranges. Return reasons; an empty list means valid."""
        reasons = []
        # Source artifacts take precedence; a DB path without artifacts remains supported for older runs.
        required = ("product_name", "srg_file") + (() if self.dev_artifacts_path.strip() else
                                                     (("embedding_db_name",) if self.embedding_db_path.strip() else ("dev_artifacts_path",)))
        for name in required:
            if not str(getattr(self, name) or "").strip():
                reasons.append(f"{name} is required")
        if self.language not in LANGUAGES:
            reasons.append(f"language must be one of {LANGUAGES}")
        if self.workflow_version not in ("4.1", "4.2", "5", "5.1", "6", "7"):
            reasons.append("workflow_version must be 4.1, 4.2, 5, 5.1, 6, or 7")
        if self.workflow_version in ("6", "7"):
            for name in ("embedding_db_path", "embedding_db_name", "vmx_path", "vmrun_path", "baseline_snapshot"):
                if not str(getattr(self, name)).strip():
                    reasons.append(f"{name} is required for workflow 6 or 7")
            if self.d5_concurrent_rules != 1:
                reasons.append("workflow 6 or 7 processes one SRG rule at a time (D5 must be 1)")
            if self.target.user.lower() == "root":
                reasons.append("workflow 6 or 7 requires a dedicated non-root SSH account")
            if self.reconnect_wait_s < 300 or self.reconnect_interval_s < 1:
                reasons.append("workflow 6 or 7 reconnect wait must be >= 300 s and interval >= 1 s")
        for a, c in self.llm.items():
            if not c.provider:
                reasons.append(f"{a}.provider is required")
            elif c.provider not in PROVIDERS:
                reasons.append(f"{a}.provider must be one of {PROVIDERS}")
        if int(self.d5_concurrent_rules) < 1:
            reasons.append("D5 concurrent rules must be >= 1")
        return reasons

    @classmethod
    def from_public(cls, data: dict) -> "RunConfig":
        """ADM-09: Reconstruct from saved public settings. API keys/secrets remain empty and must be reentered on resume."""
        data = copy.deepcopy(data)
        cfg = cls(product_name=data.get("product_name", ""), workflow_version=data.get("workflow_version", "4.1"),
                  library_path=data.get("library_path", ""), srg_file=data.get("srg_file", ""),
                  dev_artifacts_path=data.get("dev_artifacts_path", ""), embedding_db_path=data.get("embedding_db_path", ""),
                  embedding_db_name=data.get("embedding_db_name", ""), language=data.get("language", "en"),
                  always_approve=bool(data.get("always_approve")), always_finalize=bool(data.get("always_finalize")),
                  select_rules=bool(data.get("select_rules")),
                  vmx_path=data.get("vmx_path", ""), vmrun_path=data.get("vmrun_path", ""),
                  baseline_snapshot=data.get("baseline_snapshot", "noncompliant"),
                  reconnect_wait_s=int(data.get("reconnect_wait_s", 300)),
                  reconnect_interval_s=int(data.get("reconnect_interval_s", 10)))
        for a, c in (data.get("llm") or {}).items():
            if a == "harness_manager":
                a = "skill_manager"
            provider = c.get("provider") or ""
            cfg.llm[a] = LlmConfig(provider=RENAMED_PROVIDERS.get(provider, provider), model=c.get("model", ""), base_url=c.get("base_url"))
        cfg.ports.update(data.get("ports") or {})
        cfg.search_models.update(data.get("search_models") or {})
        t =data.get("target") or {}
        cfg.target = TargetConfig(host=t.get("host", ""), port=int(t.get("port", 22)), user=t.get("user", ""))
        cfg.d5_concurrent_rules = int(data.get("D5", D5_CONCURRENT_RULES))
        cfg.d6.update({k: v for k, v in (data.get("D6") or {}).items() if k in D6_DEFAULTS})
        if cfg.workflow_version in ("6", "7"):
            cfg.d6.pop("target_state_rewrite", None)
        cfg.d7.update({k: v for k, v in (data.get("D7") or {}).items() if k in D7_DEFAULTS})
        cfg.d8.update({RENAMED_D8.get(k, k): v for k, v in (data.get("D8") or {}).items()
                       if RENAMED_D8.get(k, k) in D8_DEFAULTS})
        return cfg


