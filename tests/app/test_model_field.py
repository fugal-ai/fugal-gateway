"""What the ``model`` field means (docs/WEB_CONTRACT.md, "Model field in"), in both wire
shapes:

1. ``fugal/auto``: the router picks. The pre-rename ids ``openfugu/auto`` and ``fugu2``
   were retired before launch (2026-12-04): a 404 ``model_not_found`` naming ``fugal/auto``.
2. missing or empty: the router picks.
3. an id in the catalog: that model.
4. any other id: a 404 ``model_not_found`` (the default since 2026-12-05, the owner's
   decision), with ``error.suggestion`` when one listed id is obviously meant. With
   ``FUGAL_GATEWAY_UNKNOWN_MODEL=auto`` (the old behaviour, the ``lenient`` fixture) the
   router picks, and the answer says so (``X-Fugal-Model-Fallback``,
   ``meta.requested_model``, the log line).
"""

import pytest

from fugal_gateway.config import GatewayConfig
from tests.shape import assert_same_shape, load_fixture, same_shape

from . import world as W
from .helpers import chat_frames, message_frames

UNKNOWN = "claude-sonnet-4-5-20250929"  # what a Claude Code user's client sends
FALLBACK = "x-fugal-model-fallback"
SHAPES = [
    ("/v1/chat/completions", W.chat, "chat_nonstream"),
    ("/v1/messages", W.messages, "messages_nonstream"),
]


def body_for(make, model):
    body = make()
    if model is None:
        del body["model"]
    else:
        body["model"] = model
    return body


def stream_meta(path, raw):
    if "messages" in path:
        return message_frames(raw)[-2]["data"]["fugal"]
    return chat_frames(raw)[-1]["fugal"]["meta"]


@pytest.fixture
async def strict(tmp_path):
    cfg = GatewayConfig(rate_limit_per_min=0, grace_s=0.3, journal_path="x", unknown_model="reject")
    w = W.build_world(tmp_path, config=cfg)
    yield w
    await w.aclose()


@pytest.fixture
async def lenient(tmp_path):
    """FUGAL_GATEWAY_UNKNOWN_MODEL=auto: the old behaviour, still available."""
    cfg = GatewayConfig(rate_limit_per_min=0, grace_s=0.3, journal_path="x", unknown_model="auto")
    w = W.build_world(tmp_path, config=cfg)
    yield w
    await w.aclose()


@pytest.mark.parametrize("path, make, fixture", SHAPES)
@pytest.mark.parametrize("model", ["fugal/auto"])
async def test_case_1_the_auto_ids_mean_the_router_picks(
    world, request_lines, path, make, fixture, model
):
    r = await world.post(path, body_for(make, model))
    assert r.status_code == 200 and FALLBACK not in r.headers
    assert_same_shape(r.json(), load_fixture(fixture), path)  # no requested_model key
    assert r.json()["fugal"]["final_model"] == W.ENTRY
    assert [c[0] for c in world.picker.calls] == ["pick"]
    (line,) = request_lines()
    assert "requested_model" not in line and "model_fallback" not in line


@pytest.mark.parametrize("path, make, fixture", SHAPES)
@pytest.mark.parametrize("model", ["openfugu/auto", "fugu2"])
@pytest.mark.parametrize("reject", [False, True])
async def test_the_retired_router_ids_are_a_404_naming_fugal_auto(
    world, strict, request_lines, path, make, fixture, model, reject
):
    w = strict if reject else world  # whatever FUGAL_GATEWAY_UNKNOWN_MODEL says
    w.paid()
    r = await w.post(path, {**body_for(make, model), "stream": True})
    assert r.status_code == 404 and FALLBACK not in r.headers
    err = r.json()["error"]
    # OpenAI's shape for an unknown model on chat; Anthropic's error type on messages.
    want = "not_found_error" if "messages" in path else "invalid_request_error"
    assert (err["type"], err["code"]) == (want, "model_not_found")
    assert r.headers["x-fugal-error-code"] == "model_not_found"
    assert "'fugal/auto'" in err["message"] and model in err["message"]
    # Nothing was picked, called or billed.
    assert w.rows() == [] and w.picker.calls == [] and w.openrouter.calls == 0
    assert w.sb.settlements == {}
    (line,) = request_lines()
    assert (line["status"], line["outcome"]) == (404, "retired_model")


