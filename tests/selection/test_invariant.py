"""The parity rule as a property.

For the auto product, over random suppliers, routes, records, tiers, health and picks:

- every returned route is the pinned route, or holds a passing, correctly signed record
  whose hash equals the pick's request hash;
- a record that is mock, fail, wrongly signed, signed by an unknown key, for another
  route or for another request hash never makes a route eligible;
- no returned route is for a different model than the pick's.

The worlds are deliberately careless: route ids collide, routes claim classes and
suppliers they do not belong to, routes call themselves pinned, and good records exist
for routes that sell another model. The oracle does not use the code under test: it
knows which records it wrote as genuine, and it re-verifies each signature itself.
"""

import base64
import json
import random
import tempfile

from hypothesis import HealthCheck, assume, event, given, settings
from hypothesis import strategies as st

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    SelectionInput,
    SupplierClass,
    TrustTier,
    canonical_json,
    request_sha256,
)
from fugal_gateway.selection.health import HealthRegistry
from fugal_gateway.selection.parity import FileParityIndex, record_path
from fugal_gateway.selection.router_pick import pinned_route
from fugal_gateway.selection.select import DefaultSelector

from .helpers import (
    AUTO,
    HOTKEY_A,
    HOTKEY_B,
    PUBLIC_KEYS,
    TRUSTED,
    TRUSTED_ID,
    UNTRUSTED,
    UNTRUSTED_ID,
    FakeSupplier,
    break_signature,
    make_pick,
    named,
    record_doc,
    route,
    signed,
)

MODELS = ["m/a", "m/b", "m/c"]
ROUTE_IDS = [f"r{i}" for i in range(14)]  # few enough ids that some collide
CAPS = ["tools", "stream", "vision"]
CLASSES = list(SupplierClass)
PROVIDERS = ["alpha", "beta", "gamma"]

GOOD = "good"
BAD_KINDS = [
    "mock",
    "fail",
    "mock_run_called_pass",
    "wrong_signature",
    "unknown_key",
    "unknown_key_claiming_ours",
    "fail_edited_to_pass",
    "for_another_route",
    "for_another_hash_copied_here",
    "for_another_hash_in_its_own_directory",
    "for_another_entry",
    "for_another_upstream_model",
]
PROPERTY = settings(max_examples=250, deadline=None, suppress_health_check=[HealthCheck.too_slow])


# --------------------------------------------------------------------------- strategies


@st.composite
def pick_fields(draw):
    fields = {
        "model": draw(st.sampled_from(MODELS)),
        "max_tokens": draw(st.sampled_from([1024, 4096, 32000])),
        "provider": {
            "order": draw(
                st.lists(st.sampled_from(PROVIDERS), min_size=1, max_size=3, unique=True)
            ),
            "allow_fallbacks": False,
        },
    }
    if draw(st.booleans()):
        fields["reasoning"] = {"effort": draw(st.sampled_from(["low", "high"]))}
    return fields


def sometimes(draw, one_in):
    """True about one time in ``one_in``; shrinks to False."""
    return draw(st.sampled_from([False] * (one_in - 1) + [True]))


@st.composite
def routes_for(draw, supplier_id, cls, honest, model):
    """Up to four routes, most of them for the pick's model. Unless ``honest``, now and
    then one lies about its class, its supplier, or being the pinned route."""
    out = []
    for _ in range(draw(st.integers(0, 4))):
        rcls, sid, pinned = cls, supplier_id, False
        if not honest:
            if sometimes(draw, 12):
                rcls = draw(st.sampled_from(CLASSES))
            if sometimes(draw, 12):
                sid = draw(st.sampled_from(["s0", "s1", "openrouter"]))
            pinned = sometimes(draw, 10)
        priced = draw(st.booleans())
        out.append(
            route(
                draw(st.sampled_from(ROUTE_IDS)),
                sid,
                rcls,
                product_id=draw(st.sampled_from([model] * 5 + [*MODELS, "fugal/auto"])),
                upstream_model=draw(st.sampled_from([*MODELS, "vendor-name"])),
                in_pico=draw(st.integers(0, 3)) * 1000 if priced else None,
                caps=draw(st.sets(st.sampled_from(CAPS))),
                pinned=pinned,
                hotkey=draw(st.sampled_from([HOTKEY_A, HOTKEY_B]))
                if rcls is SupplierClass.MINER
                else None,
                worker_id=draw(st.sampled_from([None, "w1", "w2"]))
                if rcls is SupplierClass.MINER
                else None,
            )
        )
    return out


