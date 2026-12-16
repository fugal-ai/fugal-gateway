"""What the free preview (``POST /v1/route``) and ``/health`` claim about the router's
scores. A head whose scores are odds (a research head, or subnet protocol 3 or 4) is shown
as before. A protocol 5 head's scores only order the models, so nothing is presented as
a chance, even though fugal-core says ``scores_are_odds: true`` for it. The ranking and
the estimated costs are the router's in both cases."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from tests.fakes.picker import DEFAULT_ENTRIES
from tests.shape import assert_same_shape, load_fixture

from . import world as W

PUBLIC = {"x-forwarded-for": "203.0.113.9"}
ROW_KEYS_ODDS = {"model", "p_solve", "est_cost_usd", "utility"}
ROW_KEYS_RANKING = {"model", "est_cost_usd", "utility"}


class ResearchPicker(W.PricedPicker):
    """A research head: fugal-core's identity for a format v1/v2 head has no protocol."""

    @property
    def identity(self) -> Mapping[str, Any]:
        return {"source": "research", "format": "v2", "scores_are_odds": self.scores_are_odds}


class UnknownPicker(W.PricedPicker):
    """A head whose identity says nothing the gateway can place."""

    @property
    def identity(self) -> Mapping[str, Any]:
        return {"scores_are_odds": self.scores_are_odds}


def picker(protocol: int | None = 4, cls: type = W.PricedPicker, **kw: Any) -> Any:
    # scores_are_odds=True everywhere: what fugal-core reports for every menu head, v5 too.
    return cls(entries=DEFAULT_ENTRIES, always=W.ENTRY, protocol=protocol, **kw)


async def preview(tmp_path, p) -> tuple[dict, list]:
    world = W.build_world(tmp_path, picker=p)
    try:
        r = await world.post("/v1/route", {"query": W.PROMPT}, anonymous=True)
        assert r.status_code == 200
        return r.json(), list(p.ranking(W.PROMPT))
    finally:
        await world.aclose()


async def test_a_v5_head_says_no_odds_and_shows_no_probability(tmp_path):
    body, rows = await preview(tmp_path, picker(5))
    assert_same_shape(body, load_fixture("route_ranking"), "route for a v5 head")
    assert body["scores_are_odds"] is False and body["protocol"] == 5
    assert body["p_solve"] is None
    assert all(set(r) == ROW_KEYS_RANKING for r in body["ranked"])
    assert "p_solve" not in str(body["ranked"])
    # Order, pick and estimated costs are the router's, untouched.
    assert body["worker"] == rows[0]["model"] == W.ENTRY
    assert [r["model"] for r in body["ranked"]] == [r["model"] for r in rows]
    assert [r["est_cost_usd"] for r in body["ranked"]] == [r["est_cost_usd"] for r in rows]
    assert [r["utility"] for r in body["ranked"]] == [r["utility"] for r in rows]
    # The retired cascade's constants are gone, and the object is Fugal's (2026-12-04).
    assert body["object"] == "fugal.route"
    assert not {"cascade", "verify_threshold", "would_verify"} & set(body)


async def test_a_head_with_odds_is_unchanged(tmp_path):
    body, rows = await preview(tmp_path, picker(4))
    assert_same_shape(body, load_fixture("route"), "route for a v4 head")
    assert body["scores_are_odds"] is True and body["protocol"] == 4
    assert body["ranked"] == rows  # every row exactly as the router gave it
    assert body["p_solve"] == rows[0]["p_solve"] and body["worker"] == rows[0]["model"]
    assert all(set(r) == ROW_KEYS_ODDS for r in body["ranked"])


