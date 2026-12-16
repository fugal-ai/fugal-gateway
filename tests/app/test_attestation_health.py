"""/health's suppliers block shows a gated supplier's attestation state, and a problem
while the gate is installed but the supplier is not attested."""

from __future__ import annotations

from types import SimpleNamespace

from fugal_gateway.handlers.info import problems, suppliers_health


class Status:
    def snapshot(self) -> dict:
        return {"state": "ok", "problem": None, "price_problem": None}


def gw(attested: bool | None):
    gated = SimpleNamespace(supplier_status=Status())
    if attested is not None:
        gated.attestation_health = lambda: {
            "attested": attested,
            "pinned": attested,
            "verified_at": 1796300000 if attested else None,
            "checked_at": 1796300000,
            "last_reason": None if attested else "quote_unverifiable",
            "compose_hash": None,
        }
    return SimpleNamespace(
        suppliers={"saygm": gated, "engy": SimpleNamespace(supplier_status=Status())}
    )


def test_attested_shows_the_state_and_no_problem():
    block = suppliers_health(gw(True))
    assert block["saygm"]["attestation"]["attested"] is True
    assert "attestation_problem" not in block["saygm"] and "attestation" not in block["engy"]
    assert problems({}, block) == []


def test_gate_installed_but_not_attested_is_a_problem():
    block = suppliers_health(gw(False))
    assert block["saygm"]["attestation"]["last_reason"] == "quote_unverifiable"
    (sentence,) = problems({}, block)
    assert "attestation check of saygm is not fresh" in sentence


def test_no_gate_no_attestation_block():
    block = suppliers_health(gw(None))
    assert "attestation" not in block["saygm"] and problems({}, block) == []
