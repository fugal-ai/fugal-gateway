"""The API key's supplier allow list in selection (launch gate 11, 2026-12-14;
``SelectionInput.allow_suppliers``): only the listed suppliers' routes are admitted, the
pinned route included; the order among them is unchanged (the first serves, the rest are
the failover, all of the same model); and the router's early check knows when no pick
could be served."""

from __future__ import annotations

import pytest

from fugal_gateway.contracts.types import SupplierClass, TrustTier

from .helpers import AUTO, FakeSupplier, grant, named, route
from .test_select import AGG, CLOUD, MAKER, RESELLER, ask, ids, selector
from .test_select import auto as auto_world


def named_world():
    return [
        FakeSupplier("openrouter", AGG, [route("or-a", "openrouter", AGG)]),
        FakeSupplier("maker", MAKER, [route("mk-a", "maker", MAKER, in_pico=900_000)]),
        FakeSupplier("cloud", CLOUD, [route("cl-a", "cloud", CLOUD, in_pico=950_000)]),
        FakeSupplier("resell", RESELLER, [route("rs-a", "resell", RESELLER, in_pico=100_000)]),
        FakeSupplier(
            "other",
            MAKER,
            [route("ot-b", "other", MAKER, product_id="m/b", in_pico=1)],
        ),
    ]


def test_none_means_every_supplier():
    sel = selector(named_world())
    assert ids(sel.select(ask(tier=TrustTier.ALL))) == ["rs-a", "mk-a", "cl-a", "or-a"]
    assert ids(sel.select(ask(tier=TrustTier.ALL, allow_suppliers=None))) == [
        "rs-a",
        "mk-a",
        "cl-a",
        "or-a",
    ]


@pytest.mark.parametrize(
    ("allowed", "want"),
    [
        ({"maker"}, ["mk-a"]),
        ({"cloud", "openrouter"}, ["cl-a", "or-a"]),
        ({"maker", "resell", "cloud"}, ["rs-a", "mk-a", "cl-a"]),  # order unchanged
        ({"other"}, []),  # another model's supplier only: nothing, never another model
        (set(), []),  # an empty list admits nothing
        ({"no-such"}, []),
    ],
)
def test_only_the_listed_suppliers_are_admitted_in_the_usual_order(allowed, want):
    sel = selector(named_world())
    got = sel.select(ask(tier=TrustTier.ALL, allow_suppliers=frozenset(allowed)))
    assert ids(got) == want
    assert all(r.product_id == "m/a" for r in got)


def test_the_refusal_names_the_keys_list():
    sel = selector(named_world())
    r = route("rs-a", "resell", RESELLER, in_pico=100_000)
    inp = ask(tier=TrustTier.ALL, allow_suppliers=frozenset({"maker"}))
    assert sel.refusal(r, inp) == "not among the suppliers this API key allows"
    assert sel.refusal(r, ask(tier=TrustTier.ALL)) is None


def test_the_pinned_route_obeys_the_list_too(auto):
    grant(auto.root, auto.maker_a, auto.pick)
    full = auto.select(tier=TrustTier.ALL)
    assert ids(full) == ["mk-a", auto.pinned.route_id]
    only_maker = auto.select(tier=TrustTier.ALL, allow_suppliers=frozenset({"maker"}))
    assert ids(only_maker) == ["mk-a"]  # the pinned OpenRouter call is left out
    only_or = auto.select(tier=TrustTier.ALL, allow_suppliers=frozenset({"openrouter"}))
    assert ids(only_or) == [auto.pinned.route_id]
    assert auto.select(tier=TrustTier.ALL, allow_suppliers=frozenset({"cloud"})) == []


auto = auto_world  # the auto-product world (test_select.py's fixture)


def test_the_router_check_before_the_pass(auto):
    sel = auto.selector()

    def could(allowed):
        return sel.router_could_serve(
            ask(
                AUTO,
                tier=TrustTier.ALL,
                allow_suppliers=None if allowed is None else frozenset(allowed),
            )
        )

    # The pinned supplier allowed: a pick can always be served on its pinned call.
    assert could(None) and could({"openrouter"}) and could({"openrouter", "maker"})
    # Without it, and with no parity record and vetted supply off: no pick can be served.
    assert not could({"maker"}) and not could(set())
    # A record in the index: a pick might be served by an allowed route; decided after it.
    grant(auto.root, auto.maker_a, auto.pick)
    sel = auto.selector()
    assert sel.router_could_serve(
        ask(AUTO, tier=TrustTier.ALL, allow_suppliers=frozenset({"maker"}))
    )
    # ... but never when no candidate of an allowed supplier exists at all.
    assert not sel.router_could_serve(
        ask(AUTO, tier=TrustTier.ALL, allow_suppliers=frozenset({"nobody"}))
    )


def test_classes_are_not_suppliers():
    """A class name is not a supplier id: listing ``maker`` admits the supplier whose id is
    ``maker`` only, not every maker-class supplier."""
    world = [
        *named_world(),
        FakeSupplier("maker2", MAKER, [route("m2-a", "maker2", MAKER, in_pico=800_000)]),
    ]
    sel = selector(world)
    got = sel.select(ask(tier=TrustTier.ALL, allow_suppliers=frozenset({"maker"})))
    assert ids(got) == ["mk-a"]
    assert SupplierClass.MAKER.value == "maker"  # the same word, a different thing
    assert named().id == "m/a"