async def test_v4_and_v5_rank_and_price_the_same_question_alike(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    odds, _ = await preview(tmp_path / "a", picker(4))
    order, _ = await preview(tmp_path / "b", picker(5))
    assert odds["worker"] == order["worker"]
    for a, b in zip(odds["ranked"], order["ranked"], strict=True):
        assert (a["model"], a["est_cost_usd"], a["utility"]) == (
            b["model"],
            b["est_cost_usd"],
            b["utility"],
        )


@pytest.mark.parametrize(
    ("p", "odds", "protocol"),
    [
        (picker(3), True, 3),
        (picker(4), True, 4),
        (picker(5), False, 5),
        (picker(6), False, 6),  # not known to be odds until someone checks it
        (picker(2), False, 2),
        (picker(None), False, None),  # a subnet head that names no protocol
        (picker(4, scores_are_odds=False), False, 4),  # the router's word is a ceiling
        (picker(None, cls=ResearchPicker), True, None),
        (picker(None, cls=ResearchPicker, scores_are_odds=False), False, None),
        (picker(4, cls=UnknownPicker), False, None),
    ],
)
async def test_the_rule_for_each_kind_of_head(tmp_path, p, odds, protocol):
    body, _ = await preview(tmp_path, p)
    assert body["scores_are_odds"] is odds and body["protocol"] == protocol
    assert (body["p_solve"] is not None) is odds
    assert_same_shape(body, load_fixture("route" if odds else "route_ranking"), "route")


async def test_health_says_what_the_preview_says(tmp_path):
    world = W.build_world(tmp_path, picker=picker(5))
    try:
        public = (await world.get("/health", PUBLIC)).json()
        assert public["router"]["scores_are_odds"] is False
        assert public["router"]["protocol"] == 5
        assert "router_scores" not in public  # the note is the operator's
        local = (await world.get("/health")).json()
        note = local["router_scores"]
        assert note["protocol"] == 5 and note["scores_are_odds"] is False
        assert note["router_says_odds"] is True  # what fugal-core itself reports
        assert "real picks" in note["why"]
        assert note["recent_previews"] == {"questions": 0, "spread": None}
        assert local["problems"] == []
    finally:
        await world.aclose()


async def test_flat_scores_on_an_odds_head_are_a_problem(tmp_path):
    # The fake head gives every question the same top score (0.8731): flat.
    world = W.build_world(tmp_path, picker=picker(4))
    try:
        for i in range(19):
            world.gw.score_spread.note(f"question {i}", 0.8731)
        local = (await world.get("/health")).json()
        assert local["problems"] == []  # 19 distinct questions: too few to say
        r = await world.post("/v1/route", {"query": W.PROMPT}, anonymous=True)
        assert r.status_code == 200
        local = (await world.get("/health")).json()
        assert local["router_scores"]["recent_previews"] == {"questions": 20, "spread": 0.0}
        assert local["problems"] == [
            "The router's scores are shown as odds, but the top pick scored nearly the same "
            "on every recent preview: check the head before the site prints them as chances."
        ]
        public = (await world.get("/health", PUBLIC)).json()
        assert "problems" not in public
    finally:
        await world.aclose()


async def test_flat_scores_are_no_problem_when_they_are_not_shown_as_odds(tmp_path):
    world = W.build_world(tmp_path, picker=picker(5))
    try:
        for i in range(30):
            world.gw.score_spread.note(f"question {i}", 0.49)
        assert world.gw.score_spread.flat()
        assert (await world.get("/health")).json()["problems"] == []
    finally:
        await world.aclose()


def test_the_example_in_web_contract_has_the_tested_shape():
    import json
    import pathlib
    import re

    doc = (pathlib.Path(__file__).parents[2] / "docs" / "WEB_CONTRACT.md").read_text()
    section = doc[doc.index("## Router scores: odds or only an order") :]
    example = json.loads(re.search(r"```json\n(.*?)```", section, re.S).group(1))
    assert_same_shape(example, load_fixture("route_ranking"), "WEB_CONTRACT example")
    assert example["p_solve"] is None and example["scores_are_odds"] is False
    assert all(set(r) == ROW_KEYS_RANKING for r in example["ranked"])


@pytest.mark.parametrize(("protocol", "odds"), [(4, True), (5, False)])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages"])
async def test_answers_show_p_solve_only_when_it_is_odds(tmp_path, protocol, odds, stream, path):
    """2026-12-05: meta.p_solve and the route event's p_solve follow /v1/route: null when
    the scores are not odds (a v5 head), the score when they are. Nothing else changes."""
    from .helpers import chat_frames, message_frames

    world = W.build_world(tmp_path, picker=picker(protocol))
    try:
        body = W.chat(stream=stream) if "chat" in path else W.messages(stream=stream)
        r = await world.post(path, body)
        assert r.status_code == 200, r.text
        if not stream:
            meta = r.json()["fugal"]
            route = None
        elif "chat" in path:
            frames = chat_frames(r.content)
            meta = frames[-1]["fugal"]["meta"]
            (route,) = [f["fugal"]["stage"] for f in frames if "stage" in f.get("fugal", {})][:1]
        else:
            frames = message_frames(r.content)
            meta = frames[-2]["data"]["fugal"]
            route = next(f["data"]["fugal"] for f in frames if f["data"].get("type") == "ping")
        assert (meta["p_solve"] is not None) is odds
        assert meta["ranked"]  # the order stays
        if route is not None:
            assert route["stage"] == "route" and route["scores_are_odds"] is odds
            assert (route["p_solve"] is not None) is odds
    finally:
        await world.aclose()


async def test_a_router_answer_says_how_long_its_pick_took(world):
    """Additive 2026-12-05: fugal.route_ms on a router answer (whole ms, the wait for the
    router included); absent on a named model."""
    r = await world.post("/v1/chat/completions", W.chat())
    route_ms = r.json()["fugal"]["route_ms"]
    assert isinstance(route_ms, int) and route_ms >= 0
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
    assert "route_ms" not in r.json()["fugal"]
