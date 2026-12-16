"""Epoch identity: the fake used in tests, and the real clock's lazy use of the subnet."""

from __future__ import annotations

import sys
import types

import pytest

from fugal_gateway.finalizer.clock import EpochClockError, FakeEpochClock, SubnetEpochClock


def test_fake_clock_is_block_aligned():
    clock = FakeEpochClock(360)
    assert clock.epoch_index_for_block(0) == 0
    assert clock.epoch_index_for_block(359) == 0
    assert clock.epoch_index_for_block(360) == 1
    assert clock.boundary_block(26701) == 9_612_360
    assert clock.epoch_index_for_block(clock.boundary_block(26701)) == 26701
    assert clock.epoch_index_for_block(clock.boundary_block(26701) - 1) == 26700
    assert clock.epoch_id(26700) == "e00026700"


@pytest.mark.parametrize("bad", [True, -1, 1.0, "3", None])
def test_clocks_refuse_what_is_not_a_block_number(bad):
    with pytest.raises(ValueError):
        FakeEpochClock(100).epoch_index_for_block(bad)
    with pytest.raises(ValueError):
        FakeEpochClock(100).epoch_id(bad)


def install_subnet(monkeypatch, *, interval=4320, index_fn=None, id_fn=None):
    """A stand-in for the subnet package, shaped like fugal_subnet.benchmarks.slicer."""
    calls = []
    slicer = types.ModuleType("fugal_subnet.benchmarks.slicer")

    def blocks_per_epoch(epoch_interval_s):
        calls.append(("blocks_per_epoch", epoch_interval_s))
        return max(1, int(epoch_interval_s) // 12)

    def epoch_index_for_block(block, bpe):
        calls.append(("epoch_index_for_block", block, bpe))
        return int(block) // max(1, int(bpe))

    def epoch_id_for_block(epoch_index):
        calls.append(("epoch_id_for_block", epoch_index))
        return f"subnet-says-{epoch_index}"

    slicer.blocks_per_epoch = blocks_per_epoch
    slicer.epoch_index_for_block = index_fn or epoch_index_for_block
    slicer.epoch_id_for_block = id_fn or epoch_id_for_block
    config = types.ModuleType("fugal_subnet.config")
    config.EPOCH_INTERVAL = interval
    pkg = types.ModuleType("fugal_subnet")
    benchmarks = types.ModuleType("fugal_subnet.benchmarks")
    pkg.benchmarks, pkg.config, benchmarks.slicer = benchmarks, config, slicer
    for name, mod in (
        ("fugal_subnet", pkg),
        ("fugal_subnet.benchmarks", benchmarks),
        ("fugal_subnet.benchmarks.slicer", slicer),
        ("fugal_subnet.config", config),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    return calls


def test_real_clock_does_not_import_the_subnet_until_used(monkeypatch):
    for name in list(sys.modules):
        if name == "fugal_subnet" or name.startswith("fugal_subnet."):
            monkeypatch.delitem(sys.modules, name)
    clock = SubnetEpochClock()  # building it needs nothing
    assert "fugal_subnet" not in sys.modules
    with pytest.raises(EpochClockError, match="not installed"):
        clock.epoch_id(1)


def test_real_clock_takes_everything_from_the_subnet(monkeypatch):
    calls = install_subnet(monkeypatch, interval=4320)
    clock = SubnetEpochClock()
    assert clock.blocks_per_epoch == 360  # config.EPOCH_INTERVAL through slicer.blocks_per_epoch
    assert clock.epoch_index_for_block(9_612_359) == 26700
    assert clock.boundary_block(26701) == 9_612_360
    # The id is whatever the subnet says, never a format of our own.
    assert clock.epoch_id(26700) == "subnet-says-26700"
    assert ("blocks_per_epoch", 4320) in calls
    assert ("epoch_id_for_block", 26700) in calls
    assert ("epoch_index_for_block", 9_612_359, 360) in calls


def test_real_clock_accepts_an_explicit_epoch_length(monkeypatch):
    calls = install_subnet(monkeypatch)
    clock = SubnetEpochClock(blocks_per_epoch=100)
    assert clock.boundary_block(7) == 700
    assert not [c for c in calls if c[0] == "blocks_per_epoch"]


def test_real_clock_notices_when_the_subnet_changes_its_epoch_rule(monkeypatch):
    # If the subnet stopped using block // length, our boundary would be wrong. Say so.
    install_subnet(monkeypatch, index_fn=lambda block, bpe: (int(block) + 5) // int(bpe))
    with pytest.raises(EpochClockError, match="epoch rule has changed"):
        SubnetEpochClock().boundary_block(3)


@pytest.mark.parametrize("bad_id", ["", "a/b", None, 7])
def test_real_clock_refuses_an_unusable_id(monkeypatch, bad_id):
    install_subnet(monkeypatch, id_fn=lambda epoch_index: bad_id)
    with pytest.raises(EpochClockError):
        SubnetEpochClock().epoch_id(1)
