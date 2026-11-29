"""GLB-12: Infrastructure errors originate in STIGer or its dependencies (tool servers, MCP connections, target system, LLM API), not LLM judgments.
Components do not convert these exceptions into candidate/rule FAILED. They propagate to Admin, stopping the entire run and recording an incident."""

# GLB-12: Incident types (Admin SQLite incident.kind).
KINDS: tuple[str, ...] = ("target_connection", "tool_server_exited", "tool_server_error", "mcp_connection", "llm_unavailable", "internal_error",
                          "output_failed", "admin_restarted", "llm_output_limit")


class InfraError(RuntimeError):
    """GLB-12: One infrastructure error: kind ∈ KINDS, component = source (tool server/agent/admin), message = one-line summary, detail = optional details."""

    def __init__(self, kind: str, component: str, message: str, detail: str | None = None):
        super().__init__(f"{kind}: {component}: {message}")
        self.kind = kind
        self.component = component
        self.message = message
        self.detail = detail


class ToolServerError(InfraError):
    """GLB-12(c)/EX-02: A tool server returned isError, other than invalid_argument for LLM-supplied arguments."""

    def __init__(self, server: str, message: str, detail: str | None = None):
        super().__init__("tool_server_error", server, message, detail)


class McpConnectionError(InfraError):
    """GLB-12(b): MCP connection to a tool server was lost, or a call failed during transport."""

    def __init__(self, server: str, message: str, detail: str | None = None):
        super().__init__("mcp_connection", server, message, detail)


class RunPaused(InfraError):
    """GLB-12(a)/EX-05: A job ended with connection_failed. Executor notified Admin of the target connection failure."""

    def __init__(self, job_id=None, reason: str | None = None):
        super().__init__("target_connection", "executor", reason or "connection to the target system failed", f"job_id={job_id}")
        self.job_id = job_id


class LLMUnavailable(InfraError):
    """GLB-12(d)/LLM-03: LLM API retries were exhausted, or the API returned a nonretryable error."""

    def __init__(self, stage: str, message: str, attempts: int):
        super().__init__("llm_unavailable", f"llm:{stage}", message, f"attempts={attempts}")
        self.stage = stage
        self.attempts = attempts


class LLMOutputLimit(InfraError):
    """GLB-12(h) (revision 31): LLM output was truncated by the STIGer D8 llm_max_output_tokens limit or a provider-side limit.
    Do not classify this as an LLM format failure: that would hide the cause and incorrectly mark the candidate/rule FAILED."""

    def __init__(self, stage: str, stop_reason: str, limit: int | None):
        where = f"the output limit ({limit} tokens, D8 llm_max_output_tokens) or the provider's own limit" if limit else "the provider's output or context limit"
        super().__init__("llm_output_limit", f"llm:{stage}", f"the LLM response was cut off at {where} (stop_reason={stop_reason})",
                         f"stop_reason={stop_reason} limit={limit}")
        self.stage = stage
        self.stop_reason = stop_reason


INVALID_ARGUMENT_MARKERS: tuple[str, ...] = ("invalid_argument", "validation error")


def is_invalid_argument(text: str) -> bool:
    """GLB-12(c): Does the tool error reject the format/value of LLM arguments (tools_srv InvalidArgument or MCP argument validation)?"""
    low = str(text or "").lower()
    return any(m in low for m in INVALID_ARGUMENT_MARKERS)