@st.composite
def supplier_sets(draw, model, honest=False):
    sups = []
    if not sometimes(draw, 6):
        # Usually the pinned supplier exists; now and then it is configured as the wrong class.
        cls = SupplierClass.AGGREGATOR
        if not honest and sometimes(draw, 8):
            cls = draw(st.sampled_from(CLASSES))
        routes = draw(routes_for("openrouter", cls, honest, model))
        sups.append(FakeSupplier("openrouter", cls, routes))
    for i in range(draw(st.integers(0, 4))):
        cls = draw(st.sampled_from(CLASSES))
        sups.append(FakeSupplier(f"s{i}", cls, draw(routes_for(f"s{i}", cls, honest, model))))
    return sups


@st.composite
def requests(draw, pinned_id):
    """Everything about a request except the product and the pick, plus health state."""
    ids = [*ROUTE_IDS, pinned_id]
    return {
        "tier": draw(st.sampled_from(list(TrustTier))),
        # Most requests restrict little, so that routes survive to be judged by the rule.
        "need_caps": frozenset(
            draw(st.sets(st.sampled_from(CAPS), max_size=1)) if sometimes(draw, 4) else ()
        ),
        "allow_classes": draw(st.frozensets(st.sampled_from(CLASSES), max_size=len(CLASSES)))
        if sometimes(draw, 4)
        else None,
        "free_tier": sometimes(draw, 4),
        "affinity": draw(st.none() | st.sampled_from(ids)),
        "failed": draw(st.sets(st.sampled_from(ids), max_size=2)) if sometimes(draw, 3) else set(),
        "saturated": draw(st.sets(st.sampled_from(ids), max_size=3)),
        "seed": draw(st.integers(0, 2**32)),
        "fallbacks": draw(st.booleans()),
    }


def health_for(req):
    health = HealthRegistry(failure_threshold=1)
    for rid in sorted(req["failed"]):
        health.mark_failure(rid)
    for rid in sorted(req["saturated"]):
        health.mark_saturated(rid)
    if req["affinity"] is not None:
        health.set_affinity("conv", req["affinity"])
    return health


def selection_input(product, pick, req):
    return SelectionInput(
        product=product,
        pick=pick,
        tier=req["tier"],
        need_caps=req["need_caps"],
        allow_classes=req["allow_classes"],
        affinity_key="conv" if req["affinity"] is not None else None,
        free_tier=req["free_tier"],
    )


# --------------------------------------------------------------------------- records


def write_kind(root, pick, rid, kind, live):
    """Write one record of ``kind`` aimed at route ``rid``. Returns the (hash directory,
    route id) the file landed at. ``live`` is a route currently using that id, if any,
    so a genuine record describes the real route."""
    other_hash = request_sha256({**pick.request_fields, "max_tokens": 7})
    kw = {
        "request_hash": pick.request_sha256,
        "route_id": rid,
        "entry_id": pick.entry_id,
        "supplier_class": live.cls.value if live is not None else "maker",
        "upstream_model": live.upstream_model if live is not None else "m/a",
    }
    at = (pick.request_sha256, rid)
    if kind == GOOD:
        doc = signed(record_doc(**kw))
    elif kind == "mock":
        doc = signed(record_doc(**kw, verdict="mock", mode="mock"))
    elif kind == "fail":
        doc = signed(record_doc(**kw, verdict="fail", passed=False))
    elif kind == "mock_run_called_pass":
        doc = signed(record_doc(**kw, mode="mock"))
    elif kind == "wrong_signature":
        doc = break_signature(signed(record_doc(**kw)))
    elif kind == "unknown_key":
        doc = signed(record_doc(**kw), UNTRUSTED, UNTRUSTED_ID)
    elif kind == "unknown_key_claiming_ours":
        doc = signed(record_doc(**kw), UNTRUSTED, TRUSTED_ID)
    elif kind == "fail_edited_to_pass":
        doc = signed(record_doc(**kw, verdict="fail", passed=False))
        doc["verdict"] = "pass"
        doc["test"]["passed"] = True
    elif kind == "for_another_route":
        doc = signed(record_doc(**{**kw, "route_id": "someone-else"}))
    elif kind == "for_another_hash_copied_here":
        doc = signed(record_doc(**{**kw, "request_hash": other_hash}))
    elif kind == "for_another_hash_in_its_own_directory":
        doc = signed(record_doc(**{**kw, "request_hash": other_hash}))
        at = (other_hash, rid)
    elif kind == "for_another_entry":
        doc = signed(record_doc(**{**kw, "entry_id": "not-this-entry"}))
    elif kind == "for_another_upstream_model":
        doc = signed(record_doc(**{**kw, "upstream_model": "retired-model"}))
    else:  # pragma: no cover
        raise AssertionError(kind)
    path = record_path(root, *at)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json(doc))
    return at


