"""CorePicker against a stub with the real ``fugal.router.Fugal`` method names, and the
reusable FakePicker. No model is loaded and ``fugal`` is never imported."""

import ast
import importlib.util
import json
import os
import pathlib
import sys
from types import SimpleNamespace

import pytest

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    AUTO_PRODUCT_ID,
    CostSource,
    Picker,
    RouterPick,
    SupplierClass,
    request_sha256,
)
from fugal_gateway.selection.router_pick import (
    PINNED_SUPPLIER_ID,
    CorePicker,
    PickError,
    pick_model,
    pinned_route,
    same_call_apart_from_cap,
)
from tests.fakes.picker import DEFAULT_ENTRIES, HOUSE_PROMPT, FakePicker

from .helpers import make_pick

FIX = pathlib.Path(__file__).parent.parent / "fixtures"

MENU = {
    "a/big@high": {
        "model": "a/big",
        "max_tokens": 32000,
        "reasoning": {"effort": "high"},
        "provider": {"order": ["a-host", "b-host"], "allow_fallbacks": False},
    },
    "b/small@none": {
        "model": "b/small",
        "max_tokens": 8192,
        "provider": {"order": ["b-host"], "allow_fallbacks": False},
    },
    "c/mid@none": {
        "model": "c/mid",
        "max_tokens": 16384,
        "provider": {"order": ["c-host"], "allow_fallbacks": False},
    },
    "d/last@none": {
        "model": "d/last",
        "max_tokens": 4096,
        "provider": {"order": ["d-host"], "allow_fallbacks": False},
    },
}


class StubMenu:
    hash = "ab" * 32

    def entry(self, entry_id):
        if entry_id not in MENU:
            raise KeyError(entry_id)
        # call_out / pick_out: the measured means, in milli-tokens (fugal.menu_v4.MenuEntry).
        return SimpleNamespace(
            price_in=1_250_000, price_out=10_000_000, call_out=2_500_400, pick_out=1_900_000
        )


class StubFugal:
    """The slice of ``fugal.router.Fugal`` the adapter calls, with its real signatures."""

    def __init__(self, protocol=4, scores_are_odds=True):
        self.models = list(MENU)
        self.mean_cost = [0.0123456789, 0.0000214, 0.000187, 0.5]
        self.lam = 2.0
        self.protocol = protocol
        self.scores_are_odds = scores_are_odds
        self.identity = {
            "source": "subnet",
            "protocol": protocol,
            "scores_are_odds": scores_are_odds,
        }
        self.head = SimpleNamespace(menu=StubMenu())
        self.order = ["b/small@none", "a/big@high", "c/mid@none", "d/last@none"]
        self.probs = [0.87314159, 0.91, 0.5, 0.1]
        self.calls = []
        self.last_request = None

    def route(self, query, history=None, with_odds=False):
        self.calls.append(("route", query, history, with_odds))
        if with_odds:
            return list(self.order), list(self.probs), [8731, 9100, 5000, 1000]
        return list(self.order), list(self.probs)

    def worker_request(self, entry, max_tokens=None):
        self.calls.append(("worker_request", entry, max_tokens))
        req = json.loads(json.dumps(MENU[entry]))
        try:
            asked = int(max_tokens)
        except (TypeError, ValueError):
            asked = 0
        if 0 < asked < req["max_tokens"]:
            req["max_tokens"] = asked
        self.last_request = req
        return req

    def worker_temperature(self, temperature):
        return None if (self.protocol or 0) >= 3 else temperature

    def worker_timeout(self, request, default=180):
        return 1800.0 if (request.get("reasoning") or {}).get("effort") == "high" else 900.0

    def route_meta(self, ranked, probs, odds, request):
        return {
            "p_solve": float(probs[0]),
            "ranked": list(ranked[:3]),
            "final_model": ranked[0],
            "worker_model": request["model"],
            "reasoning": request.get("reasoning"),
            "protocol": self.protocol,
            "scores_are_odds": getattr(self, "scores_are_odds", None),
            "odds": odds[0] / 10000 if odds and odds[0] is not None else None,
        }