@pytest.mark.parametrize("path, make, fixture", SHAPES)
@pytest.mark.parametrize("model", [None, ""])
async def test_case_2_a_missing_or_empty_model_means_the_router_picks(
    world, path, make, fixture, model
):
    # The site sends no model field at all.
    r = await world.post(path, body_for(make, model))
    assert r.status_code == 200 and FALLBACK not in r.headers
    assert_same_shape(r.json(), load_fixture(fixture), path)
    assert r.json()["fugal"]["final_model"] == W.ENTRY


@pytest.mark.parametrize("path, make, fixture", SHAPES)
async def test_case_3_an_id_in_the_catalog_is_a_named_model(
    world, request_lines, path, make, fixture
):
    world.paid()  # named models need credit (the free tier is the router)
    r = await world.post(path, body_for(make, W.MODEL))
    assert r.status_code == 200 and FALLBACK not in r.headers
    meta = r.json()["fugal"]
    assert meta["final_model"] == W.MODEL and meta["p_solve"] is None
    assert "requested_model" not in meta and world.picker.calls == []
    assert world.rows()[0]["product_id"] == W.MODEL and world.rows()[0]["entry_id"] is None
    (line,) = request_lines()
    assert line["product"] == W.MODEL and "requested_model" not in line


@pytest.mark.parametrize("path, make, fixture", SHAPES)
async def test_case_4_with_auto_configured_an_unknown_id_is_routed_and_the_answer_says_so(
    lenient, request_lines, path, make, fixture
):
    world = lenient
    world.paid()
    r = await world.post(path, body_for(make, UNKNOWN))
    assert r.status_code == 200
    # The mistyped-name guard: a header on the response...
    assert r.headers[FALLBACK] == "router"
    body = r.json()
    meta = body["fugal"]
    # ...the id that was sent, next to what actually answered...
    assert meta["requested_model"] == UNKNOWN and meta["final_model"] == W.ENTRY
    assert body["model"] == W.MODEL  # the model that answered, never the id that was sent
    # ...and nothing else about the answer differs from any router pick.
    assert same_shape(body, load_fixture(fixture)) == ["$.fugal: unexpected key 'requested_model'"]
    assert list(meta)[-1] == "requested_model"
    assert [c[0] for c in world.picker.calls] == ["pick"]
    (row,) = world.rows()
    assert (row["product_id"], row["entry_id"], row["route_pinned"]) == ("fugal/auto", W.ENTRY, 1)
    assert row["state"] == "settled" and row["bill_pico"] == 576_800_000  # billed as auto
    # ...and the log line.
    (line,) = request_lines()
    assert (line["requested_model"], line["model_fallback"]) == (UNKNOWN, "router")
    assert (line["product"], line["entry"], line["outcome"]) == ("fugal/auto", W.ENTRY, "ok")


@pytest.mark.parametrize("path, make, fixture", SHAPES)
async def test_case_4_with_auto_in_a_stream_the_header_and_the_meta_are_there_too(
    lenient, path, make, fixture
):
    world = lenient
    world.paid()
    r = await world.post(path, {**body_for(make, UNKNOWN), "stream": True})
    assert r.status_code == 200 and r.headers[FALLBACK] == "router"
    assert r.headers["content-type"].startswith("text/event-stream")
    meta = stream_meta(path, r.content)
    assert meta["requested_model"] == UNKNOWN and meta["final_model"] == W.ENTRY
    # It is a router pick like any other: the route event is there.
    assert b'"stage": "route"' in r.content and b'"stage": "worker"' in r.content
    # A stream for a model that IS known, or for fugal/auto, carries neither.
    for model in (W.MODEL, "fugal/auto"):
        r = await world.post(path, {**body_for(make, model), "stream": True})
        assert FALLBACK not in r.headers
        assert "requested_model" not in stream_meta(path, r.content)


