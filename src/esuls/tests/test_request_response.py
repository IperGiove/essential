"""
The `Response`: what a large body costs, and that it does what it did when all
of it was ready at once.
"""
import codecs
import copy
import dataclasses
import json
import pickle
import tracemalloc

import pytest

from esuls.request_cli import AsyncRequest, Response, make_request, make_request_cffi

both = pytest.mark.parametrize("client", [make_request, make_request_cffi])


@pytest.fixture
def decoded():
    """The bodies decoded with the charset "counted", that is utf-8."""
    bodies = []

    def decode(body, errors="strict"):
        bodies.append(bytes(body))
        return codecs.utf_8_decode(body, errors, True)

    def find(name):
        return codecs.CodecInfo(codecs.utf_8_encode, decode, name="counted") if name == "counted" else None

    codecs.register(find)
    yield bodies
    codecs.unregister(find)


@both
async def test_the_text_is_made_when_it_is_read(client, server, decoded):
    """An image or a PDF is not text: to make it stopped the event loop."""
    server.reply = lambda request: (200, ["Content-Type: application/pdf; charset=counted"], b"caff\xc3\xa8")
    response = await client(server.url)
    assert response.content == b"caff\xc3\xa8" and decoded == []
    assert [response.text, response.text] == ["caff\u00e8"] * 2
    assert decoded == [b"caff\xc3\xa8"]


async def test_the_memory_for_a_body(server):
    """That of the body: it was three times as much. One more is of the server,
    that is in this process."""
    server.body = b"x" * 20_000_000
    await make_request(server.url)
    tracemalloc.start()
    try:
        response = await make_request(server.url)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(response.content) == 20_000_000
    assert peak < 2.6 * 20_000_000


@both
@pytest.mark.parametrize("use", [
    lambda response, same: response == same and same == response,
    lambda response, same: repr(response) == repr(same),
    lambda response, same: dataclasses.asdict(response) == dataclasses.asdict(same),
    lambda response, same: dataclasses.replace(response, status_code=201) == dataclasses.replace(same, status_code=201),
    lambda response, same: dataclasses.replace(response, text="other").text == "other",
    lambda response, same: pickle.loads(pickle.dumps(response)) == same,
    lambda response, same: copy.copy(response) == same and copy.deepcopy(response) == same,
    lambda response, same: hasattr(response, "text") and not hasattr(response, "txt"),
], ids=["equal", "repr", "asdict", "replace", "replace the text", "pickle", "copy", "attributes"])
async def test_a_response_whose_text_was_not_read(client, server, use):
    """Any use that comes before it."""
    server.reply = lambda request: (200, ["Content-Type: text/html; charset=latin1"], b"caff\xe8")
    response = await client(server.url)
    assert use(response, Response(200, response.headers, b"caff\xe8", "caff\u00e8", server.url))


@both
async def test_a_response_cannot_be_changed(client, server):
    response = await client(server.url)
    for _ in range(2):  # before the text is read, and after
        with pytest.raises(dataclasses.FrozenInstanceError):
            response.text = "other"
        assert response.text == "{}"


@pytest.mark.parametrize("who", ["make_request", "AsyncRequest"])
async def test_the_json_that_was_checked_is_not_parsed_again(server, monkeypatch, who):
    """By the first `json()`. The others give a new one each, as it can be changed."""
    loads, parsed = json.loads, []
    monkeypatch.setattr(json, "loads", lambda text, **options: parsed.append(text) or loads(text, **options))
    server.body = b'{"items": [1, 2]}'
    async with AsyncRequest() as session:
        response = await (session.request if who == "AsyncRequest" else make_request)(
            server.url, json_response=True, json_response_check="items")
    first = response.json()
    assert first == {"items": [1, 2]} and len(parsed) == 1
    first["items"].clear()
    second = response.json()
    second["items"].clear()
    assert response.json() == {"items": [1, 2]}