def compose(client_system):
    cs = (client_system or "").strip()
    return "HOUSE" + ("\n\n" + cs if cs else "")


def picker(**kw):
    stub = StubFugal(**kw)
    return CorePicker(stub, compose_system=compose), stub


# --------------------------------------------------------------------------- pick


def test_pick_carries_worker_request_verbatim_and_hashes_it():
    p, stub = picker()
    pick = p.pick("why is the sky blue?", max_tokens=None, client_system=None)
    assert isinstance(pick, RouterPick)
    assert pick.request_fields is stub.last_request  # the very object, nothing rewritten
    assert pick.request_fields == MENU["b/small@none"]
    assert pick.request_sha256 == request_sha256(MENU["b/small@none"])
    assert pick.entry_id == "b/small@none"
    assert pick.p_solve == pytest.approx(0.87314159)
    assert pick.ranked == ("b/small@none", "a/big@high", "c/mid@none")
    assert pick.alternatives == ("a/big@high", "c/mid@none")
    assert pick.scores_are_odds is True
    assert pick.system_prompt == "HOUSE"
    assert pick.timeout_s == 900.0 and isinstance(pick.timeout_s, float)
    assert pick.temperature is None
    # One forward pass, with odds, on the query alone.
    assert stub.calls[0] == ("route", "why is the sky blue?", None, True)
    assert stub.calls[1] == ("worker_request", "b/small@none", None)


def test_a_smaller_max_tokens_is_sent_but_is_not_part_of_the_hash():
    p, stub = picker()
    full = p.pick("q", max_tokens=None, client_system=None)
    same = p.pick("q", max_tokens=999_999, client_system=None)  # never raised above the entry's
    less = p.pick("q", max_tokens=100, client_system=None)
    assert same.request_sha256 == full.request_sha256
    assert same.request_fields == full.request_fields
    # The cap is in the call that is sent...
    assert less.request_fields["max_tokens"] == 100
    assert less.request_fields is stub.last_request
    assert request_sha256(less.request_fields) != full.request_sha256
    # ...and not in the hash, which is the entry's own request's: the parity key.
    assert less.request_sha256 == full.request_sha256 == request_sha256(MENU["b/small@none"])
    assert same_call_apart_from_cap(less.request_fields, p.entry_request(less.entry_id))


def test_entry_request_is_the_entrys_own_request_and_needs_no_forward_pass():
    p, stub = picker()
    assert p.entry_request("a/big@high") == MENU["a/big@high"]
    assert request_sha256(p.entry_request("b/small@none")) == request_sha256(MENU["b/small@none"])
    assert p.entry_request("not/on-the-menu") is None
    assert all(c[0] == "worker_request" for c in stub.calls)  # the router was never run


def test_same_call_apart_from_cap_allows_only_a_different_max_tokens():
    entry = MENU["a/big@high"]
    assert same_call_apart_from_cap(entry, entry)
    assert same_call_apart_from_cap({**entry, "max_tokens": 1}, entry)
    for bad in (
        {**entry, "model": "a/other"},
        {**entry, "reasoning": {"effort": "low"}},
        {k: v for k, v in entry.items() if k != "reasoning"},
        {**entry, "provider": {"order": ["someone-else"], "allow_fallbacks": False}},
        {**entry, "extra": 1},
        {**entry, "max_tokens": 0},
        {**entry, "max_tokens": True},
        {**entry, "max_tokens": "100"},
        {k: v for k, v in entry.items() if k != "max_tokens"},
        None,
    ):
        assert not same_call_apart_from_cap(bad, entry)
    assert not same_call_apart_from_cap(entry, None)
    assert not same_call_apart_from_cap(
        entry, {k: v for k, v in entry.items() if k != "max_tokens"}
    )


def test_the_client_system_prompt_goes_through_compose_system():
    p, _ = picker()
    pick = p.pick("q", max_tokens=None, client_system="  Answer in French.  ")
    assert pick.system_prompt == "HOUSE\n\nAnswer in French."