@pytest.mark.parametrize("path, make, fixture", SHAPES)
async def test_case_4_by_default_is_a_404(world, request_lines, path, make, fixture):
    strict = world  # the default since 2026-12-05
    strict.paid()
    r = await strict.post(path, body_for(make, UNKNOWN))
    assert r.status_code == 404 and FALLBACK not in r.headers
    err = r.json()["error"]
    assert set(err) == {"message", "type", "code"}
    # OpenAI's shape for an unknown model on chat; Anthropic's error type on messages.
    want = "not_found_error" if "messages" in path else "invalid_request_error"
    assert (err["type"], err["code"]) == (want, "model_not_found")
    assert r.headers["x-fugal-error-code"] == "model_not_found"
    assert f"'{UNKNOWN}'" in err["message"] and "/v1/models" in err["message"]
    assert strict.rows() == [] and strict.picker.calls == [] and strict.openrouter.calls == 0
    assert strict.sb.settlements == {}
    (line,) = request_lines()
    assert (line["status"], line["outcome"]) == (404, "unknown_model")
    # The other three cases are untouched by the setting.
    for model, final in (
        ("fugal/auto", W.ENTRY),
        (None, W.ENTRY),
        ("", W.ENTRY),
        (W.MODEL, W.MODEL),
    ):
        r = await strict.post(path, body_for(make, model))
        assert r.status_code == 200 and FALLBACK not in r.headers
        assert r.json()["fugal"]["final_model"] == final
        assert "requested_model" not in r.json()["fugal"]


async def test_a_fallback_that_then_fails_still_carries_the_header(lenient):
    world = lenient
    world.openrouter.statuses = [503, 503]
    r = await world.post("/v1/chat/completions", W.chat(model=UNKNOWN))
    assert r.status_code == 503 and r.headers[FALLBACK] == "router"
    # ...and so does one refused before any supplier was tried.
    r = await world.post("/v1/messages", W.messages(model=UNKNOWN), {"x-fugal-providers": "cloud"})
    assert r.status_code == 503 and r.headers[FALLBACK] == "router"
    assert r.json()["error"]["type"] == "service_error"


async def test_the_requested_model_is_logged_as_an_id_never_as_free_text(lenient, request_lines):
    world = lenient
    # The field is the client's to fill. Whatever they put there is echoed back to them
    # in meta as sent, but a log line gets identifier characters only, bounded.
    odd = 'my model\n"x": 1 ' + "y" * 150
    r = await world.post("/v1/chat/completions", W.chat(model=odd))
    assert r.status_code == 200 and r.json()["fugal"]["requested_model"] == odd
    (line,) = request_lines()
    logged = line["requested_model"]
    assert len(logged) == 100 and logged.startswith("my?model??x?:?1?yyy")
    assert set(logged) <= set("abcdefghijklmnopqrstuvwxyz?:1")  # no space, quote or newline


# ------------------------------------------------------------------ a buyer's reasoning


@pytest.mark.parametrize(
    "reasoning",
    [{"effort": "high", "exclude": True}, {"effort": "bogus"}, "high", {"max_tokens": 9}],
)
async def test_the_router_ignores_a_buyers_reasoning_as_before(world, reasoning):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(reasoning=reasoning))
    assert r.status_code == 200, r.text
    assert r.json()["fugal"]["final_model"] == W.ENTRY


@pytest.mark.parametrize(
    ("reasoning", "status"),
    [
        ({"effort": "high"}, 200),
        ({"effort": "high", "exclude": True}, 200),  # exclude changes nothing generated
        ({"exclude": False}, 200),  # nothing left: no setting
        ({"enabled": True}, 200),
        ({"effort": "bogus"}, 400),
        ({"enabled": False}, 400),  # switching reasoning off is not something we can do
        ({"effort": "high", "max_tokens": 900}, 400),  # a reasoning budget
        ("high", 400),
    ],
)
async def test_a_named_models_reasoning_is_checked(world, reasoning, status):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, reasoning=reasoning))
    assert r.status_code == status, r.text


MISSPELLED = "openai/gpt-6.1-sl"  # W.MODEL with a letter missing


@pytest.mark.parametrize("path, make, fixture", SHAPES)
@pytest.mark.parametrize("model", [MISSPELLED, "acme/not-a-model-we-sell"])
async def test_with_auto_a_misspelled_or_unlisted_id_is_answered_by_the_router_and_billed(
    lenient, path, make, fixture, model
):
    # FUGAL_GATEWAY_UNKNOWN_MODEL=auto (the default until 2026-12-05). The answer says so
    # (header and meta), and it is billed as auto.
    world = lenient
    world.paid()
    r = await world.post(path, body_for(make, model))
    assert r.status_code == 200 and r.headers[FALLBACK] == "router"
    meta = r.json()["fugal"]
    assert (meta["requested_model"], meta["final_model"]) == (model, W.ENTRY)
    (row,) = world.rows()
    assert row["product_id"] == "fugal/auto" and row["bill_pico"] > 0


