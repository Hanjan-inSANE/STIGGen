"""GLB-04, GUIDE section 3: Shared synchronous MCP client for tool servers (streamable-http, 127.0.0.1). Used for server-to-server calls
(Search and Executor to Dashboard Manager). One coroutine in a background thread's event loop holds the MCP session open,
because anyio contexts must close in the task that opened them. Calls are submitted through a queue."""
import asyncio
import concurrent.futures
import threading

from app.llm.tools import unwrap_result


class McpToolError(RuntimeError):
    """GLB-04: A remote tool returned isError or the connection failed."""


class McpHttpClient:
    """GLB-04: Synchronously call tools at http://127.0.0.1:<port>/mcp via call(tool, args)."""

    server_name = "mcp"

    def __init__(self, url: str, connect_timeout_s: float = 30.0, call_timeout_s: float = 120.0):
        """GLB-04: Start the background loop and open a session. Connection failure raises McpToolError."""
        self.url = url
        self.call_timeout_s = float(call_timeout_s)
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._connect_error: BaseException | None = None
        self._queue: asyncio.Queue | None = None
        self._thread = threading.Thread(target=self._run_loop, name=f"{self.server_name}-client", daemon=True)
        self._thread.start()
        if not self._ready.wait(connect_timeout_s):
            raise McpToolError(f"could not connect to {self.server_name} at {url} within {connect_timeout_s}s")
        if self._connect_error is not None:
            raise McpToolError(f"could not connect to {self.server_name} at {url}: {self._connect_error}") from self._connect_error

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve())
        finally:
            self._loop.close()

    async def _serve(self) -> None:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        self._queue = asyncio.Queue()
        try:
            async with streamable_http_client(self.url) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    self._ready.set()
                    while True:
                        item = await self._queue.get()
                        if item is None:
                            break
                        tool, args, fut = item
                        try:
                            fut.set_result(await session.call_tool(tool, args))
                        except BaseException as exc:  # noqa: BLE001 — Forward to the caller thread.
                            fut.set_exception(exc)
        except BaseException as exc:  # noqa: BLE001 — Report connection failure to the constructor.
            if not self._ready.is_set():
                self._connect_error = exc
                self._ready.set()

    def call(self, tool: str, args: dict):
        """GLB-04: Remote tool call to value (unwrap_result convention). Tool errors raise McpToolError."""
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._loop.call_soon_threadsafe(self._queue.put_nowait, (tool, args, fut))
        result = fut.result(timeout=self.call_timeout_s)
        if getattr(result, "isError", False):
            text = " ".join(getattr(b, "text", "") for b in (result.content or []))
            raise McpToolError(f"{self.server_name}.{tool} failed: {text}")
        return unwrap_result(result)

    def close(self) -> None:
        """GLB-04: Close the session and stop the thread."""
        if self._thread.is_alive() and self._queue is not None:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
            self._thread.join(timeout=10)
