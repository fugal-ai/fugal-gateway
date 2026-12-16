from __future__ import annotations

from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import CostSource, DeltaKind, Supplier, UpstreamRequest
from fugal_gateway.suppliers import MSG_UNAVAILABLE, MockScript, MockSupplier, RouteSpec

REQ = UpstreamRequest(model="m", messages=[{"role": "user", "content": "q"}], max_tokens=8)


def mock(*scripts, cost_source=CostSource.PRICED):
    return MockSupplier(
        routes=[RouteSpec(product_id="p", upstream_model="up/m", price=PriceRow(10, 20))],
        cost_source=cost_source,
        scripts=scripts or (MockScript(),),
    )


async def play(sup):
    return [d async for d in sup.stream(sup.routes()[0], REQ, request_id="r")]


async def test_default_script_and_calls_recorded():
    sup = mock()
    assert isinstance(sup, Supplier)
    out = await play(sup)
    assert [d.kind for d in out] == [
        DeltaKind.TEXT,
        DeltaKind.TEXT,
        DeltaKind.USAGE,
        DeltaKind.DONE,
    ]
    assert out[0].model_echo == "up/m"
    assert sup.calls[0].request_id == "r"
    assert sup.cost(sup.routes()[0], out[2].usage, None).pico == 10 * 10 + 2 * 20


async def test_scripts_in_order_last_repeats():
    sup = mock(MockScript(fail_status=503), MockScript(chunks=["ok"]))
    first, second, third = await play(sup), await play(sup), await play(sup)
    assert first[0].text == MSG_UNAVAILABLE and first[0].retryable
    assert second[0].text == "ok" and third[0].text == "ok"


async def test_cut_echo_tool_calls_and_reported_cost():
    sup = mock(
        MockScript(
            chunks=["a", {"index": 0, "id": "c", "function": {"name": "f", "arguments": "{}"}}],
            model_echo="other/model",
            usage=Usage(5, 1),
            raw_cost="0.000001",
        ),
        cost_source=CostSource.REPORTED,
    )
    out = await play(sup)
    assert out[1].kind is DeltaKind.TOOL_CALL and out[0].model_echo == "other/model"
    assert sup.cost(sup.routes()[0], out[2].usage, out[2].raw_cost).pico == 1_000_000

    cut = mock(MockScript(chunks=["a", "b"], cut_after=1))
    out = await play(cut)
    assert [d.kind for d in out] == [DeltaKind.TEXT, DeltaKind.ERROR] and not out[1].retryable
