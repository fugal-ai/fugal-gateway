"""Attestation: the binding, the mock's limits, and the real verifier's composition.

The real verifier's building blocks live in the subnet package, which is not installed
here. ``Blocks`` below stands in for them, so these tests prove the ORDER and the
handling of each outcome, not the cryptography: no real quote, TPM envelope, DCAP
collateral or event log is ever verified in this suite.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fugal_gateway.chain.reader import FINNEY_GENESIS
from fugal_gateway.registry import (
    AttestationConfigError,
    AttestationSubject,
    MockAttestationVerifier,
    TdxAttestationVerifier,
)
from fugal_gateway.registry import attest as A
from tests.fakes.chain import ChainDown, FakeChain
from tests.fakes.relay import FakeRelay, FakeRelayNet, TestMiner
from tests.registry.conftest import M_OK

BASE = "1a" * 32
COMPOSE = "2b" * 32
RTMR3 = "3c" * 48


def subject_for(relay: FakeRelay) -> AttestationSubject:
    return AttestationSubject(
        hotkey=relay.hotkey,
        endpoint=relay.endpoint,
        td_pubkey=relay.td_pubkey,
        tls_spki_sha256=relay.tls_spki_sha256,
        providers=tuple((p["provider"], tuple(p["slots"])) for p in relay.providers()),
        targets={p["provider"]: p["target"] for p in relay.providers() if "target" in p},
    )


@pytest.fixture
def relay():
    return FakeRelay(hotkey=TestMiner(seed=1).address)


@pytest.fixture
def mock():
    return MockAttestationVerifier(FakeChain())


# ------------------------------------------------------------------ the mock verifier


async def test_mock_accepts_a_correct_binding(relay, mock):
    result = await mock.verify(subject_for(relay), FakeRelayNet(relay))
    assert result.ok and result.mock
    assert result.relay_version == "fake-relay/1"


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("hotkey", A.R_BIND_HOTKEY),
        ("td_pubkey", A.R_BIND_TD),
        ("tls_spki_sha256", A.R_BIND_TLS),
    ],
)
async def test_binding_that_names_another_key_is_refused(relay, mock, field, reason):
    """The mock skips the quote, never the binding."""
    subject = subject_for(relay)
    relay.bad_binding = field
    result = await mock.verify(subject, FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, reason)
    # A relay that names the expected value but bound another one is caught by
    # recomputing report_data from what the gateway holds.
    relay.binding_honest = False
    result = await mock.verify(subject, FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, A.R_REPORT_DATA)


async def test_registration_claiming_another_miners_relay_is_refused(relay, mock):
    """A second hotkey cannot register a relay whose attestation names the first."""
    thief = TestMiner(seed=2)
    subject = AttestationSubject(
        hotkey=thief.address,
        endpoint=relay.endpoint,
        td_pubkey=relay.td_pubkey,
        tls_spki_sha256=relay.tls_spki_sha256,
    )
    result = await mock.verify(subject, FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, A.R_BIND_HOTKEY)


async def test_every_challenge_uses_a_fresh_nonce(relay, mock):
    net = FakeRelayNet(relay)
    for _ in range(5):
        assert (await mock.verify(subject_for(relay), net)).ok
    assert len(set(relay.nonces)) == 5
    assert all(len(n) == 2 * A.NONCE_BYTES for n in relay.nonces)


async def test_reused_nonce_is_refused(relay, mock):
    """An answer made for an earlier challenge does not satisfy a new one."""
    net = FakeRelayNet(relay)
    assert (await mock.verify(subject_for(relay), net)).ok
    relay.replay_nonce = True
    result = await mock.verify(subject_for(relay), net)
    assert (result.ok, result.reason) == (False, A.R_NONCE)


@pytest.mark.parametrize(
    "genesis",
    [FINNEY_GENESIS, FINNEY_GENESIS.upper().replace("0X", "0x"), FINNEY_GENESIS[2:]],
)
def test_mock_refuses_to_exist_on_finney(genesis):
    with pytest.raises(AttestationConfigError, match="finney"):
        MockAttestationVerifier(FakeChain(genesis=genesis))


def test_mock_refuses_when_the_chain_cannot_be_read():
    chain = FakeChain()
    chain.fail("genesis_hash")
    with pytest.raises(ChainDown):
        MockAttestationVerifier(chain)


async def test_unreachable_relay(relay, mock):
    relay.down = True
    result = await mock.verify(subject_for(relay), FakeRelayNet(relay))
    assert (result.ok, result.reason, result.unverifiable) == (False, A.R_UNREACHABLE, False)


async def test_changed_tls_key_fails_the_pinned_connection(relay, mock):
    subject = subject_for(relay)
    relay.rotate_tls()
    result = await mock.verify(subject, FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, A.R_TLS_PIN)


async def test_malformed_info_is_refused(relay, mock):
    relay.relay_version = 7  # type: ignore[assignment]  # breaks the schema
    result = await mock.verify(subject_for(relay), FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, A.R_BAD_INFO)


async def test_registered_slots_must_be_on_the_relay(relay, mock):
    relay.hide_slots = True
    result = await mock.verify(subject_for(relay), FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, A.R_SLOTS)


# ------------------------------------------------------------------ the real verifier


class Blocks:
    """Stand-ins for the subnet's functions, with the real signatures. Each records that
    it ran, so a test can read the order back."""

    class CollateralUnavailable(Exception):
        pass

    def __init__(self, **over):
        self.calls: list[str] = []
        self.events: list | None = [{"imr": 3}]
        self.debug = False
        self.dcap: object = True
        self.measured = BASE
        self.replayed = RTMR3
        self.compose = COMPOSE
        self.report_data: bytes | None = None
        self.raise_in: dict[str, Exception] = {}
        self.pccs_urls: list = []
        self.extra_certs: list = []
        self.lenient_approved = False
        self.operator_chain: list[bytes] = []  # what operator_tpm_chain builds
        self.chain_blobs: list[bytes] = []  # the blobs it was asked about
        self.__dict__.update(over)

    def operator_tpm_chain(self, blob):
        # Not a recorded step: it is the fallback only, so ORDER stays the quote checks.
        self.chain_blobs.append(blob)
        if "chain" in self.raise_in:
            raise self.raise_in["chain"]
        return list(self.operator_chain)

    def _step(self, name: str) -> None:
        self.calls.append(name)
        if name in self.raise_in:
            raise self.raise_in[name]

    def parse_approved(self, entries, require_app=False):
        out: dict[str, set[str]] = {}
        for entry in entries:
            base, _, app = str(entry).partition(":")
            if require_app and not app and not self.lenient_approved:
                raise ValueError("bare base")
            out.setdefault(base, set())
            if app:
                out[base].add(app)
        return out

    def unwrap_attestation(self, blob, extra_certs=None):
        self._step("unwrap")
        self.extra_certs.append(extra_certs)
        return blob, self.events

    def parse_quote(self, quote_bytes):
        self._step("parse")
        return SimpleNamespace(rtmr3=RTMR3, raw=quote_bytes)

    def td_is_debug(self, quote):
        self._step("debug")
        return self.debug

    def verify_dcap(self, quote_bytes, pccs_url=None, budget=None, now=None):
        self._step("dcap")
        self.pccs_urls.append(pccs_url)
        return self.dcap

    def measurement_id(self, quote):
        self._step("measurement")
        return self.measured

    def replay_event_log(self, events, imr=3):
        self._step("replay")
        assert imr == 3
        return self.replayed, {"compose-hash": bytes.fromhex(self.compose)}

    def extract_report_data(self, quote_bytes):
        self._step("report_data")
        return self.report_data if self.report_data is not None else quote_bytes[-64:]


ORDER = ["unwrap", "parse", "debug", "dcap", "measurement", "replay", "report_data"]
EXPECTED = bytes(range(64))
QUOTE = {"kind": "tdx", "quote": (b"\x04\x00" + b"q" * 30 + EXPECTED).hex()}


def tdx(blocks: Blocks, approved=(f"{BASE}:{COMPOSE}",), **kw) -> TdxAttestationVerifier:
    v = TdxAttestationVerifier(approved, blocks=blocks, **kw)
    v.ensure_ready()
    return v


def test_quote_checks_run_in_the_specified_order():
    blocks = Blocks()
    result = tdx(blocks, pccs_url="https://pccs.test")._verify_quote(QUOTE, EXPECTED)
    assert result.ok
    assert blocks.calls == ORDER
    assert (result.measurement, result.compose_hash) == (BASE, COMPOSE)
    assert blocks.pccs_urls == ["https://pccs.test"]


@pytest.mark.parametrize(
    ("change", "reason", "ran"),
    [
        ({"raise_in": {"unwrap": ValueError("tpm")}}, A.R_ENVELOPE, 1),
        ({"raise_in": {"parse": ValueError("short")}}, A.R_QUOTE, 2),
        ({"debug": True}, A.R_DEBUG, 3),
        ({"dcap": False}, A.R_DCAP, 4),
        ({"raise_in": {"dcap": RuntimeError("bad sig")}}, A.R_DCAP, 4),
        ({"measured": "ff" * 32}, A.R_MEASUREMENT, 5),
        ({"events": None}, A.R_NO_EVENT_LOG, 5),
        ({"events": []}, A.R_NO_EVENT_LOG, 5),
        ({"raise_in": {"replay": ValueError("digest")}}, A.R_EVENT_LOG, 6),
        ({"replayed": "00" * 48}, A.R_RTMR, 6),
        ({"compose": "ff" * 32}, A.R_COMPOSE, 6),
        ({"report_data": b"\x00" * 64}, A.R_QUOTE_REPORT_DATA, 7),
    ],
)
def test_each_quote_check_refuses_and_stops(change, reason, ran):
    blocks = Blocks(**change)
    result = tdx(blocks)._verify_quote(QUOTE, EXPECTED)
    assert (result.ok, result.reason, result.unverifiable) == (False, reason, False)
    assert blocks.calls == ORDER[:ran]  # nothing after the failed check ran


@pytest.mark.parametrize(
    ("step", "reason"),
    [
        ("unwrap", A.R_ENVELOPE),
        ("parse", A.R_QUOTE),
        ("debug", A.R_QUOTE),
        ("dcap", A.R_DCAP),
        ("measurement", A.R_QUOTE),
        ("replay", A.R_EVENT_LOG),
        ("report_data", A.R_QUOTE),
    ],
)
@pytest.mark.parametrize("exc", [KeyError("k"), TypeError("t"), IndexError("i"), RuntimeError()])
def test_an_unexpected_exception_from_any_step_is_a_verdict_not_a_crash(step, reason, exc):
    """Whatever a relay's bytes make a building block raise, the verifier answers."""
    blocks = Blocks(raise_in={step: exc})
    result = tdx(blocks)._verify_quote(QUOTE, EXPECTED)
    assert (result.ok, result.reason, result.unverifiable) == (False, reason, False)


