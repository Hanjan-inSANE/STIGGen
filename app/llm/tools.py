"""Convert MCP tool listings to LLM definitions and relay calls with code-owned run context."""
import asyncio
import copy
import json
import logging
import jsonschema
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from app.infra import InfraError, McpConnectionError, ToolServerError, is_invalid_argument

log = logging.getLogger(__name__)

# LLM-01: Remove injected arguments from LLM definitions and supply them at call time (REQ revision 14 includes search/fetch stage and probe versions).
INJECTED_PARAMS: tuple[str, ...] = ("version", "target_state", "rule", "candidate", "component", "timeout", "stage", "versions", "scope")
# Per-tool injected arguments (elements.json params minus llm_visible_params).
INJECTED_BY_TOOL: dict[str, tuple[str, ...]] = {
    "search": ("version", "rule", "component", "stage"),
    "fetch": ("version", "rule", "component", "stage"),
    **{name: ("version", "rule", "component", "stage") for name in ("catalog", "sections", "read_section", "lookup_rules")},
    "execute": ("rule", "candidate", "versions", "component"),
    "dashboard_query": ("scope",),
}

# elements.json llm_tools/apis: LLM-visible tool name → (server, tool). dashboard_query injects scope into dashboard_manager.query (DM-02).
LLM_TOOLS: dict[str, tuple[str, str]] = {
    "search": ("search", "search"),
    "fetch": ("search", "fetch"),
    **{name: ("search", name) for name in ("catalog", "sections", "read_section", "lookup_rules")},
    "execute": ("executor", "execute"),
    "dashboard_query": ("dashboard_manager", "query"),
}

# elements.json llm_tools: Tools exposed per component (GEN-04, VER-01, HM-02).
LLM_TOOLS_BY_COMPONENT: dict[str, list[str]] = {
    "generator": ["search", "fetch", "catalog", "sections", "read_section", "lookup_rules", "execute", "dashboard_query"],
    "verifier": [],
    "skill_manager": ["search", "fetch", "catalog", "sections", "read_section", "lookup_rules", "dashboard_query"],
}

# elements.json apis.*.llm_visible_params: Manually copied LLM-visible arguments, checked by T-LLM-01. All others are code-injected.
LLM_VISIBLE_PARAMS: dict[str, list[str]] = {
    "search": ["query", "k", "filters"],
    "fetch": ["chunk_id", "span"],
    "catalog": ["cursor", "limit"],
    "sections": ["document_id", "cursor", "limit"],
    "read_section": ["unit_id", "cursor"],
    "lookup_rules": ["control_id", "filters"],
    "execute": ["commands", "purpose"],
    "dashboard_query": ["kind", "filter"],
}


@dataclass
class ToolDef:
    """LLM-01: One LLM-visible tool definition. parameters is an object JSON Schema without injected arguments."""
    name: str
    description: str
    parameters: dict
    server: str
    server_tool: str


