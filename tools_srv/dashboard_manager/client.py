"""GLB-04, DM-01~04: Dashboard Manager HTTP client. Search and Executor connect to the streamable-http address supplied by
--dashboard-url and synchronously call write/query/events/ack/export (GUIDE section 3). They do not open Dashboard files."""
from tools_srv.mcp_http import McpHttpClient
from tools_srv.mcp_http import McpToolError as DashboardError  # noqa: F401 — Error alias caught by callers.


class DashboardClient(McpHttpClient):
    """DM-01~04: Synchronous wrapper for the five Dashboard Manager tools."""

    server_name = "dashboard_manager"

    def write(self, kind: str, payload: dict) -> dict:
        """DM-01: → {record_id}"""
        return self.call("write", {"kind": kind, "payload": payload})

    def query(self, kind: str, filter: dict | None = None, scope: dict | None = None) -> list:
        """DM-02: → [record]"""
        return self.call("query", {"kind": kind, "filter": filter, "scope": scope})

    def events(self, since: str | None = None) -> list:
        """DM-03: → [{event_id, kind, record_id, ts}]"""
        return self.call("events", {"since": since})

    def ack(self, ids: list) -> dict:
        """DM-03: → {}"""
        return self.call("ack", {"ids": list(ids)})

    def export(self) -> dict:
        """DM-04: → {json, md}"""
        return self.call("export", {})