def test_dcap_must_say_true():
    for answer in (None, 1, "yes", object()):
        result = tdx(Blocks(dcap=answer))._verify_quote(QUOTE, EXPECTED)
        assert (result.ok, result.reason) == (False, A.R_DCAP)


def test_collateral_outage_is_not_a_verdict_on_the_relay():
    blocks = Blocks()
    blocks.raise_in["dcap"] = blocks.CollateralUnavailable("pccs down")
    result = tdx(blocks)._verify_quote(QUOTE, EXPECTED)
    assert (result.ok, result.reason, result.unverifiable) == (False, A.R_COLLATERAL, True)


def test_missing_dcap_library_is_a_configuration_error():
    blocks = Blocks(raise_in={"dcap": ImportError("dcap_qvl")})
    with pytest.raises(AttestationConfigError):
        tdx(blocks)._verify_quote(QUOTE, EXPECTED)


@pytest.mark.parametrize(
    "attestation",
    [
        {"kind": "mock"},
        {},
        {"kind": "tdx"},
        {"kind": "tdx", "quote": "not hex"},
        {"kind": "tdx", "quote": "00", "tpm_intermediates": "00"},
        {"kind": "tdx", "quote": "00", "tpm_intermediates": ["zz"]},
        {"kind": "tdx", "quote": "00", "tpm_intermediates": ["00"] * 9},
    ],
)
def test_real_verifier_refuses_anything_that_is_not_a_tdx_quote(attestation):
    blocks = Blocks()
    result = tdx(blocks)._verify_quote(attestation, EXPECTED)
    assert not result.ok
    assert result.reason in (A.R_NOT_TDX, A.R_ENVELOPE)
    assert blocks.calls == []


