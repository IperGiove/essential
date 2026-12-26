"""download_icon against a local server: what it reads before refusing a body."""
import io
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image

from esuls import download_icon

MB = 1024 * 1024


@contextmanager
def serving(body: bytes, *, declare=True, times=1):
    """Sends `body` `times` over; yields the URL, the requests and the bytes sent."""
    requests, sent = [], [0]
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            if declare:
                self.send_header("Content-Length", str(len(body) * times))
            self.end_headers()
            try:
                for _ in range(times):
                    self.wfile.write(body)
                    sent[0] += len(body)
            except ConnectionError:
                pass
            finally:
                done.set()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", requests, sent, done
    finally:
        srv.shutdown()
        srv.server_close()


def png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), "red").save(buf, "PNG")
    return buf.getvalue()


async def test_downloads_an_icon():
    with serving(png()) as (url, *_):
        icon = await download_icon(url + "/a.jpg")
    assert icon == {"data": png(), "size": len(png()), "mimetype": "image/png", "name": "a.png"}


@pytest.mark.parametrize("declare", [True, False], ids=["declared", "undeclared"])
async def test_stops_reading_a_body_over_the_limit(declare):
    with serving(bytes(MB), declare=declare, times=60) as (url, requests, sent, done):
        assert await download_icon(url + "/big.png") is None
        assert done.wait(10)
    assert sent[0] < 30 * MB                    # the socket buffers hold some
    assert len(requests) == 1
