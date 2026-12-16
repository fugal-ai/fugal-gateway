"""Real attestation refuses to start without dcap-qvl at the subnet's pin (testnet rehearsal
R3, 2026-12-03: control --check passed while every miner registration was HTTP 500 because
the control venv lacked it)."""

from __future__ import annotations

import pathlib
import sys
import types

import pytest

from fugal_gateway.registry import attest
from fugal_gateway.registry.attest import (
    DCAP_QVL_PIN,
    AttestationConfigError,
    _load_subnet_blocks,
    check_dcap_qvl,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]


def fake_subnet(monkeypatch):
    verify = types.ModuleType("fugal_subnet.tee.verify")
    for name in attest._BLOCKS:
        setattr(verify, name, object())
    provision = types.ModuleType("fugal_subnet.tee.provision")
    provision.operator_tpm_chain = object()
    tee = types.ModuleType("fugal_subnet.tee")
    tee.verify, tee.provision = verify, provision
    pkg = types.ModuleType("fugal_subnet")
    pkg.tee = tee
    for name, mod in (
        ("fugal_subnet", pkg),
        ("fugal_subnet.tee", tee),
        ("fugal_subnet.tee.verify", verify),
        ("fugal_subnet.tee.provision", provision),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


def test_without_dcap_qvl_the_subnet_blocks_refuse_with_a_sentence(monkeypatch):
    fake_subnet(monkeypatch)
    monkeypatch.setitem(sys.modules, "dcap_qvl", None)  # import fails
    with pytest.raises(AttestationConfigError, match="needs dcap-qvl==0.6.3"):
        _load_subnet_blocks()


def test_the_wrong_dcap_qvl_version_is_refused(monkeypatch):
    monkeypatch.setitem(sys.modules, "dcap_qvl", types.ModuleType("dcap_qvl"))
    monkeypatch.setattr("importlib.metadata.version", lambda name: "0.7.0")
    with pytest.raises(AttestationConfigError, match="dcap-qvl is 0.7.0"):
        check_dcap_qvl()
    monkeypatch.setattr("importlib.metadata.version", lambda name: DCAP_QVL_PIN)
    check_dcap_qvl()  # the pin: fine


def test_control_check_fails_clearly_without_it(monkeypatch, tmp_path):
    """The real verifier is made ready at start (control.py), so --check stops there."""
    from fugal_gateway.registry.attest import TdxAttestationVerifier

    fake_subnet(monkeypatch)
    monkeypatch.setitem(sys.modules, "dcap_qvl", None)
    v = TdxAttestationVerifier(["a" * 64 + ":" + "b" * 64], pccs_url="https://pccs.example")
    with pytest.raises(AttestationConfigError, match="dcap-qvl"):
        v.ensure_ready()


def test_the_requirements_file_pins_the_same_version():
    lines = [
        line.strip()
        for line in (ROOT / "deploy" / "requirements-attest.txt").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert lines == [f"dcap-qvl=={DCAP_QVL_PIN}"]