def test_tpm_intermediates_reach_the_unwrap_step():
    blocks = Blocks()
    att = {**QUOTE, "tpm_intermediates": ["0a0b", "0c"]}
    assert tdx(blocks)._verify_quote(att, EXPECTED).ok
    assert blocks.extra_certs == [[b"\x0a\x0b", b"\x0c"]]
    assert blocks.chain_blobs == []  # supplied intermediates: the fallback is not asked


def test_without_intermediates_the_operator_chain_is_built():
    """A relay sends no tpm_intermediates; the chain comes from operator_tpm_chain."""
    blocks = Blocks(operator_chain=[b"\x01\x02", b"\x03"])
    assert tdx(blocks)._verify_quote(QUOTE, EXPECTED).ok
    assert blocks.chain_blobs == [bytes.fromhex(QUOTE["quote"])]
    assert blocks.extra_certs == [[b"\x01\x02", b"\x03"]]


def test_an_empty_or_broken_operator_chain_unwraps_as_before():
    blocks = Blocks()
    assert tdx(blocks)._verify_quote(QUOTE, EXPECTED).ok
    assert blocks.extra_certs == [None]
    blocks = Blocks(raise_in={"chain": ValueError("bad blob")})
    assert tdx(blocks)._verify_quote(QUOTE, EXPECTED).ok
    assert blocks.extra_certs == [None]
    blocks = Blocks(raise_in={"chain": ImportError("no cryptography")})
    with pytest.raises(AttestationConfigError):
        tdx(blocks)._verify_quote(QUOTE, EXPECTED)


