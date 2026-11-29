"""DM-01~05, GLB-04: Dashboard Manager MCP server. At run start, the engine launches this first via streamable-http (127.0.0.1, port from run configuration).
The engine, Search, and Executor connect as clients. --transport stdio remains available for tests and standalone use:
    python -m tools_srv.dashboard_manager.server --dir <runs/<run_id>/dashboard> --language ko|en --transport http --port <port>
    → URL http://127.0.0.1:<port>/mcp
tools/check_elements.py compares TOOL_SPECS with docs/req/elements.json apis.dashboard_manager. Implementation: manager.py."""
import argparse
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # Import app.state when running with python -m.
    sys.path.insert(0, str(ROOT))

TOOL_SPECS = {
    "write": ["kind", "payload"],
    "query": ["kind", "filter", "scope"],
    "events": ["since"],
    "ack": ["ids"],
    "export": [],
    "export_to_files": [],
}


HTTP_HOST = "127.0.0.1"


def url_for(port: int) -> str:
    """GLB-04/GUIDE section 3: Address passed to tool servers as --dashboard-url."""
    return f"http://{HTTP_HOST}:{int(port)}/mcp"


def build_server(manager, port: int = 8000):
    """DM-01~05: Expose DashboardManager as five FastMCP tools: write, query, events, ack, export (HTTP at 127.0.0.1:port)."""
    from typing import Any

    from mcp.server.fastmcp import FastMCP

    # structured_output=True: dicts remain unchanged; lists become {"result": [...]} in structuredContent (app/llm/tools.py unwrap_result convention).
    mcp = FastMCP("dashboard_manager", host=HTTP_HOST, port=int(port), log_level="WARNING")

    @mcp.tool(structured_output=True)
    def write(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """DM-01: Append a record. kind in {evidence, execution, activity, version}. Returns {record_id}."""
        return manager.write(kind, payload)

    @mcp.tool(structured_output=True)
    def query(kind: str, filter: dict[str, Any] | None = None, scope: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """DM-02/DM-05: Query records. Calling component code fills scope={component, rule|null}. Returns [record]."""
        return manager.query(kind, filter, scope)

    @mcp.tool(structured_output=True)
    def events(since: str | None = None) -> list[dict[str, Any]]:
        """DM-03: Unhandled events. Returns [{event_id, kind, record_id, ts}]."""
        return manager.events(since)

    @mcp.tool(structured_output=True)
    def ack(ids: list[str]) -> dict[str, Any]:
        """DM-03: Acknowledge events. Returns {}."""
        return manager.ack(ids)

    @mcp.tool(structured_output=True)
    def export() -> dict[str, Any]:
        """DM-04: Export. Returns {json, md}."""
        return manager.export()

    @mcp.tool(structured_output=True)
    def export_to_files() -> dict[str, Any]:
        """DM-04: Write full exports to the run output directory; return a small receipt."""
        return manager.export_to_files()

    return mcp


def main(argv=None) -> None:
    """DM-01~05, GLB-04: CLI entry: --dir, --language, --transport stdio|http, --port (for HTTP)."""
    from tools_srv.dashboard_manager.manager import DashboardManager

    p = argparse.ArgumentParser(prog="dashboard_manager")
    p.add_argument("--dir", required=True, help="runs/<run_id>/dashboard")
    p.add_argument("--language", default="ko", choices=["ko", "en"])
    p.add_argument("--transport", default="http", choices=["http", "stdio"])
    p.add_argument("--port", type=int, default=None, help="HTTP transport port (run configuration)")
    a = p.parse_args(argv)
    if a.transport == "http" and a.port is None:
        p.error("--port is required with --transport http")
    server = build_server(DashboardManager(a.dir, a.language), port=a.port or 8000)
    server.run(transport="streamable-http" if a.transport == "http" else "stdio")


if __name__ == "__main__":
    main()
