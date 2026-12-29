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


def png(format="PNG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), "red").save(buf, format)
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


@pytest.mark.parametrize("path, filename, name", [
    ("/..%2F..%2Fetc%2Fcron.d%2Fjob.png", None, "job.png"),
    ("/a.png", "../../etc/cron.d/job.png", "job.png"),
    ("/a.png", "/abs/", "abs.png"),
    ("/..%5C..%5Cjob.png", None, "job.png"),
    ("/a%00b%0A%7F%C2%85.png", None, "ab.png"),
    ("/a.png", "a\udce9.png", "a.png"),
    ("/My%20logo%20%C3%A0.v2.png", None, "My logo \u00e0.v2.png"),
    ("/", None, "icon.png"),
])
async def test_the_name_is_one_file_name(path, filename, name):
    with serving(png()) as (url, *_):
        assert (await download_icon(url + path, filename))["name"] == name


@pytest.mark.parametrize("filename, name", [
    ("a.bmp", "a.bmp"), ("a", "a"), ("..", "icon"), (".", "icon"), ("/", "icon"), ("\0", "icon"),
])
async def test_the_name_of_a_type_without_an_extension_of_ours(filename, name):
    with serving(png("BMP")) as (url, *_):
        assert (await download_icon(url + "/x", filename))["name"] == name


@pytest.mark.parametrize("format, extension", [("PNG", ".png"), ("BMP", ".bmp")])
@pytest.mark.parametrize("letter", ["a", "\u00e0", "\u6f22", "\U0001f600"])
async def test_a_long_name_can_be_saved(tmp_path, format, extension, letter):
    with serving(png(format)) as (url, *_):
        name = (await download_icon(url + "/x", letter * 300 + extension))["name"]
    (tmp_path / name).write_bytes(b"")
    assert name.strip(letter) == extension
    assert 255 - 4 < len(name.encode()) <= 255
