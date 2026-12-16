"""The aggregate input control (billing.input_ratio): a diagnostic, never a penalty."""

from __future__ import annotations

from fugal_gateway.billing.input_ratio import InputRatios


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def test_ratio_over_the_window_and_old_samples_drop():
    clock = Clock()
    r = InputRatios(clock=clock)
    for _ in range(5):
        r.record("wk_a", "m", reported=150, estimate=600, allowance=0)
    assert r.ratio("wk_a", "m") == 0.25
    clock.t += 3601
    assert r.ratio("wk_a", "m") is None and r.snapshot() == []


def test_above_one_on_a_model_without_an_allowance_is_a_problem_not_with_one():
    r = InputRatios(clock=Clock())
    for _ in range(5):
        r.record("wk_a", "plain", reported=700, estimate=600, allowance=0)
        r.record("wk_b", "preamble", reported=2056, estimate=617, allowance=2048)
    (problem,) = r.problems()
    assert "wk_a" in problem and "plain" in problem and "no input allowance" in problem


def test_far_above_its_peers_is_a_problem_and_needs_enough_samples():
    r = InputRatios(clock=Clock())
    for w, rep in (("wk_a", 150), ("wk_b", 160), ("wk_c", 500)):
        for _ in range(5):
            r.record(w, "m", reported=rep, estimate=600, allowance=2048)
    (problem,) = r.problems()
    assert "wk_c" in problem and "other workers" in problem
    few = InputRatios(clock=Clock())
    for _ in range(4):
        few.record("wk_x", "m", reported=900, estimate=600, allowance=0)
    assert few.problems() == []  # under MIN_SAMPLES: not yet a pattern


def test_the_counts_survive_a_restart_through_the_journal(tmp_path):
    """The samples live in the journal (``input_samples``): a new process (a new
    ``InputRatios`` on the same file) sees the same ratio and the same problem."""
    from fugal_gateway.ledger import SqliteJournal

    j = SqliteJournal(tmp_path / "j.sqlite")
    r = InputRatios(j)
    for i in range(5):
        r.record("wk_a", "plain", reported=700, estimate=600, allowance=0, request_id=f"q{i}")
    j.close()
    again = InputRatios(SqliteJournal(tmp_path / "j.sqlite"))
    assert again.ratio("wk_a", "plain") == round(3500 / 3000, 3)
    assert len(again.problems()) == 1


def test_with_no_peer_the_models_own_history_is_the_reference():
    clock = Clock()
    r = InputRatios(clock=clock)
    # A day of history across workers on a model with an allowance: ratio about 1.2.
    for i in range(30):
        r.record(f"wk_{i % 3}", "m", reported=720, estimate=600, allowance=2048)
    clock.t += 2 * 3600  # the history is older than the hour, inside the day
    for _ in range(5):
        r.record("wk_new", "m", reported=1800, estimate=600, allowance=2048)  # ratio 3.0
    (problem,) = r.problems()
    assert "wk_new" in problem and "averaged over the last day" in problem