def to_llm_tool(llm_name: str, mcp_tool) -> ToolDef:
    """LLM-01: Convert an MCP Tool(name, description, inputSchema) to an LLM definition, removing arguments outside LLM_VISIBLE_PARAMS from properties/required."""
    server, server_tool = LLM_TOOLS[llm_name]
    schema = copy.deepcopy(getattr(mcp_tool, "inputSchema", None) or {})
    visible = LLM_VISIBLE_PARAMS[llm_name]
    original_props = schema.get("properties") or {}
    missing = set(visible) - set(original_props)
    if missing:
        raise ValueError(f"MCP tool {llm_name!r} omits LLM-visible arguments: {sorted(missing)}")
    hidden_required = set(schema.get("required") or []) - set(visible)
    missing_injection = hidden_required - set(INJECTED_BY_TOOL[llm_name])
    if missing_injection:
        raise ValueError(f"MCP tool {llm_name!r} has required arguments without injection: {sorted(missing_injection)}")
    props = {k: v for k, v in original_props.items() if k in visible}
    required = [k for k in (schema.get("required") or []) if k in visible]
    if llm_name in ("search", "lookup_rules"):
        required = [key for key in required if key != "filters"]
        props["filters"] = {"type": ["object", "null"], "additionalProperties": False,
                            "properties": {key: {"type": "string"} for key in ("document_id", "source", "document_type", "product", "product_version")},
                            "description": "Exact AND filters from catalog metadata; null searches across documents."}
    if llm_name == "dashboard_query":
        from tools_srv.dashboard_manager.manager import FILTER_KEYS, RECORD_KINDS
        props["kind"] = {"type": "string", "enum": [k for k in RECORD_KINDS if k != "agent_call"]}
        props["filter"] = {
            "type": ["object", "null"], "additionalProperties": False,
            "properties": {k: {"type": ["string", "null"]} for k in FILTER_KEYS},
            "description": "AND filters. Use record_id for one record or job_id for an execution. Empty object returns all records within the injected scope. No projection or job_kind filter.",
        }
    if llm_name == "execute":
        props["purpose"] = {"type": "string", "enum": ["probe"]}
        props["commands"] = {"type": "array", "minItems": 1, "items": {
            "type": "object", "additionalProperties": False, "required": ["idx", "text"],
            "properties": {"idx": {"type": "integer", "description": "Unique within this commands array; use a different integer for each command."},
                           "text": {"type": "string", "minLength": 1}}}}
        required = ["commands", "purpose"]
    params = {"type": "object", "additionalProperties": False, "properties": props, "required": required}
    jsonschema.Draft202012Validator.check_schema(params)
    leaked = [k for k in props if k in INJECTED_PARAMS or k in INJECTED_BY_TOOL[llm_name]]
    if leaked:
        raise ValueError(f"injected params must not be LLM-visible: {leaked}")
    return ToolDef(
        name=llm_name,
        description=getattr(mcp_tool, "description", None) or "",
        parameters=params,
        server=server,
        server_tool=server_tool,
    )


def llm_tools_for(component: str, mcp_tools: Mapping[str, Iterable]) -> list[ToolDef]:
    """LLM-01, GEN-04/VER-01/HM-02: Tools exposed to a component. mcp_tools maps server names to list_tools() results."""
    by_server = {srv: {t.name: t for t in tools} for srv, tools in mcp_tools.items()}
    out = []
    for llm_name in LLM_TOOLS_BY_COMPONENT[component]:
        server, server_tool = LLM_TOOLS[llm_name]
        try:
            mcp_tool = by_server[server][server_tool]
        except KeyError:
            raise KeyError(f"MCP server {server!r} does not list tool {server_tool!r} (needed for LLM tool {llm_name!r})") from None
        out.append(to_llm_tool(llm_name, mcp_tool))
    return out


def validate_llm_tool_arguments(tool: ToolDef, args: Mapping) -> None:
    """LLM-01: Check the offered schema and cross-item command identity before dispatch."""
    jsonschema.validate(args, tool.parameters)
    if tool.name == "execute":
        commands = args["commands"]
        if any(type(command["idx"]) is not int or not command["text"].strip() for command in commands):
            raise ValueError("each command must contain integer idx and nonempty text")
        indices = [command["idx"] for command in commands]
        if len(indices) != len(set(indices)):
            raise ValueError("commands[*].idx values must be unique within this execute call")


def generator_stage_tools(tools: Iterable[ToolDef], stage: str) -> list[ToolDef]:
    """GEN-02: Permit exploratory target calls while drafting or adjusting; mandatory Check/Fix calls are code-issued."""
    return [copy.deepcopy(tool) for tool in tools if tool.name != "execute" or stage in ("planning", "generating_syntax", "adjusting_syntax", "adjusting")]


@dataclass
class CallContext:
    """GEN-02: Code-owned rule, stage, candidate, versions, and real Executor responses."""
    component: str
    rule: str | None
    versions: dict
    target_state: list = field(default_factory=list)
    stage: str | None = None
    candidate: str | None = None
    executions: dict = field(default_factory=dict)


def job_versions(ctx: CallContext) -> dict:
    """GLB-09: Return the pinned versions attached to an execution record."""
    return dict(ctx.versions)


