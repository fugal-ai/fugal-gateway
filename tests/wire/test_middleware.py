"""read_json and the CORS / Host middleware, driven through a tiny ASGI app (no suppliers)."""

import asyncio
import json

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from fugal_gateway.wire.errors import error_response
from fugal_gateway.wire.middleware import MAX_BODY, browser_defences, host_name, read_json
from tests.shape import assert_same_shape, load_fixture

ERR = load_fixture("error")


async def echo(request: Request):
    body, err = await read_json(request, max_bytes=1000)
    if err is not None:
        return err
    return JSONResponse({"keys": sorted(body)})


async def health(request: Request):
    return JSONResponse({"ok": True})


INNER = Starlette(
    routes=[Route("/echo", echo, methods=["POST"]), Route("/health", health, methods=["GET"])]
)


def client(**opts):
    app = browser_defences(INNER, **opts)
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))


# ---- read_json ------------------------------------------------------------------


def test_read_json_ok():
    r = client().post("/echo", json={"b": 1, "a": 2})
    assert r.status_code == 200 and r.json() == {"keys": ["a", "b"]}


def test_read_json_oversized_by_content_length_is_400_in_the_error_shape():
    r = client().post("/echo", content=b'{"q": "' + b"x" * 1000 + b'"}')
    assert r.status_code == 400
    assert r.json()["error"]["message"] == "empty or oversized request body"
    assert_same_shape(r.json(), ERR)


def test_read_json_at_exactly_the_limit_is_accepted():
    pad = 1000 - len(b'{"q": ""}')
    r = client().post("/echo", content=b'{"q": "' + b"x" * pad + b'"}')
    assert r.status_code == 200


def test_read_json_oversized_with_no_content_length_is_still_refused():
    def chunks():
        yield b'{"q": "'
        yield b"x" * 600
        yield b"x" * 600
        yield b'"}'

    r = client().post("/echo", content=chunks())  # chunked: no Content-Length
    assert r.status_code == 400
    assert r.json()["error"]["message"] == "empty or oversized request body"


def test_read_json_chunked_within_the_limit_is_accepted():
    def chunks():
        yield b'{"a": '
        yield b"1}"

    assert client().post("/echo", content=chunks()).status_code == 200


def test_read_json_empty_body_is_400():
    r = client().post("/echo", content=b"")
    assert r.status_code == 400
    assert r.json()["error"]["message"] == "empty or oversized request body"


def test_read_json_bad_content_length_is_400():
    r = client().post("/echo", content=b"{}", headers={"content-length": "abc"})
    assert r.status_code in (400,)  # the server may also reject it before the app sees it


