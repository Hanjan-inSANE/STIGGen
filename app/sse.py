"""ADM-07: Progress SSE: asyncio port of v1 sse.py with a queue per subscriber. Admin publishes through publish(run_id, event, data);
GET /run/<id>/events forwards stream(). Events: rule (progress), candidates (candidate counts), hm (Skill Manager status/current versions),
target (connection status), approval (approval request), run (run status)."""
import asyncio
import json

KEEPALIVE_SECONDS = 15.0


class EventBroker:
    """ADM-07: Subscriber queues per run. log holds all published events per run for reconnect rendering and tests."""

    def __init__(self):
        """ADM-07: Initialize empty subscribers and event history."""
        self._subscribers: dict = {}
        self.log: dict = {}

    def publish(self, run_id: str, event: str, data: dict) -> None:
        """ADM-07: Enqueue an event for all subscribers of the run; called on the event-loop thread."""
        item = {"event": event, "data": data}
        self.log.setdefault(run_id, []).append(item)
        for q in list(self._subscribers.get(run_id, [])):
            q.put_nowait(item)

    def subscribe(self, run_id: str) -> asyncio.Queue:
        """ADM-07: Subscribe a queue."""
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(run_id, []).append(q)
        return q

    def unsubscribe(self, run_id: str, q) -> None:
        """ADM-07: Unsubscribe."""
        subs = self._subscribers.get(run_id, [])
        if q in subs:
            subs.remove(q)

    async def stream(self, run_id: str):
        """ADM-07: SSE text stream for StreamingResponse, with keepalive comments when idle."""
        q = self.subscribe(run_id)
        try:
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=KEEPALIVE_SECONDS)
                    yield f"data: {json.dumps(item, ensure_ascii=False, default=str)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self.unsubscribe(run_id, q)
