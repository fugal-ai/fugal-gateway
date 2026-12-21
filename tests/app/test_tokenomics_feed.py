"""``GET /v1/tokenomics/live`` in the serving process (handlers/tokenomics.py): it only
reads the file control writes, caches it for 30 s, answers 404 whenever there is nothing
valid to show, never raises, and is readable cross-origin by the site."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from fugal_gateway.config import GatewayConfig
from fugal_gateway.credits import feed as F
from fugal_gateway.handlers import tokenomics as T
from fugal_gateway.handlers.limits import RateLimiter
from tests.credits.test_feed import NO_BURN, NOW, day_record, tao

from . import world as W

PATH = "/v1/tokenomics/live"
SITE = "https://fugalai.com"


def document(**over) -> dict:
    doc = F.build_document(day_record(), tao(), NO_BURN, written_at=NOW)
    return {**doc, **over}


def write(path, doc) -> None:
    F.write_document(str(path), doc)


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
async def world(tmp_path):
    cfg = GatewayConfig(rate_limit_per_min=0, grace_s=0.3, cors_origins=(SITE,))
    w = W.build_world(tmp_path, config=cfg)
    yield w
    await w.aclose()


def feed_file(tmp_path, clock=None, wall=None) -> T.FeedFile:
    """A reader on a fixed clock: the cache's (monotonic) and the wall's, one minute after
    the test documents were written unless a test moves it."""
    return T.FeedFile(
        str(tmp_path / F.FILENAME), clock=clock or Clock(), wall=wall or Clock(NOW + 60)
    )


# ------------------------------------------------------------------ the whole app


async def test_off_the_route_answers_404_like_an_unknown_path(world):
    assert world.gw.tokenomics is None
    r = await world.get(PATH)
    unknown = await world.get("/v1/no-such-thing")
    assert r.status_code == 404 and r.json() == unknown.json()


async def test_on_it_serves_what_control_wrote_readable_by_the_site(world, tmp_path):
    world.gw.tokenomics = feed_file(tmp_path)
    write(tmp_path / F.FILENAME, document())
    r = await world.get(PATH, headers={"origin": SITE})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/json"
    assert r.headers["cache-control"] == "public, max-age=30"
    assert r.headers["access-control-allow-origin"] == SITE  # as /v1/prices
    body = r.json()
    assert body == document()
    assert set(F.FIELDS) <= set(body)
    # A page on the site may also preflight it.
    async with world.client() as c:
        pre = await c.options(
            PATH, headers={"origin": SITE, "access-control-request-method": "GET"}
        )
    assert pre.status_code == 204 and pre.headers["access-control-allow-origin"] == SITE
    # HEAD works as for every GET route
    async with world.client() as c:
        head = await c.head(PATH)
    assert head.status_code == 200


async def test_no_file_yet_is_404(world, tmp_path):
    world.gw.tokenomics = feed_file(tmp_path)
    r = await world.get(PATH)
    assert r.status_code == 404


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not json",
        b"[1, 2]",
        b'{"schema": "fugal.tokenomics.live/1"}',
        json.dumps({**document(), "pool_tao": 265.85}).encode(),
        json.dumps({**document(), "written_at_utc": "yesterday"}).encode(),
        b"{" * 100_000,  # too large: refused before parsing
    ],
)
async def test_a_malformed_file_is_404_and_never_raises(world, tmp_path, content):
    world.gw.tokenomics = feed_file(tmp_path)
    (tmp_path / F.FILENAME).write_bytes(content)
    r = await world.get(PATH)
    assert r.status_code == 404


async def test_an_unreadable_path_is_404(world, tmp_path):
    (tmp_path / F.FILENAME).mkdir()  # a directory where the file should be
    world.gw.tokenomics = feed_file(tmp_path)
    assert (await world.get(PATH)).status_code == 404


async def test_a_flood_from_one_address_is_limited_and_reads_the_file_once(world, tmp_path):
    world.gw.tokenomics = source = feed_file(tmp_path)
    world.gw.health_limiter = RateLimiter(5)
    write(tmp_path / F.FILENAME, document())
    async with world.client() as c:
        codes = [(await c.get(PATH)).status_code for _ in range(8)]
    assert codes == [200] * 5 + [429] * 3
    assert source.reads == 1


async def test_health_still_answers_when_the_feeds_limit_is_used_up(world, tmp_path):
    world.gw.tokenomics = feed_file(tmp_path)
    world.gw.health_limiter = RateLimiter(3)
    write(tmp_path / F.FILENAME, document())
    public = {"x-forwarded-for": "203.0.113.9"}  # through the proxy: the public /health
    async with world.client() as c:
        codes = [(await c.get(PATH, headers=public)).status_code for _ in range(5)]
        health = await c.get("/health", headers=public)
    assert codes == [200] * 3 + [429] * 2
    assert health.status_code == 200 and health.json()["status"] in ("ok", "degraded")


# ------------------------------------------------------------------ the file cache


def test_the_file_is_read_at_most_once_per_30_s_and_a_new_one_then_shows(tmp_path):
    clock = Clock()
    source = feed_file(tmp_path, clock)
    path = tmp_path / F.FILENAME
    assert source.body() is None  # nothing written yet
    write(path, document())
    clock.t += 29.9
    assert source.body() is None and source.reads == 1  # still the cached answer
    clock.t += 0.1
    first = source.body()
    assert json.loads(first) == document() and source.reads == 2
    write(path, document(pool_tao="1.000000000"))
    for _ in range(100):
        assert source.body() == first
    assert source.reads == 2
    clock.t += 30
    assert json.loads(source.body())["pool_tao"] == "1.000000000"


def test_a_file_control_stopped_refreshing_is_hidden_after_15_minutes(tmp_path):
    """Control is down: up to 15 minutes the last file is served with its own dates, then
    the route answers 404 rather than show old numbers as live."""
    clock, wall = Clock(), Clock(NOW)
    source = feed_file(tmp_path, clock, wall)
    write(tmp_path / F.FILENAME, document())  # written_at_utc = NOW
    wall.t = NOW + F.STALE_AFTER_S
    body = json.loads(source.body())
    assert body["written_at_utc"] == "2026-12-20T01:01:15Z"
    assert body["as_of_utc"] == "2026-12-20T00:01:15Z"
    wall.t = NOW + F.STALE_AFTER_S + 1
    assert source.body() is None  # no new file read needed: the cached one went stale
    assert source.reads == 1
    write(tmp_path / F.FILENAME, document(written_at_utc=F.utc_text(int(wall.t))))
    clock.t += 30
    assert source.body() is not None  # control is back


async def test_the_stale_file_is_404_through_the_app(world, tmp_path):
    world.gw.tokenomics = feed_file(tmp_path, wall=Clock(NOW + 15 * 60 + 1))
    write(tmp_path / F.FILENAME, document())
    assert (await world.get(PATH)).status_code == 404


def test_unknown_keys_in_the_file_are_dropped_not_passed_through(tmp_path):
    raw = {**document(), "alpha_price_usd": "0.01", "note": {"pool_micro": 5}, "x": 1}
    (tmp_path / F.FILENAME).write_bytes(json.dumps(raw).encode())
    body = json.loads(feed_file(tmp_path).body())
    assert body == document() and set(body) <= set(F.KNOWN_FIELDS)
    assert set(F.REQUIRED_FIELDS) <= set(body)


def test_a_deeply_nested_small_file_hits_the_recursion_path_and_is_404(tmp_path):
    depth = 30_000
    raw = b"[" * depth + b"]" * depth
    assert len(raw) <= F.MAX_BYTES
    with pytest.raises(RecursionError):
        json.loads(raw)  # the path the reader must survive
    (tmp_path / F.FILENAME).write_bytes(raw)
    assert feed_file(tmp_path).body() is None
    objects = b'{"a":' * 10_000 + b"1" + b"}" * 10_000
    assert len(objects) <= F.MAX_BYTES
    with pytest.raises(RecursionError):
        json.loads(objects)
    (tmp_path / F.FILENAME).write_bytes(objects)
    assert feed_file(tmp_path).body() is None


def test_a_file_that_goes_bad_turns_to_404_then_back(tmp_path):
    clock = Clock()
    source = feed_file(tmp_path, clock)
    path = tmp_path / F.FILENAME
    write(path, document())
    assert source.body() is not None
    path.write_bytes(b"{")
    clock.t += 30
    assert source.body() is None
    write(path, document())
    clock.t += 30
    assert source.body() is not None


def test_a_file_too_large_is_refused(tmp_path):
    path = tmp_path / F.FILENAME
    doc = document(padding="x" * (F.MAX_BYTES + 10))
    path.write_bytes(json.dumps(doc).encode())
    assert feed_file(tmp_path).body() is None


def test_the_reader_never_raises(tmp_path, monkeypatch):
    source = feed_file(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("unexpected")

    write(tmp_path / F.FILENAME, document())
    monkeypatch.setattr(F, "check_document", boom)
    assert source.body() is None


# ---------------------------------------------------------- no chain, no database


class Untouchable:
    """Any attribute read fails the test: the route must not reach for it."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr):
        raise AssertionError(f"the feed route touched {self._name}.{attr}")