def test_read_json_not_json_is_400():
    r = client().post("/echo", content=b"{not json", headers={"content-type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["message"] == "body must be valid JSON"


def test_read_json_invalid_utf8_is_400_not_500():
    r = client().post("/echo", content=b'{"a": "\xff\xfe"}')
    assert r.status_code == 400 and r.json()["error"]["message"] == "body must be valid JSON"


@pytest.mark.parametrize("body", [b"[1, 2]", b'"text"', b"42", b"null"])
def test_read_json_non_object_is_400(body):
    r = client().post("/echo", content=body)
    assert r.status_code == 400 and r.json()["error"]["message"] == "body must be a JSON object"


def test_default_limit_is_one_megabyte():
    assert MAX_BODY == 1024 * 1024


# ---- CORS -----------------------------------------------------------------------


def test_no_cors_header_unless_an_origin_is_allowed():
    r = client().get("/health", headers={"origin": "https://evil.example"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


def test_preflight_from_an_unlisted_origin_is_refused():
    r = client().options("/echo", headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    assert_same_shape(r.json(), ERR)


def test_allowed_origin_is_honoured_and_preflight_lists_both_key_headers():
    c = client(cors_origins=["https://good.example"])
    r = c.get("/health", headers={"origin": "https://good.example"})
    assert r.headers["access-control-allow-origin"] == "https://good.example"
    assert r.headers["vary"] == "Origin"
    r = c.options("/echo", headers={"origin": "https://good.example"})
    assert r.status_code == 204
    assert "x-api-key" in r.headers["access-control-allow-headers"]
    assert "anthropic-version" in r.headers["access-control-allow-headers"]
    r = c.get("/health", headers={"origin": "https://other.example"})
    assert "access-control-allow-origin" not in r.headers


def test_wildcard_origin():
    r = client(cors_origins=["*"]).get("/health", headers={"origin": "https://any.example"})
    assert r.headers["access-control-allow-origin"] == "*"


def test_same_origin_request_has_no_cors_headers_and_options_without_origin_is_204():
    c = client(cors_origins=["https://good.example"])
    assert "access-control-allow-origin" not in c.get("/health").headers
    assert c.options("/echo").status_code == 204


# ---- Host -----------------------------------------------------------------------


def test_rebound_host_is_refused_on_a_loopback_bind():
    c = client(loopback_bind=True)
    r = c.get("/health", headers={"host": "evil.example"})
    assert r.status_code == 403
    assert_same_shape(r.json(), ERR)
    for ok in ("localhost", "127.0.0.1:8090", "[::1]:8090", "LOCALHOST:8090"):
        assert c.get("/health", headers={"host": ok}).status_code == 200, ok


def test_allow_hosts_extends_the_list():
    c = client(loopback_bind=True, allow_hosts=["Fugal.Local"])
    assert c.get("/health", headers={"host": "fugal.local:8090"}).status_code == 200


def test_host_check_is_off_for_a_public_bind():
    c = client(loopback_bind=False)
    assert c.get("/health", headers={"host": "anything.example"}).status_code == 200


def test_non_http_scopes_pass_through():
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["type"])

    app = browser_defences(inner, loopback_bind=True)

    import asyncio

    asyncio.run(app({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"]


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        ("Localhost:80", "localhost"),
        ("[::1]:8090", "::1"),
        ("[::1]", "::1"),
        ("::1", "::1"),
        ("example.com", "example.com"),
        ("", ""),
    ],
)
def test_host_name(raw, name):
    req = Request(
        {"type": "http", "headers": [(b"host", raw.encode())], "method": "GET", "path": "/"}
    )
    assert host_name(req) == name


def test_error_response_helper_is_json_with_the_envelope():
    r = error_response(403, "no", "permission_error")
    assert json.loads(r.body) == {"error": {"message": "no", "type": "permission_error"}}


# ---- browser clients: hotkey-signed requests, the supply headers, readable answers ----


def test_preflight_allows_the_btauth_and_supply_headers():
    """A page on an allowed origin may send a hotkey-signed request and choose its
    supply. The names are the ones the handlers read, so a rename there fails here."""
    from fugal_gateway.auth import btauth
    from fugal_gateway.handlers import ask
    from fugal_gateway.wire import middleware

    c = client(cors_origins=["https://good.example"])
    asked = ", ".join(h.lower() for h in (*btauth._HEADERS, ask.H_SUPPLY, ask.H_PROVIDERS))
    r = c.options(
        "/echo",
        headers={
            "origin": "https://good.example",
            "access-control-request-method": "POST",
            "access-control-request-headers": asked + ", content-type",
        },
    )
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == "https://good.example"
    assert "POST" in r.headers["access-control-allow-methods"]
    allowed = {h.strip().lower() for h in r.headers["access-control-allow-headers"].split(",")}
    assert {h.lower() for h in btauth._HEADERS} <= allowed
    assert len(btauth._HEADERS) == 6 and set(btauth._HEADERS) == set(middleware.BTAUTH_HEADERS)
    assert {ask.H_SUPPLY, ask.H_PROVIDERS} <= allowed
    # What was allowed before still is.
    assert {"authorization", "content-type", "x-api-key", "anthropic-version"} <= allowed
    # A preflight is not an answer: it exposes nothing and carries no body.
    assert "access-control-expose-headers" not in r.headers and r.content == b""


def test_a_preflight_with_those_headers_from_an_unlisted_origin_is_still_refused():
    c = client(cors_origins=["https://good.example"])
    r = c.options(
        "/echo",
        headers={
            "origin": "https://evil.example",
            "access-control-request-method": "POST",
            "access-control-request-headers": "x-bittensor-signature, x-fugal-supply",
        },
    )
    assert r.status_code == 403
    assert "access-control-allow-headers" not in r.headers


def test_answers_to_an_allowed_origin_expose_the_gateways_response_headers():
    from fugal_gateway.handlers import answer, wallet

    for origins, origin in ((["https://good.example"], "https://good.example"), (["*"], "x.test")):
        r = client(cors_origins=origins).get("/health", headers={"origin": origin})
        exposed = {h.strip().lower() for h in r.headers["access-control-expose-headers"].split(",")}
        assert exposed == {
            answer.H_COST,
            answer.H_CHARGE,
            answer.H_HELD,
            answer.H_MODEL_FALLBACK,
            wallet.H_ERROR_CODE,
            answer.H_REQUEST_ID,
            "retry-after",
        }
        assert exposed == {
            "x-fugal-cost-usd",
            "x-fugal-charge-usd",
            "x-fugal-held-usd",
            "x-fugal-model-fallback",
            "x-fugal-error-code",
            "x-request-id",
            "retry-after",  # not CORS-safelisted: unreadable cross-origin without this
        }
    # An error answer too: that is where X-Fugal-Error-Code is.
    c = client(cors_origins=["https://good.example"])
    r = c.post("/echo", content=b"", headers={"origin": "https://good.example"})
    assert r.status_code == 400
    assert "x-fugal-error-code" in r.headers["access-control-expose-headers"].lower()


def test_nothing_is_exposed_without_an_allowed_origin():
    c = client(cors_origins=["https://good.example"])
    for headers in ({}, {"origin": "https://evil.example"}):
        r = c.get("/health", headers=headers)
        assert "access-control-expose-headers" not in r.headers
        assert "access-control-allow-origin" not in r.headers
    assert "access-control-expose-headers" not in client().get("/health").headers


# ---- a body that never arrives (review 7, finding 1) ----------------------------


def _stalled_request(content_length: int = 200) -> Request:
    """Headers and a Content-Length, then no body and no hang-up."""

    async def receive():
        await asyncio.Event().wait()  # never

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/x",
        "headers": [(b"content-length", str(content_length).encode())],
        "query_string": b"",
    }
    return Request(scope, receive)


async def test_every_body_reader_gives_up_on_a_body_that_never_arrives(monkeypatch):
    """read_json (every answer, /v1/route, the credit links), the btauth raw body and the
    registry's reader: each ends at the deadline (408) instead of waiting for ever."""
    from fugal_gateway.handlers.wallet import CallerRefused, raw_body
    from fugal_gateway.registry.api import RegistryError
    from fugal_gateway.registry.api import _read_json as registry_read_json
    from fugal_gateway.wire import middleware

    monkeypatch.setattr(middleware, "DEFAULT_BODY_READ_S", 0.2)
    loop = asyncio.get_running_loop()

    t0 = loop.time()
    body, err = await asyncio.wait_for(read_json(_stalled_request()), 5)
    assert body is None and err is not None and err.status_code == 408
    doc = json.loads(err.body)
    assert doc["error"]["code"] == "body_timeout"
    assert err.headers["x-fugal-error-code"] == "body_timeout"
    assert err.headers["connection"] == "close"  # the unread body is never a next request
    assert_same_shape(doc, load_fixture("error_body_timeout"))
    assert loop.time() - t0 < 2

    with pytest.raises(CallerRefused) as refused:
        await asyncio.wait_for(raw_body(_stalled_request()), 5)
    assert refused.value.status == 408 and refused.value.code == "body_timeout"
    assert refused.value.headers["connection"] == "close"

    with pytest.raises(RegistryError) as reg:
        await asyncio.wait_for(registry_read_json(_stalled_request(), 1000), 5)
    assert reg.value.status == 408 and reg.value.headers["connection"] == "close"


@pytest.mark.parametrize("http", ["h11", "httptools"])
async def test_after_a_408_the_rest_of_the_body_is_never_read_as_a_next_request(monkeypatch, http):
    """A real uvicorn, both HTTP parsers (run under uvloop too). The client sends part of a
    body, gets the 408, then sends bytes that look like a second request. The 408 carries
    ``Connection: close``: the server closes the connection and never serves them."""
    import uvicorn

    from fugal_gateway.wire import middleware

    monkeypatch.setattr(middleware, "DEFAULT_BODY_READ_S", 0.3)
    seen: list[str] = []

    async def second(request: Request):
        seen.append(request.url.path)
        return JSONResponse({"second": True})

    app = Starlette(
        routes=[Route("/echo", echo, methods=["POST"]), Route("/second", second, methods=["GET"])]
    )
    srv = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", http=http)
    )
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.01)
    port = srv.servers[0].sockets[0].getsockname()[1]
    smuggled = b"GET /second HTTP/1.1\r\nHost: localhost\r\n\r\n"
    head = b'{"a": '
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"POST /echo HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
            b"Content-Length: " + str(len(head) + len(smuggled)).encode() + b"\r\n\r\n" + head
        )
        await writer.drain()
        first = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        assert first.startswith(b"HTTP/1.1 408"), first
        assert b"connection: close" in first.lower()
        try:
            writer.write(smuggled)  # the "rest of the body", shaped as a request
            await writer.drain()
        except ConnectionError:
            pass
        rest = b""
        while True:  # read to EOF: the server must close the connection
            try:
                part = await asyncio.wait_for(reader.read(65536), 3)
            except ConnectionError:
                break
            if not part:
                break
            rest += part
        assert b"HTTP/1.1" not in rest, rest  # no second response on this connection
        assert seen == []
        writer.close()
    finally:
        srv.should_exit = True
        srv.force_exit = True
        await task
