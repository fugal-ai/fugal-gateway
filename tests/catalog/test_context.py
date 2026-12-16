"""A product's ``context`` block (2026-12-15): the maker's published context window, checked
at load. Every figure has a source; every null figure a reason; the figures agree."""

import pytest

from fugal_gateway.catalog import CatalogError, ProductContext, parse_catalog
from fugal_gateway.contracts.types import AUTO_PRODUCT_ID

from .test_catalog import minimal

SRC = "https://maker.example/models/m"


def _doc(ctx, pid="x/m"):
    d = minimal()
    for p in d["products"]:
        if p["id"] == pid:
            p["context"] = ctx
    return d


def _ok(**kw):
    return {"window_tokens": 400_000, "max_output_tokens": 128_000, "source": SRC,
            "read": "2026-12-15", **kw}  # fmt: skip


def test_a_full_block_loads_typed():
    c = parse_catalog(_doc(_ok(input_limit_tokens=272_000, note="n"))).contexts["x/m"]
    assert c == ProductContext(
        window_tokens=400_000,
        max_output_tokens=128_000,
        read="2026-12-15",
        input_limit_tokens=272_000,
        source=SRC,
        note="n",
    )
    assert c.maker_input_tokens == 272_000
    assert parse_catalog(_doc(_ok())).contexts["x/m"].maker_input_tokens == 400_000


def test_a_served_window_below_the_makers_loads():
    c = parse_catalog(_doc(_ok(served_window_tokens=32_000, served_note="list"))).contexts["x/m"]
    assert (c.served_window_tokens, c.served_note) == (32_000, "list")


def test_without_a_block_there_is_no_entry():
    assert parse_catalog(minimal()).contexts == {}


def test_a_null_figure_with_its_reason_loads():
    ctx = _ok(max_output_tokens=None, missing="the maker states no output limit")
    c = parse_catalog(_doc(ctx)).contexts["x/m"]
    assert c.max_output_tokens is None and c.missing
    both = {"window_tokens": None, "max_output_tokens": None, "read": "2026-12-15",
            "missing": "nothing published"}  # fmt: skip
    assert parse_catalog(_doc(both)).contexts["x/m"].window_tokens is None


@pytest.mark.parametrize(
    "ctx, msg",
    [
        (_ok(max_output_tokens=None), "needs a missing reason"),
        (_ok(window_tokens=None), "needs a missing reason"),
        (_ok(missing="why"), "missing is for a null figure"),
        ({k: v for k, v in _ok().items() if k != "source"}, "source page"),
        (_ok(max_output_tokens=500_000), "max_output_tokens is above the window"),
        (_ok(served_window_tokens=32_000), "go together"),
        (_ok(served_note="list"), "go together"),
        (_ok(served_window_tokens=400_000, served_note="list"), "below the maker's"),
        (_ok(input_limit_tokens=500_000), "input_limit_tokens is above the window"),
        (
            _ok(window_tokens=None, input_limit_tokens=1, missing="x"),
            "input_limit_tokens needs the window",
        ),
    ],
)
def test_inconsistent_blocks_are_refused(ctx, msg):
    with pytest.raises(CatalogError, match=msg):
        parse_catalog(_doc(ctx))


@pytest.mark.parametrize(
    "ctx",
    [
        {"window_tokens": 1, "max_output_tokens": 1, "source": SRC},  # no read date
        _ok(read="15 Dec 2026"),
        _ok(source="http://maker.example/m"),  # not https
        _ok(window_tokens=0),
        _ok(window_tokens="400000"),
        _ok(window_tokens=True),
        _ok(missing=""),
        _ok(extra=1),
        {"max_output_tokens": 1, "source": SRC, "read": "2026-12-15"},  # window key absent
    ],
)
def test_schema_refuses_malformed_blocks(ctx):
    with pytest.raises(CatalogError):
        parse_catalog(_doc(ctx))


def test_the_auto_product_takes_only_null_figures():
    null = {"window_tokens": None, "max_output_tokens": None, "read": "2026-12-15",
            "missing": "the picked model's"}  # fmt: skip
    assert parse_catalog(_doc(null, AUTO_PRODUCT_ID)).contexts[AUTO_PRODUCT_ID].missing
    with pytest.raises(CatalogError, match="auto product has no window"):
        parse_catalog(_doc(_ok(), AUTO_PRODUCT_ID))