def test_timeout_comes_from_worker_timeout():
    p, stub = picker()
    stub.order = ["a/big@high", "b/small@none", "c/mid@none", "d/last@none"]
    assert p.pick("q", max_tokens=None, client_system=None).timeout_s == 1800.0


def test_temperature_is_what_worker_temperature_says():
    subnet, _ = picker(protocol=4)
    legacy, _ = picker(protocol=None)
    assert (
        subnet.pick("q", max_tokens=None, client_system=None, temperature=0.2).temperature is None
    )
    assert legacy.pick("q", max_tokens=None, client_system=None, temperature=0.2).temperature == 0.2
    assert legacy.pick("q", max_tokens=None, client_system=None).temperature is None


def test_scores_are_odds_is_as_the_router_reports_and_absent_means_no():
    yes, _ = picker(scores_are_odds=True)
    no, _ = picker(scores_are_odds=False)
    assert yes.scores_are_odds is True and no.scores_are_odds is False
    assert no.pick("q", max_tokens=None, client_system=None).scores_are_odds is False
    silent, stub = picker()
    del stub.scores_are_odds
    assert silent.scores_are_odds is False
    assert silent.pick("q", max_tokens=None, client_system=None).scores_are_odds is False


def test_a_v5_head_is_not_odds_whatever_the_router_says():
    # fugal-core reports scores_are_odds: true for every menu head, v5 included.
    v5, stub = picker(protocol=5, scores_are_odds=True)
    assert v5.router_says_odds is True
    assert v5.scores_are_odds is False
    assert v5.identity["scores_are_odds"] is False and v5.identity["protocol"] == 5
    assert stub.identity["scores_are_odds"] is True  # the router's own record is not changed
    pick = v5.pick("q", max_tokens=None, client_system=None)
    assert pick.scores_are_odds is False
    # Nothing else about the pick moves: same entry, order and score as a v4 head's.
    v4, _ = picker(protocol=4, scores_are_odds=True)
    same = v4.pick("q", max_tokens=None, client_system=None)
    assert same.scores_are_odds is True
    assert (pick.entry_id, pick.ranked, pick.p_solve, pick.request_sha256) == (
        same.entry_id,
        same.ranked,
        same.p_solve,
        same.request_sha256,
    )
    assert v5.ranking("q") == v4.ranking("q")
    for protocol, odds in ((3, True), (4, True), (2, False), (None, False), (6, False)):
        p, _ = picker(protocol=protocol, scores_are_odds=True)
        assert p.scores_are_odds is odds, protocol


def test_identity_is_the_routers():
    p, stub = picker()
    assert p.identity == stub.identity
    stub.identity["source"] = "research"  # a swapped head shows up without a restart
    assert p.identity["source"] == "research"
    # Picker is a plain Protocol (no isinstance): check its members by hand.
    assert set(Picker.__protocol_attrs__) <= set(dir(p))


@pytest.mark.parametrize(
    "bad",
    [
        None,
        ["model", "x"],
        {"max_tokens": 10},
        {"model": "", "max_tokens": 10},
        {"model": 7, "max_tokens": 10},
        {"model": "x"},
        {"model": "x", "max_tokens": 0},
        {"model": "x", "max_tokens": True},
        {"model": "x", "max_tokens": "10"},
        {"model": "x", "max_tokens": 10, "provider": {"order": {1, 2}}},  # not JSON
    ],
)
def test_a_request_that_cannot_be_a_pinned_call_is_refused(bad):
    p, stub = picker()
    stub.worker_request = lambda entry, max_tokens=None: bad
    with pytest.raises(PickError):
        p.pick("q", max_tokens=None, client_system=None)


def test_an_empty_ranking_is_refused():
    p, stub = picker()
    stub.order, stub.probs = [], []
    with pytest.raises(PickError):
        p.pick("q", max_tokens=None, client_system=None)


# --------------------------------------------------------------------------- ranking


