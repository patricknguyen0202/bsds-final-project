"""``AsyncHostBot``: the host's socket. It claims the game and sends start, next and
end; everything it receives (lobby, progress, host_question, host_results, final)
stays in ``sock.history`` for the checks."""

from __future__ import annotations

from typing import Any

from testkit import messages as m
from testkit.transport.aio import AsyncGameSocket, Inbound


class AsyncHostBot:
    def __init__(self, ws_url: str, pin: str, host_token: str) -> None:
        self.ws_url, self.pin, self.host_token = ws_url, pin, host_token
        self.sock: AsyncGameSocket | None = None

    async def claim(self) -> Inbound:
        self.sock = await AsyncGameSocket.connect(self.ws_url, name="host")
        await self.sock.send(m.host_claim(self.pin, self.host_token))
        return await self.sock.expect("claimed")

    async def send(self, msg: dict[str, Any]) -> float:
        assert self.sock is not None, "claim first"
        return await self.sock.send(msg)

    def received(self, type_: str, q_index: int | None = None) -> list[Inbound]:
        """Messages of ``type_`` received so far (optionally for one question)."""
        assert self.sock is not None
        return [
            i
            for i in self.sock.history
            if i.type == type_ and (q_index is None or i.msg.get("qIndex") == q_index)
        ]

    async def close(self) -> None:
        if self.sock is not None:
            await self.sock.close()