def test_bare_base_is_refused_when_the_list_is_loaded():
    with pytest.raises(AttestationConfigError, match="approved relay list"):
        tdx(Blocks(), approved=[BASE])
    with pytest.raises(AttestationConfigError, match="empty"):
        tdx(Blocks(), approved=[])


def test_bare_base_is_refused_again_at_use():
    """Even if the list parser let one through, a base with no compose hash approves
    nothing."""
    blocks = Blocks(lenient_approved=True)
    result = tdx(blocks, approved=[BASE])._verify_quote(QUOTE, EXPECTED)
    assert (result.ok, result.reason) == (False, A.R_BARE_BASE)
    assert "replay" not in blocks.calls


def test_real_verifier_needs_the_subnet_package():
    """The subnet package is not installed in this environment, so the real verifier
    cannot start here. That is the configuration error an operator would see."""
    try:
        import fugal_subnet  # noqa: F401
    except ImportError:
        with pytest.raises(AttestationConfigError, match="subnet package"):
            TdxAttestationVerifier([f"{BASE}:{COMPOSE}"]).ensure_ready()
    else:
        pytest.skip("the subnet package is installed; the lazy import would succeed")


async def test_real_verifier_end_to_end_with_stand_ins(relay):
    """The whole ``verify`` path: fetch, binding, then the quote, whose report_data must
    be the value computed from the gateway's own nonce."""
    relay.attestation = dict(QUOTE)
    blocks = Blocks()
    blocks.extract_report_data = lambda q: (
        blocks.calls.append("report_data") or bytes.fromhex(relay.last_info["report_data"])
    )
    verifier = tdx(blocks)
    result = await verifier.verify(subject_for(relay), FakeRelayNet(relay))
    assert result.ok and not result.mock
    assert blocks.calls == ORDER
    assert (result.measurement, result.compose_hash) == (BASE, COMPOSE)

    # A genuine quote made for another nonce (an old one) is refused by the last check.
    stale = bytes.fromhex(relay.last_info["report_data"])
    blocks.calls.clear()
    blocks.extract_report_data = lambda q: stale
    result = await verifier.verify(subject_for(relay), FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, A.R_QUOTE_REPORT_DATA)

    # A mock-form answer never passes the real verifier.
    relay.attestation = {"kind": "mock"}
    result = await verifier.verify(subject_for(relay), FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, A.R_NOT_TDX)