@pytest.mark.parametrize("path, make, fixture", SHAPES)
@pytest.mark.parametrize("model", [MISSPELLED, "acme/not-a-model-we-sell", "gpt-4o"])
@pytest.mark.parametrize("default", [True, False])
async def test_with_reject_any_unknown_id_is_refused_and_nothing_is_billed(
    world, strict, path, make, fixture, model, default
):
    strict = world if default else strict
    strict.paid()
    for stream in (False, True):
        r = await strict.post(path, {**body_for(make, model), "stream": stream})
        assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"
        assert f"'{model}'" in r.json()["error"]["message"]
    assert strict.rows() == [] and strict.picker.calls == [] and strict.openrouter.calls == 0
    assert strict.sb.settlements == {}


async def test_with_reject_an_odd_id_is_echoed_as_an_id_only(strict):
    strict.paid()
    odd = 'bad "model"\n<script>' + "z" * 300
    r = await strict.post("/v1/chat/completions", W.chat(model=odd[:200]))
    assert r.status_code == 404
    message = r.json()["error"]["message"]
    assert "<script>" not in message and '"model"' not in message and "\n" not in message


# ------------------------------------------------------------------ suggestions (2026-12-05)

ERR_404 = load_fixture("error_model_not_found")


@pytest.mark.parametrize("path, make, fixture", SHAPES)
@pytest.mark.parametrize(
    "asked, meant",
    [
        ("gpt-6.1-sol", W.MODEL),  # the lab prefix left out
        ("OpenAI/GPT-6.1-Sol", W.MODEL),  # a difference in case only
        (W.MODEL + "@high", W.MODEL),  # an effort sent as part of the id
        ("gpt-6.1-sol@high", W.MODEL),  # both
        ("auto", "fugal/auto"),
        ("FUGAL/AUTO", "fugal/auto"),
    ],
)
async def test_an_obvious_id_is_suggested(world, path, make, fixture, asked, meant):
    for stream in (False, True):
        r = await world.post(path, {**body_for(make, asked), "stream": stream})
        assert r.status_code == 404, r.text
        assert_same_shape(r.json(), ERR_404, "404")
        err = r.json()["error"]
        assert (err["code"], err["suggestion"]) == ("model_not_found", meant)
        assert f"did you mean '{meant}'?" in err["message"]
    assert world.rows() == [] and world.picker.calls == [] and world.openrouter.calls == 0


@pytest.mark.parametrize("asked", ["gpt-6", "acme/gpt-6.1-sol-pro", "claude-sonnet-4-5", "x@y"])
async def test_no_suggestion_unless_exactly_one_is_obvious(world, asked):
    r = await world.post("/v1/chat/completions", W.chat(model=asked))
    assert r.status_code == 404
    assert "suggestion" not in r.json()["error"]
    assert "did you mean" not in r.json()["error"]["message"]


def test_two_candidates_are_never_guessed_between():
    from fugal_gateway.handlers.answer import suggest_model

    listed = ["fugal/auto", "openai/gpt-5", "azure/gpt-5", "openai/o4", "OpenAI/o4"]
    assert suggest_model("gpt-5", listed) is None  # two labs sell it
    assert suggest_model("openai/O4", listed) is None  # two ids differ from it by case
    assert suggest_model("o4@high", listed) is None
    assert suggest_model("openai/gpt-5@max", listed) == "openai/gpt-5"
    assert suggest_model("", listed) is None


async def test_the_sites_chat_sends_no_model_and_is_unaffected(world):
    """The site's Playground sends ``fugal/auto`` or an id from GET /v1/models, and its
    chat no model at all: none of them is refused."""
    body = W.chat()
    del body["model"]
    assert (await world.post("/v1/chat/completions", body)).status_code == 200
    ids = [m["id"] for m in (await world.get("/v1/models")).json()["data"]]
    world.paid()
    for model in ids:
        r = await world.post("/v1/chat/completions", W.chat(model=model))
        # Served, or (a model the test world has no route for) 503: never refused as unknown.
        assert r.status_code in (200, 503) and "model_not_found" not in r.text, (model, r.text)
