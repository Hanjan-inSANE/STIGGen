"""Executor MCP server (streamable HTTP, 127.0.0.1). At run start, launched after Dashboard Manager and Search:
    STIGGEN_TARGET_SECRET=<password or key path> python -m tools_srv.executor.server --run <run_id> --port <port>
        --dashboard-url <DM URL> --admin-url http://127.0.0.1:<admin port>
        --target-host <host> --target-port <port> --target-user <user> [--command-timeout 120] [--always-approve]
Secrets (password/key path) arrive only through environment variables, never disk/logs (ADM-01). TOOL_SPECS is checked against elements.json apis.executor."""
import argparse
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # Import app.* when running with python -m.
    sys.path.insert(0, str(ROOT))

TOOL_SPECS = {
    "execute": ["commands", "purpose", "rule", "candidate", "versions", "component"],
    "apply_script": ["script", "versions"],
    "confirm_reboot": ["original_job_id", "rule", "candidate", "versions"],
    "status": [],
}
HTTP_HOST = "127.0.0.1"
SECRET_ENV = "STIGGEN_TARGET_SECRET"
SUDO_SECRET_ENV = "STIGER_SUDO_SECRET"


def build_server(executor, port: int = 8000):
    """EX-01: Expose direct execution and connectivity as MCP tools."""
    from typing import Any

    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("executor", host=HTTP_HOST, port=int(port), log_level="WARNING")

    @mcp.tool(structured_output=True)
    async def execute(commands: list[dict[str, Any]], purpose: str, rule: str,
                      candidate: str | None, versions: dict[str, Any], component: str = "generator") -> dict[str, Any]:
        """EX-11: Execute Generator commands directly; return the exact target observations."""
        try:
            return await executor.execute(commands, purpose, rule, candidate, versions, component=component)
        except Exception:
            import traceback
            traceback.print_exc(file=sys.stderr)
            raise

    @mcp.tool(structured_output=True)
    async def apply_script(script: str, versions: dict[str, Any]) -> dict[str, Any]:
        """Code-owned final batch apply; not offered to any LLM."""
        return await executor.apply_script(script, versions)

    @mcp.tool(structured_output=True)
    async def confirm_reboot(original_job_id: str, rule: str, candidate: str,
                             versions: dict[str, Any]) -> dict[str, Any]:
        """Code-only continuation after a recorded reboot and fresh target connection."""
        return await executor.confirm_reboot(original_job_id, rule, candidate, versions)

    @mcp.tool(structured_output=True)
    async def status() -> dict[str, Any]:
        """EX-05: {connected}"""
        return await executor.status()

    return mcp


def target_config_from(args, secret: str):
    """ADM-01/GUIDE section 3: Connection settings via arguments; secret via environment. An existing file path is a key path; otherwise the secret is a password."""
    from tools_srv.executor.ssh import TargetConfig

    is_key = os.path.isfile(secret)
    if args.workflow_version in ("6", "7") and not is_key:
        raise ValueError("workflow 6 requires an existing SSH private-key file")
    return TargetConfig(host=args.target_host, port=args.target_port, username=args.target_user,
                        password=None if is_key else secret, key_path=secret if is_key else None,
                        sudo_password=os.environ.get(SUDO_SECRET_ENV) if args.workflow_version in ("6", "7") else None)


def load_seam(spec: str):
    """TRACE-01 (GUIDE section 6 M11): Test seam loading 'module:attr'; implementation outside deployed code, enabled only by CLI argument."""
    import importlib

    module, _, attr = spec.partition(":")
    return getattr(importlib.import_module(module), attr)


def main(argv=None) -> None:
    """EX-01: Wire Dashboard Manager, Admin, and the SSH target, then serve streamable HTTP."""
    from tools_srv.dashboard_manager.client import DashboardClient
    from tools_srv.executor.admin_client import AdminHttpClient
    from tools_srv.executor.executor import Executor
    from tools_srv.executor.ssh import SshTarget, FreshSshTarget

    p = argparse.ArgumentParser(prog="executor")
    p.add_argument("--run", required=True)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--dashboard-url", required=True)
    p.add_argument("--admin-url", required=True)
    p.add_argument("--target-host", required=True)
    p.add_argument("--target-port", type=int, default=22)
    p.add_argument("--target-user", required=True)
    p.add_argument("--command-timeout", type=float, default=120.0, help="D8 command_timeout_s")
    p.add_argument("--workflow-version", choices=("4.1", "4.2", "5", "5.1", "6", "7"), default="4.1")
    p.add_argument("--always-approve", action="store_true")
    p.add_argument("--target-mock", default=None, help="Test seam (TRACE-01 E2E): mock target table JSON path; defaults to SSH")
    p.add_argument("--target-mock-factory", default=None, help="Test seam: module:attr creating a target object from a JSON path")
    a = p.parse_args(argv)
    if a.target_mock and not a.target_mock_factory:
        p.error("--target-mock needs --target-mock-factory")
    secret = os.environ.get(SECRET_ENV)
    if not secret:
        p.error(f"environment variable {SECRET_ENV} is required")
    dashboard = DashboardClient(a.dashboard_url)
    try:
        if a.target_mock:
            print(f"TEST SEAM: target-mock {a.target_mock} ({a.target_mock_factory})", file=sys.stderr, flush=True)
            target = load_seam(a.target_mock_factory)(a.target_mock)
        else:
            target_config = target_config_from(a, secret)
            target = FreshSshTarget(target_config) if a.workflow_version in ("6", "7") else SshTarget(target_config)
        executor = Executor(target, dashboard, AdminHttpClient(a.admin_url),
                            run_id=a.run, always_approve=a.always_approve, command_timeout_s=a.command_timeout,
                            workflow_version=a.workflow_version)
        build_server(executor, a.port).run(transport="streamable-http")
    finally:
        dashboard.close()


if __name__ == "__main__":
    main()