def request(path: str = PATH) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [],
        "query_string": b"",
        "client": ("203.0.113.9", 1234),
    }
    return Request(scope)


async def test_the_route_reads_no_chain_and_no_database(tmp_path):
    write(tmp_path / F.FILENAME, document())
    gw = SimpleNamespace(
        tokenomics=feed_file(tmp_path),
        health_limiter=None,
        journal=Untouchable("journal"),
        reconciler=Untouchable("reconciler"),
        billing=Untouchable("billing"),
        credits=Untouchable("credits"),
        chain=Untouchable("chain"),
        miners=Untouchable("miners"),
    )
    for _ in range(3):
        r = await T.live(gw, request())
        assert r.status_code == 200 and json.loads(r.body) == document()


async def test_a_gateway_without_the_feed_answers_404():
    r = await T.live(SimpleNamespace(), request())
    assert r.status_code == 404


# ------------------------------------------------------------------- the switch


def test_the_serving_feed_is_built_only_when_switched_on(tmp_path):
    on = {
        "FUGAL_GATEWAY_TOKENOMICS_FEED": "1",
        "FUGAL_GATEWAY_MINERS": "1",
        "FUGAL_GATEWAY_MINERS_DIR": str(tmp_path),
    }
    source = T.feed_file_from_env(on)
    assert isinstance(source, T.FeedFile) and source.path == str(tmp_path / F.FILENAME)
    assert T.feed_file_from_env({}) is None
    assert T.feed_file_from_env({**on, "FUGAL_GATEWAY_TOKENOMICS_FEED": "0"}) is None
    assert T.feed_file_from_env({**on, "FUGAL_GATEWAY_MINERS_DIR": ""}) is None
