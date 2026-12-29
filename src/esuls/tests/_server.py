"""A local HTTP server for the request tests, that remembers what it was asked."""
import asyncio
import datetime
import ssl
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from urllib.parse import parse_qs, urlsplit

DROP = 0  # the server closes the connection without answering; with HTTP/2 it resets that request only
DRIP = -1  # it answers 200, and sends the body a byte at a time, without end


@lru_cache
def _own_certificate(protocol: str) -> ssl.SSLContext:
    """A certificate that nobody signed, for a server that speaks `protocol`."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    pem = (certificate.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.NamedTemporaryFile() as file:
        file.write(pem)
        file.flush()
        context.load_cert_chain(file.name)
    context.set_alpn_protocols([protocol])
    return context


@dataclass
class Request:
    method: str
    target: str               # path and query, as they arrived
    headers: dict[str, str]


@dataclass
class Server:
    """Answers with the statuses in `answers`, one per request, the last one
    for ever; or with what `reply` returns: status, header lines, body. A `wait`
    in the query of a request is how many seconds its answer takes."""

    answers: list[int] = field(default_factory=lambda: [200])
    body: bytes = b"{}"
    reply: Callable[[Request], tuple[int, list[str], bytes]] | None = None
    hold: asyncio.Event | asyncio.Barrier | None = None  # the requests that arrive are answered after its `wait()`
    handshake: float = 0      # seconds before that of TLS begins
    hangs_up: float | None = None  # seconds after an answer it closes the connection, that it had not said
    requests: list[Request] = field(default_factory=list)
    url: str = ""
    connections: int = 0      # open now
    accepted: int = 0         # opened so far
    protocol = "http/1.1"
    _listeners: list = field(default_factory=list)

    @property
    def seen(self) -> list[str]:
        return [r.method for r in self.requests]

    async def listen(self, tls: bool = False) -> str:
        """Listen on one more port, for a client one more domain; its URL."""
        certificate = _own_certificate(self.protocol) if tls else None

        async def slow_handshake(reader, writer) -> None:
            await asyncio.sleep(self.handshake)
            await writer.start_tls(certificate)
            await self._handle(reader, writer)

        slow = tls and self.handshake
        listener = await asyncio.start_server(
            slow_handshake if slow else self._handle, "127.0.0.1", 0, backlog=1024, ssl=None if slow else certificate)
        self._listeners.append(listener)
        return f"http{'s' if tls else ''}://127.0.0.1:{listener.sockets[0].getsockname()[1]}/"

    def close(self) -> None:
        for listener in self._listeners:
            listener.close()

    async def _wait(self, request: Request) -> None:
        if self.hold is not None:
            await self.hold.wait()
        for seconds in parse_qs(urlsplit(request.target).query).get("wait", []):
            await asyncio.sleep(float(seconds))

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
                headers: dict[str, str] = {}
                for name, value in (line.split(": ", 1) for line in lines if line):
                    name = name.lower()
                    headers[name] = f"{headers[name]}, {value}" if name in headers else value
                await reader.readexactly(int(headers.get("content-length", 0)))
                self.requests.append(request := Request(method, target, headers))
                await self._wait(request)
                status, extra, body = self._answer(request)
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
                if self.hangs_up is not None:
                    await asyncio.sleep(self.hangs_up)
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.connections -= 1
            writer.close()


@dataclass
class Http2Server(Server):
    """The same in HTTP/2, with TLS: a connection carries many requests at once,
    `streams` at most."""

    streams: int = 100
    protocol = "h2"

    async def _handle(self, reader, writer) -> None:
        from h2.config import H2Configuration
        from h2.connection import H2Connection
        from h2.events import RequestReceived
        from h2.settings import SettingCodes, Settings

        async def answer(stream: int, request: Request) -> None:
            await self._wait(request)
            status, extra, body = self._answer(request)
            if status == DROP:
                http2.reset_stream(stream)
                writer.write(http2.data_to_send())
                return
            http2.send_headers(stream, [(":status", str(status)), *(line.lower().split(": ", 1) for line in extra)])
            http2.send_data(stream, body, end_stream=True)
            writer.write(http2.data_to_send())

        http2 = H2Connection(H2Configuration(client_side=False, header_encoding="latin1"))
        http2.local_settings = Settings(
            client=False, initial_values={SettingCodes.MAX_CONCURRENT_STREAMS: self.streams})
        http2.initiate_connection()
        self.connections += 1
        self.accepted += 1
        answers = []
        try:
            writer.write(http2.data_to_send())
            while data := await reader.read(65536):
                for event in http2.receive_data(data):
                    if isinstance(event, RequestReceived):
                        headers = dict(event.headers)
                        self.requests.append(request := Request(headers[":method"], headers[":path"], headers))
                        answers.append(asyncio.create_task(answer(event.stream_id, request)))
                writer.write(http2.data_to_send())
        except ConnectionError:
            pass
        finally:
            for task in answers:
                task.cancel()
            self.connections -= 1
            writer.close()


@dataclass
class Tunnel:
    """A proxy for https. Whatever the host, it leads to `port`; or, with a
    `failure`, to a TLS handshake that never ends, or to something not TLS."""

    port: int
    failure: str = ""         # "silent" or "not tls"
    connections: int = 0      # open now
    accepted: int = 0

    async def listen(self) -> str:
        self._listener = await asyncio.start_server(self._handle, "127.0.0.1", 0, backlog=1024)
        return f"http://127.0.0.1:{self._listener.sockets[0].getsockname()[1]}"

    def close(self) -> None:
        self._listener.close()

    async def _handle(self, reader, writer) -> None:
        async def carry(source, to) -> None:
            while data := await source.read(65536):
                to.write(data)
            to.close()

        self.connections += 1
        self.accepted += 1
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 X\r\n\r\n")
            if self.failure:
                if self.failure == "not tls":
                    await reader.read(65536)
                    writer.write(b"HTTP/1.1 400 X\r\n\r\n")
                await reader.read()
            else:
                site = await asyncio.open_connection("127.0.0.1", self.port)
                try:
                    await asyncio.gather(carry(reader, site[1]), carry(site[0], writer))
                finally:
                    site[1].close()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.connections -= 1
            writer.close()