def inject(llm_name: str, args: Mapping, ctx: CallContext) -> dict:
    """GEN-02, LLM-01: Inject code-owned arguments, overriding LLM values. Drop unknown arguments other than injected ones."""
    visible = LLM_VISIBLE_PARAMS[llm_name]
    out = {k: v for k, v in dict(args or {}).items() if k in visible}
    if llm_name in ("search", "fetch", "catalog", "sections", "read_section", "lookup_rules"):
        out.update(version=ctx.versions["search"], rule=ctx.rule, component=ctx.component, stage=ctx.stage)
    elif llm_name == "execute":
        out.update(rule=ctx.rule, candidate=ctx.candidate, versions=job_versions(ctx), component=ctx.component)
    elif llm_name == "dashboard_query":
        # DM-02/DM-05: Code injects scope = {component, rule|null}; Dashboard Manager enforces filtering.
        out.update(scope={"component": ctx.component, "rule": ctx.rule})
    else:
        raise KeyError(llm_name)
    return out


def unwrap_result(result):
    """LLM-01: Unwrap MCP CallToolResult: prefer structuredContent (unwrap conventional {"result": ...}), else parse the first text as JSON or retain raw text. Values pass through."""
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        if isinstance(structured, dict) and set(structured) == {"result"}:
            return structured["result"]
        return structured
    content = getattr(result, "content", None)
    if content is None:
        return result
    for block in content:
        text = getattr(block, "text", None)
        if text is not None:
            try:
                return json.loads(text)
            except ValueError:
                return text
    return None


class ToolRelay:
    """LLM-01, GEN-02: Relay LLM tool calls to MCP. servers maps server names to ClientSession or objects with call_tool(name, arguments)."""

    def __init__(self, servers: Mapping[str, object], tools: Iterable[ToolDef], *, compact_execute_result: bool = False):
        """LLM-01: Relay only tools exposed to this session; other names return an error."""
        self.servers = dict(servers)
        self.tools = {t.name: t for t in tools}
        self.compact_execute_result = compact_execute_result

    async def call(self, name: str, args: Mapping, ctx: CallContext):
        """GEN-02: Inject arguments, call the server, and return its value. Unexposed tools return errors without a call."""
        tool = self.tools.get(name)
        if tool is None:
            return {"error": "unknown_tool", "tool": name}
        arguments = inject(name, args, ctx)
        log.info("CALL:%s.%s", tool.server, tool.server_tool)
        try:
            result = await self.servers[tool.server].call_tool(tool.server_tool, arguments)
        except (asyncio.CancelledError, InfraError):
            raise
        except Exception as exc:  # noqa: BLE001 — GLB-12(b): Transport failures are infrastructure errors.
            raise McpConnectionError(tool.server, f"{tool.server}.{tool.server_tool}: {type(exc).__name__}: {exc}") from exc
        value = unwrap_result(result)
        if getattr(result, "isError", False):
            if is_invalid_argument(str(value)):  # GLB-12(c): Return rejected LLM-argument messages to the LLM.
                return {"error": "invalid_argument", "detail": str(value),
                        "expected_schema": tool.parameters}
            raise ToolServerError(tool.server, f"{tool.server}.{tool.server_tool} returned an error", str(value))
        if name == "execute" and isinstance(value, dict) and value.get("job_status") == "done":
            ctx.executions[value["job_id"]] = {"arguments": arguments, "result": value}
        if self.compact_execute_result and name == "execute" and isinstance(value, dict):
            # The assistant's tool call already contains these exact commands.
            # Keep the full result in ctx.executions and the Dashboard record.
            model_result = copy.deepcopy(value)
            for step in model_result.get("steps") or []:
                commands = step.get("commands")
                if (step.get("name") == arguments["purpose"] and isinstance(commands, list)
                        and all(isinstance(item, dict) and set(item) <= {"idx", "text", "purpose"}
                                and item.get("purpose", arguments["purpose"]) == arguments["purpose"]
                                for item in commands)
                        and [{key: item.get(key) for key in ("idx", "text")}
                             for item in commands] == arguments["commands"]):
                    reference = {"commands_ref": "tool_call.arguments.commands"}
                    original = {"commands": commands}
                    if len(json.dumps(original, separators=(",", ":"))) > len(json.dumps(reference, separators=(",", ":"))):
                        step.pop("commands")
                        step.update(reference)
            return model_result
        return value