def independently_verified_pass(root, pick, rid):
    """Read the record for (pick, rid) off disk and check it by hand, with nothing from
    the parity module but the path rule."""
    path = record_path(root, pick.request_sha256, rid)
    if not path.is_file():
        return False
    doc = json.loads(path.read_bytes())
    sig = doc.get("signature") or {}
    body = {k: v for k, v in doc.items() if k != "signature"}
    try:
        TRUSTED.public_key().verify(base64.b64decode(sig.get("ed25519", "")), canonical_json(body))
    except Exception:
        return False
    return (
        sig.get("key_id") == TRUSTED_ID
        and doc["verdict"] == "pass"
        and doc["entry_request_sha256"] == pick.request_sha256
        and doc["entry_request_sha256"] == request_sha256(pick.request_fields)
        and doc["route"]["route_id"] == rid
    )


def all_routes(suppliers):
    return [r for s in suppliers for r in s.routes()]


def check_hard_drops(out, req, health):
    for r in out:
        assert req["tier"].admits(r)
        assert req["allow_classes"] is None or r.cls in req["allow_classes"]
        assert req["need_caps"] <= r.caps
        assert not (req["free_tier"] and r.cls is SupplierClass.MINER)
        assert health.healthy(r.route_id)
    assert len({r.route_id for r in out}) == len(out)
    workers = [(r.miner_hotkey, r.worker_id) for r in out if r.cls is SupplierClass.MINER]
    assert len(set(workers)) == len(workers)
    # Saturated routes are a suffix of the result (the pinned fallback may follow them).
    flags = [health.saturated(r.route_id) for r in out if not r.pinned]
    assert flags == sorted(flags)


# --------------------------------------------------------------------------- the invariant


@PROPERTY
@given(data=st.data())
def test_auto_returns_only_the_pinned_route_or_routes_with_a_genuine_record(data):
    pick = make_pick(data.draw(pick_fields(), label="pick"), entry_id="entry@x")
    model = pick.request_fields["model"]
    suppliers = data.draw(supplier_sets(model), label="suppliers")
    live = {}
    for r in all_routes(suppliers):
        live.setdefault(r.route_id, r)
    pinned = pinned_route(pick, product_id=AUTO.id, caps=AUTO.caps)
    req = data.draw(requests(pinned.route_id), label="request")
    writes = data.draw(
        st.lists(
            st.tuples(
                # Mostly aimed at routes that exist, sometimes at ids nobody offers.
                st.sampled_from(sorted(live) * 3 + ROUTE_IDS),
                # Half the records are genuine, so the rule is tested on routes that
                # really are eligible as well as on ones that are not.
                st.sampled_from([GOOD] * len(BAD_KINDS) + BAD_KINDS),
            ),
            max_size=10,
        ),
        label="records",
    )

    with tempfile.TemporaryDirectory() as root:
        final = {}  # (hash directory, route id) -> kind of the file now there
        for rid, kind in writes:
            final[write_kind(root, pick, rid, kind, live.get(rid))] = kind
        genuine = {
            rid for (h, rid), kind in final.items() if kind == GOOD and h == pick.request_sha256
        }

        health = health_for(req)
        sel = DefaultSelector(
            suppliers,
            FileParityIndex(root, PUBLIC_KEYS, reload_interval_s=0),
            health,
            random.Random(req["seed"]),
            auto_parity_fallbacks=req["fallbacks"],
        )
        out = sel.select(selection_input(AUTO, pick, req))

        for r in out:
            if r == pinned:
                continue
            # 1. Not the pinned route, so it must hold a genuine record for this request.
            assert r.route_id in genuine, (r.route_id, final)
            assert independently_verified_pass(root, pick, r.route_id)
            # 2. Never another model.
            assert r.product_id == model
            # 3. A supplier cannot call its own route pinned.
            assert not r.pinned
            assert r.route_id != pinned.route_id

    # Reported by --hypothesis-show-statistics: how often the rule had something to admit.
    event(f"parity routes returned: {min(sum(r != pinned for r in out), 2)}")
    event(f"pinned route returned: {pinned in out}")

    # The pinned route is the selector's own, exactly, and only where it can be called.
    for r in out:
        if r.pinned or r.route_id == pinned.route_id:
            assert r == pinned
    if pinned in out:
        assert pinned.upstream_model == model and pinned.supplier_id == "openrouter"
        assert out.index(pinned) in (0, len(out) - 1)
        assert any(
            s.supplier_id == "openrouter" and s.cls is SupplierClass.AGGREGATOR for s in suppliers
        )
    if not req["fallbacks"]:
        assert len(out) <= 2 and (len(out) < 2 or out[1] == pinned)
    check_hard_drops(out, req, health)


