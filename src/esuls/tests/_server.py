"""A local HTTP server for the request tests, that remembers what it was asked."""
import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

DROP = 0  # the server closes the connection without answering
DRIP = -1  # it answers 200, and sends the body a byte at a time, without end


@dataclass
class Request:
    method: str
    target: str               # path and query, as they arrived
    headers: dict[str, str]


@dataclass
class Server:
    """Answers with the statuses in `answers`, one per request, the last one
    for ever; or with what `reply` returns: status, header lines, body."""

    answers: list[int] = field(default_factory=lambda: [200])
    body: bytes = b"{}"
    reply: Callable[[Request], tuple[int, list[str], bytes]] | None = None
    requests: list[Request] = field(default_factory=list)
    url: str = ""
    connections: int = 0      # open now
    accepted: int = 0         # opened so far
    _listeners: list = field(default_factory=list)

    @property
    def seen(self) -> list[str]:
        return [r.method for r in self.requests]

    async def listen(self) -> str:
        """Listen on one more port, for a client one more domain; its URL."""
        listener = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self._listeners.append(listener)
        return f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}/"

    def close(self) -> None:
        for listener in self._listeners:
            listener.close()

    def _answer(self, request: Request) -> tuple[int, list[str], bytes]:
        if self.reply is not None:
            return self.reply(request)
        status = self.answers[min(len(self.requests), len(self.answers)) - 1]
        return status, ["Location: /elsewhere"] if 300 <= status < 400 else [], self.body

    async def _handle(self, reader, writer) -> None:
        self.connections += 1
        self.accepted += 1
        try:
            while True:
                first, *lines = (await reader.readuntil(b"\r\n\r\n")).decode("latin1").split("\r\n")
                method, target, _ = first.split(" ")
                headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines if line)}
                await reader.readexactly(int(headers.get("content-length", 0)))
                self.requests.append(Request(method, target, headers))
                status, extra, body = self._answer(self.requests[-1])
                if status == DROP:
                    break
                if status == DRIP:
                    writer.write(b"HTTP/1.1 200 X\r\nContent-Length: 1000000\r\n\r\n")
                    while not writer.is_closing():
                        writer.write(b"x")
                        await writer.drain()
                        await asyncio.sleep(0.02)
                writer.write("\r\n".join([f"HTTP/1.1 {status} X", *extra, f"Content-Length: {len(body)}",
                                          "", ""]).encode("latin1") + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.connections -= 1
            writer.close()
