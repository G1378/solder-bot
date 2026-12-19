"""WebSocket hub with per-client send queues."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import WebSocket

log = logging.getLogger(__name__)


class Hub:
    """Fan-out of JSON events to all connected browsers."""

    def __init__(self) -> None:
        self._clients: dict[WebSocket, asyncio.Queue] = {}

    def broadcast(self, type_: str, data: Any = None) -> None:
        """Queue an event for every client (never blocks; drops clients that fall far behind)."""
        msg = json.dumps({"type": type_, "data": data if data is not None else {}}, default=str)
        for ws, q in list(self._clients.items()):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                log.warning("Dropping slow websocket client")
                self._clients.pop(ws, None)

    async def serve(self, ws: WebSocket, station: Any) -> None:
        """Handle one websocket connection until it closes."""
        await ws.accept()
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._clients[ws] = q
        await ws.send_text(json.dumps({"type": "snapshot", "data": station.snapshot()}, default=str))

        async def sender() -> None:
            while True:
                await ws.send_text(await q.get())

        send_task = asyncio.create_task(sender())
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("type") == "estop":  # lowest latency path
                    await station.estop()
                elif msg.get("type") == "ping":
                    q.put_nowait(json.dumps({"type": "pong", "data": {}}))
        except Exception:
            pass
        finally:
            send_task.cancel()
            self._clients.pop(ws, None)