async def test_binding_is_checked_before_any_quote_work(relay):
    relay.attestation = dict(QUOTE)
    relay.bad_binding = "hotkey"
    blocks = Blocks()
    result = await tdx(blocks).verify(subject_for(relay), FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, A.R_BIND_HOTKEY)
    assert blocks.calls == []


# ------------------------------------------------------------------ refresh on a timer


async def test_failed_refresh_suspends_and_restoration_needs_m_checks(world):
    await world.make_active()
    assert world.worker()["state"] == "active"
    first_nonce_count = len(world.relay.nonces)

    # Not due yet: nothing is fetched.
    await world.registry.refresh_attestations(world.clock.t)
    assert len(world.relay.nonces) == first_nonce_count

    world.relay.bad_binding = "tls_spki_sha256"
    world.clock.advance(world.registry.config.attest_interval_s)
    assert await world.registry.refresh_attestations(world.clock.t) == 1
    assert len(set(world.relay.nonces)) == first_nonce_count + 1  # a new nonce each time
    worker = world.worker()
    assert worker["state"] == "suspended"
    assert worker["reason"] == "attestation_failed:binding_names_another_tls_key"
    assert world.registry.build_snapshot()["workers"] == []
    assert world.the_offer()["eligible"] is False

    # The relay is fixed and attests again: still not served until M checks pass.
    world.relay.bad_binding = None
    world.clock.advance(world.registry.config.attest_interval_s)
    await world.registry.refresh_attestations(world.clock.t)
    worker = world.worker()
    assert (worker["state"], worker["reason"]) == ("pending", "health_probation")
    await world.probes(M_OK - 1)
    assert world.worker()["state"] == "pending"
    await world.probes(1)
    assert world.worker()["state"] == "active"


async def test_attestation_that_could_not_be_judged_does_not_suspend_but_ages_out(world):
    await world.make_active()

    class Unjudged:
        mock = True

        async def verify(self, subject, http):
            return A.AttestationResult(ok=False, reason=A.R_COLLATERAL, unverifiable=True)

    world.registry.verifier = Unjudged()
    world.clock.advance(world.registry.config.attest_interval_s)
    await world.registry.refresh_attestations(world.clock.t)
    await world.probes(1)
    assert world.worker()["state"] == "active"
    world.clock.advance(world.registry.config.attest_max_age_s)
    await world.registry.refresh_chain(world.clock.t)  # the chain is fine; only the
    await world.registry.refresh_attestations(world.clock.t)  # attestation has aged
    assert world.worker()["reason"] == "attestation_stale"
    assert world.registry.build_snapshot()["workers"] == []


async def test_registration_while_attestation_cannot_be_judged_is_accepted_as_pending(world):
    class Unjudged:
        mock = True

        async def verify(self, subject, http):
            return A.AttestationResult(ok=False, reason=A.R_COLLATERAL, unverifiable=True)

    real = world.registry.verifier
    world.registry.verifier = Unjudged()
    resp = await world.register()
    assert resp.status_code == 202
    worker = resp.json()["worker"]
    assert (worker["state"], worker["reason"]) == ("pending", "attestation_pending")
    assert world.registry.build_snapshot()["workers"] == []
    # The timer tries again, and then it verifies.
    world.registry.verifier = real
    world.clock.advance(world.registry.config.attest_interval_s)
    await world.registry.refresh_attestations(world.clock.t)
    assert world.worker()["attestation"]["state"] == "ok"


