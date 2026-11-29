"""EX-03, EX-05, GUIDE section 3: Internal Executor-to-Admin HTTP client (--admin-url). POST /internal/approval waits for a COMMAND approval response;
POST /internal/notify reports connection failure (PAUSED). Admin endpoints are implemented in M10 and accept only requests from 127.0.0.1."""
import httpx


class AdminHttpClient:
    """EX-03/EX-05: HTTP implementation of Executor's injected admin interface."""

    def __init__(self, base_url: str):
        """GUIDE §3: base_url = http://127.0.0.1:<admin port>."""
        self.base_url = base_url.rstrip("/")

    async def request_command_approval(self, payload: dict) -> dict:
        """EX-03: COMMAND {run, job_id, commands[{text, purpose}], component} -> {status: APPROVED|DENIED, reason|null}. Wait for the human response without a timeout."""
        async with httpx.AsyncClient(timeout=None) as client:
            r = await client.post(f"{self.base_url}/internal/approval", json=payload)
            r.raise_for_status()
            return r.json()

    async def notify_connection_failed(self, info: dict) -> None:
        """EX-05: Report SSH connection failure during a job: {run, job_id, job_kind, rule, reason}; Admin sets the run to PAUSED."""
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(f"{self.base_url}/internal/notify", json=dict(info, run_state="PAUSED"))
            r.raise_for_status()