@PROPERTY
@given(data=st.data())
def test_bad_records_alone_never_admit_anything(data):
    """The same worlds with no genuine record at all: the answer is the pinned route or
    nothing, whatever else is on disk."""
    pick = make_pick(data.draw(pick_fields(), label="pick"), entry_id="entry@x")
    suppliers = data.draw(supplier_sets(pick.request_fields["model"]), label="suppliers")
    live = {}
    for r in all_routes(suppliers):
        live.setdefault(r.route_id, r)
    pinned = pinned_route(pick, product_id=AUTO.id, caps=AUTO.caps)
    req = data.draw(requests(pinned.route_id), label="request")
    writes = data.draw(
        st.lists(
            st.tuples(st.sampled_from(sorted(live) * 3 + ROUTE_IDS), st.sampled_from(BAD_KINDS)),
            max_size=12,
        ),
        label="records",
    )
    with tempfile.TemporaryDirectory() as root:
        for rid, kind in writes:
            write_kind(root, pick, rid, kind, live.get(rid))
        sel = DefaultSelector(
            suppliers,
            FileParityIndex(root, PUBLIC_KEYS, reload_interval_s=0),
            health_for(req),
            random.Random(req["seed"]),
        )
        out = sel.select(selection_input(AUTO, pick, req))
    event(f"bad records on disk: {min(len(writes), 3)}")
    event(f"pinned route returned: {pinned in out}")
    assert out in ([], [pinned])


@PROPERTY
@given(data=st.data())
def test_a_genuine_record_does_admit_its_route(data):
    """The other direction, so the invariant is not satisfied by admitting nothing: in an
    honest world a route for the pick's model with a genuine record IS returned, unless a
    hard drop removes it or its worker has a cheaper route."""
    pick = make_pick(data.draw(pick_fields(), label="pick"), entry_id="entry@x")
    model = pick.request_fields["model"]
    suppliers = data.draw(supplier_sets(model, honest=True), label="suppliers")
    routes = all_routes(suppliers)
    by_id = {}
    for r in routes:
        by_id.setdefault(r.route_id, []).append(r)
    unique = [rs[0] for rs in by_id.values() if len(rs) == 1 and rs[0].product_id == model]
    assume(unique)
    target = data.draw(st.sampled_from(unique), label="target")
    menu = PriceRow(in_pico=10**12, out_pico=10**12)
    pinned = pinned_route(pick, product_id=AUTO.id, caps=AUTO.caps, price=menu)
    req = data.draw(requests(pinned.route_id), label="request")

    with tempfile.TemporaryDirectory() as root:
        write_kind(root, pick, target.route_id, GOOD, target)
        health = health_for(req)
        sel = DefaultSelector(
            suppliers,
            FileParityIndex(root, PUBLIC_KEYS, reload_interval_s=0),
            health,
            random.Random(req["seed"]),
            # A menu price above every route's: a miner route is never refused for price.
            pinned_price=lambda _pick: menu,
        )
        out = sel.select(selection_input(AUTO, pick, req))

    survives = (
        req["tier"].admits(target)
        and (req["allow_classes"] is None or target.cls in req["allow_classes"])
        and req["need_caps"] <= target.caps
        and not (req["free_tier"] and target.cls is SupplierClass.MINER)
        and health.healthy(target.route_id)
        # A miner serves a pick only with a price row at or below the menu price.
        and not (target.cls is SupplierClass.MINER and target.price is None)
    )
    event(f"target admitted: {survives}")
    assert set(out) <= {target, pinned}
    assert (target in out) == survives


# --------------------------------------------------------------------------- the hash