async def test_one_workers_verifier_crash_does_not_stop_the_refresh_of_the_others(world):
    await world.make_active()
    second = world.net.add(FakeRelay(hotkey=world.miner.address, endpoint="https://relay-2.test"))
    assert (await world.register(second)).status_code == 200
    real = world.registry.verifier

    class Flaky:
        mock = True

        async def verify(self, subject, http):
            if subject.endpoint == world.relay.endpoint:
                raise RuntimeError("bug")
            return await real.verify(subject, http)

    world.registry.verifier = Flaky()
    world.clock.advance(world.registry.config.attest_interval_s)
    assert await world.registry.refresh_attestations(world.clock.t) == 2
    by_endpoint = {w.endpoint: w for w in world.store.workers()}
    assert by_endpoint["https://relay-2.test"].attest_checked_at == world.clock.t
    assert by_endpoint[world.relay.endpoint].attest_checked_at < world.clock.t  # untouched

    class Misconfigured:
        mock = True

        async def verify(self, subject, http):
            raise AttestationConfigError("no subnet package")

    world.registry.verifier = Misconfigured()
    world.clock.advance(world.registry.config.attest_interval_s)
    with pytest.raises(AttestationConfigError):  # our own setup is never swallowed
        await world.registry.refresh_attestations(world.clock.t)


async def test_tls_key_named_at_registration_must_match_the_attestation(world):
    """The registration and the attestation both name the TLS key; they must agree."""
    world.relay.bad_binding = "tls_spki_sha256"
    resp = await world.register()
    assert resp.status_code == 422
    assert world.worker()["reason"] == "attestation_failed:binding_names_another_tls_key"


async def test_one_relay_cannot_be_registered_as_two_workers(world):
    """The same TD under a second endpoint would be a second entry wherever workers are
    counted. Only one of them holds a verified attestation at a time."""
    await world.make_active()
    twin = world.net.add(
        FakeRelay(
            hotkey=world.miner.address,
            endpoint="https://alias.test",
            td_pubkey=world.relay.td_pubkey,
        )
    )
    resp = await world.register(twin)
    assert resp.status_code == 422
    assert A.R_TWIN in resp.json()["error"]["message"]
    states = {w["endpoint"]: w["state"] for w in world.status()["workers"]}
    assert states == {"https://relay-1.test": "active", "https://alias.test": "suspended"}
    assert len(world.registry.build_snapshot()["workers"]) == 1
    # A different relay of the same miner (its own TD key) is a worker of its own.
    other = world.net.add(FakeRelay(hotkey=world.miner.address, endpoint="https://relay-2.test"))
    assert other.td_pubkey != world.relay.td_pubkey
    assert (await world.register(other)).status_code == 200


async def test_naming_someone_elses_td_key_first_does_not_block_them(world):
    """A second miner registers the first miner's TD key before the first miner does.
    Its attestation fails (the relay names the other hotkey), so it holds nothing."""
    squatter = TestMiner(seed=4)
    world.chain.register(70, squatter.address, uid=44)
    world.registry.invite(squatter.address)
    fake = FakeRelay(hotkey=squatter.address, endpoint="https://relay-1.test")
    world.clock.advance(1)
    body = squatter.sign(
        fake.registration(terms_version=world.registry.terms.version, timestamp=world.clock.t)
    )
    resp = await world.call("POST", "/registry/v1/workers", body)
    assert resp.status_code == 422  # relay-1 answers for the real miner's hotkey
    assert (await world.register()).status_code == 200
    assert world.worker()["attestation"]["state"] == "ok"


VERTEX_TARGET = {
    "host": "us-central1-aiplatform.googleapis.com",
    "region": "us-central1",
    "project": "miner-proj-1",
    "models": ["gemini-2.5-pro"],
}


async def test_a_registered_target_must_be_the_attested_one(mock):
    relay = FakeRelay(
        hotkey=TestMiner(seed=1).address,
        api_keys={"vertex": ["sa-key-not-real"]},
        targets={"vertex": dict(VERTEX_TARGET)},
        logging={"vertex": {"state": "verified_off", "checked_at": 1}},
    )
    result = await mock.verify(subject_for(relay), FakeRelayNet(relay))
    assert result.ok and result.logging == {"vertex": {"state": "verified_off", "checked_at": 1}}
    # The relay attests another region than the miner registered: refused.
    relay.attested_targets = {"vertex": {**VERTEX_TARGET, "region": "europe-west1"}}
    result = await mock.verify(subject_for(relay), FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, A.R_TARGET)
    # Or attests none at all.
    relay.attested_targets = {}
    result = await mock.verify(subject_for(relay), FakeRelayNet(relay))
    assert (result.ok, result.reason) == (False, A.R_TARGET)