def test_ranking_rows_have_the_route_fixture_shape():
    want = json.loads((FIX / "web" / "route.json").read_text())["ranked"][0]
    p, stub = picker()
    rows = p.ranking("q")
    assert [r["model"] for r in rows] == stub.order
    for row in rows:
        assert list(row) == list(want)
        assert {k: type(v) for k, v in row.items()} == {k: type(v) for k, v in want.items()}
    assert stub.calls == [("route", "q", None, False)]  # never a supplier, never a request


def test_ranking_values_are_the_old_servers_arithmetic():
    p, _ = picker()
    rows = {r["model"]: r for r in p.ranking("q")}
    assert rows["b/small@none"] == {
        "model": "b/small@none",
        "p_solve": 0.8731,
        "est_cost_usd": 0.000021,
        "utility": round(0.87314159 - 2.0 * 0.0000214, 4),
    }
    assert rows["a/big@high"]["est_cost_usd"] == 0.012346
    assert rows["d/last@none"]["utility"] == -0.9


# --------------------------------------------------------------------------- pinned route


def test_the_pinned_route_for_a_pick():
    p, _ = picker()
    pick = p.pick("q", max_tokens=None, client_system=None)
    r = pinned_route(pick)
    assert (r.supplier_id, r.cls, r.pinned) == (PINNED_SUPPLIER_ID, SupplierClass.AGGREGATOR, True)
    assert r.supplier_id == "openrouter"
    assert r.upstream_model == pick.request_fields["model"] == "b/small"
    assert r.cost_source is CostSource.REPORTED
    assert r.product_id == AUTO_PRODUCT_ID
    assert r.price is None and r.miner_hotkey is None
    assert r.route_id == "openrouter:pinned:b/small@none"
    # Two entries over one model are two different pinned calls.
    other = pinned_route(make_pick({**pick.request_fields}, entry_id="b/small@high"))
    assert other.route_id != r.route_id and other.upstream_model == r.upstream_model


def test_the_pickers_pinned_route_carries_the_menu_price():
    p, _ = picker()
    pick = p.pick("q", max_tokens=None, client_system=None)
    r = p.pinned_route(pick, caps=frozenset({"tools"}))
    assert r.price == PriceRow(1_250_000, 10_000_000, row_id="b/small@none", sha256="ab" * 32)
    assert r.cost_source is CostSource.REPORTED and r.caps == frozenset({"tools"})
    assert p.pinned_price(pick) == r.price
    assert {**r.__dict__, "price": None, "caps": frozenset()} == pinned_route(pick).__dict__


def test_entry_price_is_none_without_a_menu_or_for_an_unknown_entry():
    p, stub = picker()
    assert p.entry_price("nobody/home@none") is None
    stub.head = SimpleNamespace(menu=None)
    assert p.entry_price("b/small@none") is None
    stub.head = SimpleNamespace(menu=[{"id": "b/small@none", "in": 0.1}])  # a v3 row list
    assert p.entry_price("b/small@none") is None
    del stub.head
    assert p.entry_price("b/small@none") is None


def test_a_pick_without_a_model_has_no_pinned_route():
    for fields in ({}, {"model": ""}, {"model": None}, {"max_tokens": 5}):
        with pytest.raises(PickError):
            pick_model(make_pick(fields))
        with pytest.raises(PickError):
            pinned_route(make_pick(fields))


# --------------------------------------------------------------------------- laziness


def test_fugal_is_imported_only_when_the_real_router_is_asked_for():
    if importlib.util.find_spec("fugal") is not None:
        pytest.skip("fugal-core is installed here; the lazy import cannot be observed")
    assert "fugal" not in sys.modules
    with pytest.raises(ModuleNotFoundError):
        CorePicker()
    with pytest.raises(ModuleNotFoundError):
        CorePicker(StubFugal())  # compose_system is fugal-core's unless one is given


