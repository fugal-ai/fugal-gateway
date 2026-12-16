"""``meta.served_by``: the public name of who served an answer, on both wire shapes,
streamed and not (WEB_CONTRACT.md "meta"). Fake upstreams only."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.app import world as W

PATHS = [
    ("/v1/chat/completions", W.chat, False),
    ("/v1/chat/completions", W.chat, True),
    ("/v1/messages", W.messages, False),
    ("/v1/messages", W.messages, True),
]


def metas(value: Any) -> list[dict]:
    """Every object holding ``served_by`` in a JSON value."""
    if isinstance(value, dict):
        found = [value] if "served_by" in value else []
        for v in value.values():
            found += metas(v)
        return found
    if isinstance(value, list):
        return [m for v in value for m in metas(v)]
    return []


def served_meta_of(r) -> dict:
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        found = []
        for line in r.text.splitlines():
            if line.startswith("data: {"):
                found += metas(json.loads(line[len("data: ") :]))
    else:
        found = metas(r.json())
    assert len(found) == 1, r.text
    return found[0]


@pytest.mark.parametrize(("path", "body", "stream"), PATHS)
@pytest.mark.parametrize(
    ("headers", "supplier", "label"),
    [({}, "openrouter", "OpenRouter"), (W.ALL_SUPPLIERS, "cheaper", "Reseller")],
)
async def test_served_by_is_the_public_label_on_every_path(
    world, path, body, stream, headers, supplier, label
):
    world.paid()
    r = await world.post(path, body(model=W.MODEL, stream=stream), headers)
    assert r.status_code == 200, r.text
    meta = served_meta_of(r)
    # "cheaper" has no company name in labels.COMPANY_NAMES: its class describes it.
    assert (meta["supplier"], meta["served_by"]) == (supplier, label)
    assert list(meta).index("served_by") == list(meta).index("supplier") + 1


async def test_an_attested_host_without_a_company_name_is_described_by_its_class(world):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(model=W.OTHER_MODEL))
    assert r.status_code == 200, r.text
    assert served_meta_of(r)["served_by"] == "Attested host"
