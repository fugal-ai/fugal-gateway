"""Revoking a relay image takes effect without a restart.

The approved relay image list is re-read on a timer and when its file changes. A changed
list is applied at once: workers on an image no longer listed are suspended and a
snapshot without them is written before anything else. The snapshot job re-checks too,
so no snapshot ever names a worker on a revoked image.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from fugal_gateway import control
from fugal_gateway.registry import TdxAttestationVerifier
from fugal_gateway.registry.attest import R_COMPOSE, R_IMAGE_REVOKED, AttestationResult
from tests.integration.world import build_loop
from tests.registry.test_attest import BASE, COMPOSE, Blocks

OTHER = "4d" * 32  # a second approved application on the same base


class ImageVerifier(TdxAttestationVerifier):
    """The real verifier's approved-list handling (load, reload, ``image_approved``) with
    the quote steps replaced: the relay "boots" ``self.image`` and the verdict is whether
    that image is on the list. The fake relays send no TDX quote."""

    def __init__(self, approved, image=(BASE, COMPOSE)) -> None:
        super().__init__(approved, blocks=Blocks(), pccs_url="https://pccs.test")
        self.image = image

    async def _check_quote(self, attestation, expected):
        base, compose = self.image
        if not self.image_approved(base, compose):
            return AttestationResult(ok=False, reason=R_COMPOSE)
        return AttestationResult(ok=True, measurement=base, compose_hash=compose)


@pytest.fixture
async def loop(tmp_path):
    w = build_loop(tmp_path)
    approved = tmp_path / "approved.txt"
    approved.write_text(f"# relay images\n{BASE}:{COMPOSE}\n{BASE}:{OTHER}\n")
    ctl = w.ctx.miners
    ctl.miners = replace(ctl.miners, approved_path=str(approved))
    verifier = ImageVerifier(control.read_approved(str(approved)))
    verifier.ensure_ready()
    ctl.registry.verifier = verifier
    w.approved = approved
    yield w
    await w.aclose()


def snapshot_workers(loop) -> list[str]:
    doc = json.loads((loop.tmp / "miners" / "registry_snapshot.json").read_text())
    return [w["worker_id"] for w in doc["workers"]]


async def suppliers_used(loop, n: int = 3) -> set[str]:
    out = set()
    for _ in range(n):
        r = await loop.ask()
        assert r.status_code == 200, r.text
        out.add(r.json()["fugal"]["supplier"])
    return out


async def test_a_revoked_image_stops_serving_without_a_restart(loop):
    wid = await loop.make_active()
    loop.paid()
    assert await suppliers_used(loop, 1) == {"miner"}
    w = loop.ctx.miners.store.worker(wid)
    assert (w.measurement, w.compose_hash) == (BASE, COMPOSE)

    loop.approved.write_text(f"{BASE}:{OTHER}\n")  # the operator revokes COMPOSE
    assert await loop.job(control.JOB_APPROVED)

    worker = (await loop.status())["workers"][0]
    assert (worker["state"], worker["reason"]) == (
        "suspended",
        f"attestation_failed:{R_IMAGE_REVOKED}",
    )
    assert snapshot_workers(loop) == []  # written by the reload itself, not by a timer
    before = loop.relay_calls()
    assert await suppliers_used(loop) == {"openrouter"}
    assert loop.relay_calls() == before

    # The worker attests again on an approved image and passes its checks: back.
    loop.ctx.miners.registry.verifier.image = (BASE, OTHER)
    loop.clock.advance(loop.miners.attest_interval_s)
    assert await loop.job(control.JOB_ATTEST)
    await loop.probes()
    await loop.snapshot()
    assert snapshot_workers(loop) == [wid]


async def test_the_snapshot_job_alone_never_writes_a_revoked_worker(loop):
    wid = await loop.make_active()
    assert snapshot_workers(loop) == [wid]
    loop.approved.write_text(f"{BASE}:{OTHER}\n")
    await loop.snapshot()  # the approved-list job has not run yet
    assert snapshot_workers(loop) == []
    assert loop.ctx.miners.store.worker(wid).attest_reason == R_IMAGE_REVOKED


async def test_a_bad_list_is_refused_and_the_old_one_stays(loop):
    wid = await loop.make_active()
    for bad in ("", f"{BASE}\n", "not a list at all\n"):
        loop.approved.write_text(bad)
        assert not await loop.job(control.JOB_APPROVED)
        await loop.snapshot()
        assert snapshot_workers(loop) == [wid]
    loop.approved.unlink()
    assert not await loop.job(control.JOB_APPROVED)
    assert snapshot_workers(loop) == [wid]


def test_reload_and_image_approved_on_the_real_verifier():
    v = TdxAttestationVerifier([f"{BASE}:{COMPOSE}"], blocks=Blocks(), pccs_url="https://p.test")
    v.ensure_ready()
    assert v.image_approved(BASE, COMPOSE) and not v.image_approved(BASE, OTHER)
    assert not v.image_approved("ff" * 32, COMPOSE) and not v.image_approved(BASE, "")
    assert v.reload_approved([f"{BASE}:{OTHER}"]) is True
    assert v.image_approved(BASE, OTHER) and not v.image_approved(BASE, COMPOSE)
    assert v.reload_approved([f"{BASE}:{OTHER}"]) is False  # the same list again
    from fugal_gateway.registry import AttestationConfigError

    for bad in ([], [BASE]):
        with pytest.raises(AttestationConfigError):
            v.reload_approved(bad)
    assert v.image_approved(BASE, OTHER)  # the old list stayed