def test_the_stub_matches_the_real_fugal_signatures():
    """Reads (never runs) fugal-core's router source and checks the methods the adapter
    calls still exist with the parameters it passes. Skipped where the source is absent."""
    src = pathlib.Path(
        os.environ.get("FUGAL_CORE_SRC") or pathlib.Path.home() / "projects" / "fugal-core-gw"
    )
    path = src / "fugal" / "router.py"
    if not path.is_file():
        pytest.skip("no fugal-core checkout to compare against")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    top = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef | ast.ClassDef)}
    methods = {n.name: n for n in top["Fugal"].body if isinstance(n, ast.FunctionDef)}

    def params(fn):
        return [a.arg for a in fn.args.args if a.arg != "self"]

    assert params(methods["route"]) == ["query", "history", "with_odds"]
    assert params(methods["worker_request"]) == ["entry", "max_tokens"]
    assert params(methods["worker_temperature"]) == ["temperature"]
    assert params(methods["worker_timeout"]) == ["request", "default"]
    assert params(methods["route_meta"]) == ["ranked", "probs", "odds", "request"]
    assert params(top["compose_system"]) == ["client_system"]
    source = path.read_text(encoding="utf-8")
    for attr in ("self.identity", "self.scores_are_odds", "self.mean_cost", "self.lam"):
        assert attr in source


# --------------------------------------------------------------------------- FakePicker


def test_fake_picker_is_deterministic_and_honest_about_its_hash():
    a, b = FakePicker(), FakePicker()
    for q in ("one", "two", "three", "four", ""):
        x = a.pick(q, max_tokens=None, client_system=None)
        y = b.pick(q, max_tokens=None, client_system=None)
        assert x == y
        assert x.request_sha256 == request_sha256(x.request_fields)
        assert x.ranked[0] == x.entry_id and x.alternatives == x.ranked[1:3]
        assert a.ranking(q)[0]["model"] == x.entry_id
    assert {a.pick(str(i), max_tokens=None, client_system=None).entry_id for i in range(40)} == {
        e.id for e in DEFAULT_ENTRIES
    }
    assert a.calls[0] == ("pick", "one") and ("ranking", "one") in a.calls


def test_fake_picker_options():
    fp = FakePicker(always="anthropic/claude-haiku-4.5@none", scores_are_odds=False)
    pick = fp.pick("anything", max_tokens=50, client_system="be brief")
    assert pick.entry_id == "anthropic/claude-haiku-4.5@none"
    assert pick.request_fields["max_tokens"] == 50
    assert pick.request_fields["provider"]["allow_fallbacks"] is False
    assert pick.scores_are_odds is False and fp.identity["scores_are_odds"] is False
    assert pick.system_prompt == HOUSE_PROMPT + "\n\nbe brief"
    # The entry's own fields are not changed by a pick.
    assert DEFAULT_ENTRIES[2].request["max_tokens"] == 16384
    big = fp.pick("anything", max_tokens=10**9, client_system=None)
    assert big.request_fields["max_tokens"] == 16384


def test_fake_picker_ranking_has_the_route_fixture_shape():
    want = json.loads((FIX / "web" / "route.json").read_text())["ranked"][0]
    for row in FakePicker().ranking("q"):
        assert list(row) == list(want)
        assert {k: type(v) for k, v in row.items()} == {k: type(v) for k, v in want.items()}


def test_the_pick_carries_the_entrys_measured_mean_output():
    """The larger of the menu's call and pick means, milli-tokens rounded up to tokens.
    It only sizes the reservation; the call sent is unchanged."""
    p, stub = picker()
    pick = p.pick("q", max_tokens=None, client_system=None)
    assert pick.mean_output_tokens == 2501 == p.entry_mean_output_tokens("b/small@none")
    assert pick.request_fields["max_tokens"] == MENU["b/small@none"]["max_tokens"]
    assert p.entry_mean_output_tokens("nobody/home@none") is None
    # A zero measurement is no measurement; no menu, no mean.
    stub.head = SimpleNamespace(menu=SimpleNamespace(entry=lambda e: SimpleNamespace(call_out=0)))
    assert p.entry_mean_output_tokens("b/small@none") is None
    stub.head = SimpleNamespace(menu=None)
    assert p.entry_mean_output_tokens("b/small@none") is None
    assert p.pick("q", max_tokens=None, client_system=None).mean_output_tokens is None
