"""The health registry: circuit, saturation, affinity. A fake clock; nothing sleeps."""

import pytest

from fugal_gateway.selection.health import (
    CLOSED,
    HALF_OPEN,
    MAX_SATURATION_S,
    OPEN,
    HealthRegistry,
)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


@pytest.fixture
def clock():
    return Clock()


def make(clock, **kw):
    kw.setdefault("failure_threshold", 3)
    kw.setdefault("cooldown_s", 30.0)
    return HealthRegistry(clock=clock, **kw)


def test_unknown_route_is_healthy(clock):
    h = make(clock)
    assert h.healthy("r") and not h.saturated("r") and h.state("r") == CLOSED


def test_circuit_opens_after_n_failures_in_a_row(clock):
    h = make(clock)
    h.mark_failure("r")
    h.mark_failure("r")
    assert h.healthy("r")
    h.mark_failure("r")
    assert not h.healthy("r") and h.state("r") == OPEN
    assert h.healthy("other")


def test_a_success_resets_the_failure_count(clock):
    h = make(clock)
    h.mark_failure("r")
    h.mark_failure("r")
    h.mark_success("r")
    h.mark_failure("r")
    h.mark_failure("r")
    assert h.healthy("r")


def test_half_open_after_cooldown_then_success_closes(clock):
    h = make(clock)
    for _ in range(3):
        h.mark_failure("r")
    clock.advance(29.9)
    assert h.state("r") == OPEN
    clock.advance(0.1)
    assert h.state("r") == HALF_OPEN and h.healthy("r")
    h.mark_success("r")
    assert h.state("r") == CLOSED
    h.mark_failure("r")  # one failure after a clean close does not reopen
    assert h.healthy("r")


def test_a_failed_probe_reopens_at_once(clock):
    h = make(clock)
    for _ in range(3):
        h.mark_failure("r")
    clock.advance(30)
    assert h.state("r") == HALF_OPEN
    h.mark_failure("r")
    assert h.state("r") == OPEN
    clock.advance(29)
    assert h.state("r") == OPEN  # the cooldown restarted at the failed probe
    clock.advance(1)
    assert h.state("r") == HALF_OPEN


def test_saturation_expires_and_is_not_a_failure(clock):
    h = make(clock, saturation_s=20.0)
    for _ in range(10):
        h.mark_saturated("r")
    assert h.saturated("r") and h.healthy("r")
    clock.advance(19.9)
    assert h.saturated("r")
    clock.advance(0.2)
    assert not h.saturated("r")


def test_retry_after_is_honoured_but_capped(clock):
    h = make(clock)
    h.mark_saturated("r", retry_after_s=5)
    clock.advance(5.1)
    assert not h.saturated("r")
    h.mark_saturated("r", retry_after_s=10**9)
    clock.advance(MAX_SATURATION_S - 1)
    assert h.saturated("r")
    clock.advance(2)
    assert not h.saturated("r")
    h.mark_saturated("r", retry_after_s=-5)  # nonsense is treated as "now"
    assert not h.saturated("r")


def test_a_shorter_hint_does_not_shorten_an_existing_mark(clock):
    h = make(clock)
    h.mark_saturated("r", retry_after_s=60)
    h.mark_saturated("r", retry_after_s=1)
    clock.advance(30)
    assert h.saturated("r")


def test_success_clears_saturation(clock):
    h = make(clock)
    h.mark_saturated("r")
    h.mark_success("r")
    assert not h.saturated("r")


def test_affinity_expires_after_an_idle_hour(clock):
    h = make(clock)
    h.set_affinity("conv", "r1")
    clock.advance(3599)
    assert h.affinity("conv") == "r1"  # a hit is use: the hour starts again
    clock.advance(3599)
    assert h.affinity("conv") == "r1"
    clock.advance(3600)
    assert h.affinity("conv") is None
    assert h.affinity("conv") is None
    assert h.affinity("never-set") is None


def test_mark_success_binds_and_rebinds_affinity(clock):
    h = make(clock)
    h.mark_success("r1", affinity_key="conv")
    assert h.affinity("conv") == "r1"
    h.mark_success("r2", affinity_key="conv")
    assert h.affinity("conv") == "r2"
    h.forget_affinity("conv")
    assert h.affinity("conv") is None


def test_affinity_map_is_bounded(clock):
    h = make(clock, max_affinity=3)
    for i in range(5):
        h.set_affinity(f"k{i}", "r")
    assert [h.affinity(f"k{i}") for i in range(5)] == [None, None, "r", "r", "r"]
    # Reading k2 made it the most recent, so the next insert evicts k3.
    assert h.affinity("k2") == "r"
    h.set_affinity("k9", "r")
    assert h.affinity("k3") is None and h.affinity("k2") == "r"


@pytest.mark.parametrize(
    "kw",
    [
        {"failure_threshold": 0},
        {"cooldown_s": -1},
        {"saturation_s": -1},
        {"affinity_ttl_s": 0},
        {"max_affinity": 0},
    ],
)
def test_bad_settings_are_refused(kw):
    with pytest.raises(ValueError):
        HealthRegistry(**kw)


def test_mark_down_opens_the_circuit_at_once_and_half_opens_after_the_cooldown(clock):
    h = make(clock)
    h.mark_down("r")
    assert h.state("r") == OPEN and not h.healthy("r")
    assert h.marks() == {"open": ["r"], "saturated": [], "suppliers_open": []}
    clock.advance(31)
    assert h.state("r") == HALF_OPEN and h.healthy("r")
    h.mark_failure("r")  # the half-open try failed: open again
    assert h.state("r") == OPEN
    clock.advance(31)
    h.mark_success("r")
    assert h.state("r") == CLOSED and h.marks() == {
        "open": [],
        "saturated": [],
        "suppliers_open": [],
    }


def test_marks_lists_saturated_routes(clock):
    h = make(clock)
    h.mark_saturated("s", 10)
    assert h.marks() == {"open": [], "saturated": ["s"], "suppliers_open": []}
    clock.advance(11)
    assert h.marks() == {"open": [], "saturated": [], "suppliers_open": []}
