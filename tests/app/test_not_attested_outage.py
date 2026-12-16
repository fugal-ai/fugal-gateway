"""A request whose attested lines are all unavailable (MSG_NOT_ATTESTED) is an outage: 503
MSG_UNAVAILABLE, which clients retry; never the 400 a request no route can carry gets
(MSG_CANNOT_CARRY). (Written for the Verified preset; presets were removed on 2026-12-14
and the rule holds for any request.)"""

from __future__ import annotations

import dataclasses

from fugal_gateway.suppliers import MSG_UNAVAILABLE
from fugal_gateway.suppliers.base import MSG_NOT_ATTESTED, error_delta

from . import world as W

VERIFIED: dict[str, str] = {}


async def test_both_attested_lines_refusing_is_a_503_not_a_400(world):
    world.paid()
    host = world.gw.suppliers["host"]
    (route,) = host._routes
    host._routes = (route, dataclasses.replace(route, route_id="host:second-line"))  # tests only
    tried: list[str] = []

    async def refuse(route, req, *, request_id):
        tried.append(route.route_id)
        yield error_delta(MSG_NOT_ATTESTED, retryable=True)

    host.stream = refuse
    r = await world.post("/v1/chat/completions", W.chat(model=W.OTHER_MODEL), VERIFIED)
    assert r.status_code == 503, r.text
    assert r.json()["error"]["message"] == MSG_UNAVAILABLE
    assert r.json()["error"]["type"] == "service_error"
    assert sorted(tried) == sorted([route.route_id, "host:second-line"])  # both lines tried