def _mutate(draw, fields):
    """Change exactly one pinned request field to a different value."""
    out = json.loads(json.dumps(fields))
    which = draw(
        st.sampled_from(["model", "max_tokens", "reasoning", "provider.order", "allow_fallbacks"])
    )
    if which == "model":
        out["model"] = draw(st.sampled_from([m for m in MODELS if m != fields["model"]]))
    elif which == "max_tokens":
        out["max_tokens"] = draw(st.integers(1, 64000).filter(lambda n: n != fields["max_tokens"]))
    elif which == "reasoning":
        options = [None, {"effort": "low"}, {"effort": "high"}, {"max_tokens": 2048}]
        new = draw(st.sampled_from([o for o in options if o != fields.get("reasoning")]))
        out.pop("reasoning", None)
        if new is not None:
            out["reasoning"] = new
    elif which == "provider.order":
        orders = st.lists(st.sampled_from(PROVIDERS), min_size=1, max_size=3, unique=True)
        out["provider"]["order"] = draw(orders.filter(lambda o: o != fields["provider"]["order"]))
    else:
        out["provider"]["allow_fallbacks"] = True
    return which, out


@PROPERTY
@given(data=st.data())
def test_changing_any_pinned_field_changes_the_hash_and_voids_the_record(data):
    fields = data.draw(pick_fields(), label="fields")
    which, changed_fields = _mutate(data.draw, fields)
    before = make_pick(fields, entry_id="entry@x")
    after = make_pick(changed_fields, entry_id="entry@x")
    assert before.request_sha256 != after.request_sha256, which

    # A maker sells both models, so only the hash can be what drops it afterwards.
    maker = FakeSupplier(
        "maker",
        SupplierClass.MAKER,
        [
            route("before", "maker", SupplierClass.MAKER, product_id=fields["model"], in_pico=1),
            route(
                "after", "maker", SupplierClass.MAKER, product_id=changed_fields["model"], in_pico=1
            ),
        ],
    )
    suppliers = [FakeSupplier("openrouter", SupplierClass.AGGREGATOR), maker]
    with tempfile.TemporaryDirectory() as root:
        for r in maker.routes():
            write_kind(root, before, r.route_id, GOOD, r)
        sel = DefaultSelector(
            suppliers,
            FileParityIndex(root, PUBLIC_KEYS, reload_interval_s=0),
            HealthRegistry(),
            random.Random(0),
        )
        ask = {"tier": TrustTier.ALL}
        old = sel.select(SelectionInput(product=AUTO, pick=before, **ask))
        new = sel.select(SelectionInput(product=AUTO, pick=after, **ask))
    assert [r.route_id for r in old if not r.pinned] == (
        ["before"]
        if which == "model"
        else sorted(["before", "after"], key=[r.route_id for r in old].index)
    )
    assert new == [pinned_route(after, product_id=AUTO.id, caps=AUTO.caps)]


# --------------------------------------------------------------------------- named models


@PROPERTY
@given(data=st.data())
def test_named_model_returns_exactly_the_surviving_routes_for_the_product(data):
    product = named(data.draw(st.sampled_from(MODELS), label="product"))
    suppliers = data.draw(supplier_sets(product.id), label="suppliers")
    req = data.draw(requests("unused"), label="request")
    health = health_for(req)
    sel = DefaultSelector(suppliers, _NoParity(), health, random.Random(req["seed"]))
    out = sel.select(selection_input(product, None, req))

    # An oracle written without the selector: honest, uniquely named routes for the
    # product that pass every hard drop.
    counts = {}
    for s in suppliers:
        for r in s.routes():
            if r.supplier_id == s.supplier_id and r.cls == s.cls:
                counts.setdefault(r.route_id, []).append(r)
    expect = [
        rs[0]
        for rs in counts.values()
        if len(rs) == 1
        and rs[0].product_id == product.id
        and req["tier"].admits(rs[0])
        and (req["allow_classes"] is None or rs[0].cls in req["allow_classes"])
        and req["need_caps"] <= rs[0].caps
        and not (req["free_tier"] and rs[0].cls is SupplierClass.MINER)
        and health.healthy(rs[0].route_id)
    ]
    event(f"routes returned: {min(len(out), 3)}")
    assert set(out) <= set(expect)
    not_miner = {r for r in expect if r.cls is not SupplierClass.MINER}
    assert not_miner <= set(out)
    workers = {(r.miner_hotkey, r.worker_id) for r in expect if r.cls is SupplierClass.MINER}
    assert {(r.miner_hotkey, r.worker_id) for r in out if r.cls is SupplierClass.MINER} == workers
    check_hard_drops(out, req, health)
    # Affinity first when its route made the cut and is not saturated.
    want = req["affinity"]
    if want is not None and any(r.route_id == want for r in out) and not health.saturated(want):
        assert out[0].route_id == want


class _NoParity:
    def eligible(self, entry_request_sha256, route_id):
        return None
