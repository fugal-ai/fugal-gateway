"""``fugal-gateway check --maintenance``: the GCP maintenance watch. gcloud, the clock and the
alert transport are faked; nothing here opens a socket or starts a program."""

from __future__ import annotations

import json
import urllib.parse
from datetime import UTC, datetime

from fugal_gateway import check, maintenance_watch

PROJECT = "fugal-tdx-test"
BOT = "123456:SECRET-BOT-TOKEN-abcdef"
TG = {
    "FUGAL_ALERT_KIND": "telegram",
    "FUGAL_ALERT_URL": f"https://api.telegram.org/bot{BOT}/sendMessage",
    "FUGAL_ALERT_CHAT_ID": "-1009876543210",
}
ZONE = "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a"
T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC).timestamp()
WIN = {
    "type": "SCHEDULED",
    "maintenanceStatus": "PENDING",
    "windowStartTime": "2026-12-20T03:00:00Z",
    "windowEndTime": "2026-12-20T05:00:00Z",
    "canReschedule": False,
}


class Out:
    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s


def inst(name, status="RUNNING", upcoming=None, host="TERMINATE", restart=True):
    doc = {
        "name": name,
        "status": status,
        "zone": ZONE,
        "scheduling": {"onHostMaintenance": host, "automaticRestart": restart},
        "resourceStatus": {},
    }
    if upcoming:
        doc["resourceStatus"]["upcomingMaintenance"] = upcoming
    return doc


class Fleet:
    """A fake gcloud: `instances list` and `instances describe`."""

    def __init__(self, *docs):
        self.docs = list(docs)
        self.calls: list[list[str]] = []
        self.rc = 0
        self.missing = False
        self.posts: list[tuple[str, bytes, dict]] = []
        self.post_status = 200

    def runner(self, argv):
        self.calls.append(list(argv))
        if self.missing:
            raise FileNotFoundError(argv[0])
        if self.rc:
            return self.rc, ""
        if argv[3] == "list":
            # a list entry has no upcomingMaintenance and no scheduling detail of its own
            return 0, json.dumps(
                [{"name": d["name"], "status": d["status"], "zone": d["zone"]} for d in self.docs]
            )
        name = argv[4]
        return 0, json.dumps(next(d for d in self.docs if d["name"] == name))

    def post(self, url, body, headers):
        self.posts.append((url, body, dict(headers)))
        return self.post_status


def run(fleet, state, now, *args, env=TG):
    out = Out()
    code = check.run(
        ["--maintenance", PROJECT, "--state", str(state), *args],
        dict(env),
        post=fleet.post,
        out=out,
        host="gw1",
        clock=lambda: now,
        runner=fleet.runner,
    )
    return code, out.text


def text_of(fleet, i=-1):
    return urllib.parse.parse_qs(fleet.posts[i][1].decode())["text"][0]


# ------------------------------------------------------------------ nothing scheduled


def test_no_window_and_the_design_settings_is_exit_0_and_silent(tmp_path):
    fleet = Fleet(inst("gw-prod-6", status="TERMINATED"), inst("gw-prod-7"), inst("other-vm"))
    code, text = run(fleet, tmp_path / "s.json", T0)
    assert code == 0
    assert text == "No maintenance is scheduled for gw-prod-7; settings are as designed.\n"
    assert fleet.posts == []
    # only gw-prod-* is described, and only when running: read-only calls, in this order
    assert [c[3:5] for c in fleet.calls] == [["list", "--project"], ["describe", "gw-prod-7"]]
    assert all(c[0] == "gcloud" and "stop" not in c and "start" not in c for c in fleet.calls)


def test_a_stopped_standby_is_not_watched_for_windows(tmp_path):
    fleet = Fleet(inst("gw-prod-6", status="TERMINATED", upcoming=WIN))
    code, text = run(fleet, tmp_path / "s.json", T0)
    assert code == 0 and fleet.posts == []
    assert "nothing to watch" in text


# ------------------------------------------------------------------ one alert per window


def test_a_scheduled_window_is_one_alert_with_its_time_and_the_runbook(tmp_path):
    fleet, st = Fleet(inst("gw-prod-7", upcoming=WIN)), tmp_path / "s.json"
    code, line = run(fleet, st, T0)
    assert code == 1
    assert "2026-12-20 03:00 UTC" in line and "gw-prod-7" in line
    assert len(fleet.posts) == 1
    msg = text_of(fleet)
    assert "2026-12-20 03:00 UTC to 2026-12-20 05:00 UTC" in msg
    assert "in 3 d 15 h" in msg and "gw-prod-7 (us-central1-a)" in msg
    assert "the operator runbook" in msg
    assert "cannot live-migrate" in msg and "fresh TD" in msg
    assert BOT not in msg and "SECRET" not in msg  # the token is only in the URL it posts to


def test_the_same_window_is_never_announced_twice(tmp_path):
    fleet, st = Fleet(inst("gw-prod-7", upcoming=WIN)), tmp_path / "s.json"
    run(fleet, st, T0)
    for k in range(1, 6):  # every 15 minutes
        code, _ = run(fleet, st, T0 + 900 * k)
        assert code == 1  # the window still stands: the unit stays failed
    assert len(fleet.posts) == 1


def test_a_window_that_moves_is_announced_again(tmp_path):
    fleet, st = Fleet(inst("gw-prod-7", upcoming=WIN)), tmp_path / "s.json"
    run(fleet, st, T0)
    moved = dict(WIN, windowStartTime="2026-12-22T03:00:00Z", windowEndTime="2026-12-22T05:00:00Z")
    fleet.docs = [inst("gw-prod-7", upcoming=moved)]
    run(fleet, st, T0 + 900)
    assert len(fleet.posts) == 2
    assert "2026-12-22 03:00 UTC" in text_of(fleet)


def test_a_window_that_begins_is_announced_once_more(tmp_path):
    fleet, st = Fleet(inst("gw-prod-7", upcoming=WIN)), tmp_path / "s.json"
    run(fleet, st, T0)
    fleet.docs = [inst("gw-prod-7", upcoming=dict(WIN, maintenanceStatus="ONGOING"))]
    run(fleet, st, T0 + 4 * 86400)
    run(fleet, st, T0 + 4 * 86400 + 900)
    assert len(fleet.posts) == 2
    assert "RUNNING on gw-prod-7" in text_of(fleet)


def test_two_instances_with_windows_are_two_alerts(tmp_path):
    other = dict(WIN, windowStartTime="2026-12-21T03:00:00Z")
    fleet = Fleet(inst("gw-prod-7", upcoming=WIN), inst("gw-prod-8", upcoming=other))
    run(fleet, tmp_path / "s.json", T0)
    assert len(fleet.posts) == 2


def test_a_failed_send_is_tried_again_and_the_window_stays_unannounced(tmp_path):
    fleet, st = Fleet(inst("gw-prod-7", upcoming=WIN)), tmp_path / "s.json"
    fleet.post_status = 500
    _, text = run(fleet, st, T0)
    assert "Alert not sent" in text and "HTTP 500" in text and BOT not in text
    fleet.post_status = 200
    run(fleet, st, T0 + 900)
    run(fleet, st, T0 + 1800)
    assert [p[0] for p in fleet.posts].count(TG["FUGAL_ALERT_URL"]) == 2  # one failed, one sent


def test_without_alert_settings_it_prints_and_remembers_nothing(tmp_path):
    fleet, st = Fleet(inst("gw-prod-7", upcoming=WIN)), tmp_path / "s.json"
    code, text = run(fleet, st, T0, env={})
    assert code == 1 and "2026-12-20 03:00 UTC" in text
    assert json.loads(st.read_text())["announced"] == {}
    run(fleet, st, T0 + 900)  # now with settings: the window is still announced
    assert len(fleet.posts) == 1


def test_dry_run_sends_nothing_and_writes_no_state(tmp_path):
    fleet, st = Fleet(inst("gw-prod-7", upcoming=WIN)), tmp_path / "s.json"
    code, text = run(fleet, st, T0, "--dry-run")
    assert code == 1 and "DRY RUN: nothing sent. Would send:" in text
    assert fleet.posts == [] and not st.exists()


def test_a_reappearing_old_window_is_remembered_for_a_month(tmp_path):
    fleet, st = Fleet(inst("gw-prod-7", upcoming=WIN)), tmp_path / "s.json"
    run(fleet, st, T0)
    fleet.docs = [inst("gw-prod-7")]
    run(fleet, st, T0 + 900)  # gone
    fleet.docs = [inst("gw-prod-7", upcoming=WIN)]
    run(fleet, st, T0 + 1800)  # back, the same window
    assert len(fleet.posts) == 1
    run(fleet, st, T0 + 31 * 86400)  # a month later it is forgotten
    assert len(fleet.posts) == 2


# ------------------------------------------------------------------ the instance settings


def test_a_running_instance_that_would_migrate_or_not_restart_is_a_problem_once(tmp_path):
    fleet, st = Fleet(inst("gw-prod-7", host="MIGRATE", restart=False)), tmp_path / "s.json"
    code, text = run(fleet, st, T0)
    assert code == 1 and "gw-prod-7 has" in text
    msg = text_of(fleet)
    assert "onHostMaintenance=MIGRATE" in msg and "automaticRestart off" in msg
    run(fleet, st, T0 + 900)
    assert len(fleet.posts) == 1  # on a change only
    fleet.docs = [inst("gw-prod-7")]
    code, _ = run(fleet, st, T0 + 1800)
    assert code == 0 and text_of(fleet).startswith("RECOVERED")


def test_a_stopped_instance_with_other_settings_is_not_a_problem(tmp_path):
    fleet = Fleet(inst("gw-prod-6", status="TERMINATED", host="MIGRATE"))
    code, _ = run(fleet, tmp_path / "s.json", T0)
    assert code == 0 and fleet.posts == []


# ------------------------------------------------------------------ cannot read


def test_a_missing_gcloud_is_a_misconfiguration(tmp_path):
    fleet = Fleet()
    fleet.missing = True
    code, text = run(fleet, tmp_path / "s.json", T0)
    assert code == 2 and "gcloud is not installed on gw1" in text and fleet.posts == []


def test_an_unreadable_project_is_announced_only_on_the_third_run_and_clears(tmp_path):
    fleet, st = Fleet(inst("gw-prod-7")), tmp_path / "s.json"
    fleet.rc = 1
    for k in range(2):
        code, text = run(fleet, st, T0 + 900 * k)
        assert code == 0 and "not yet announced" in text
    assert fleet.posts == []
    code, text = run(fleet, st, T0 + 1800)
    assert code == 1 and fleet.posts and "cannot be read" in text_of(fleet)
    run(fleet, st, T0 + 2700)
    assert len(fleet.posts) == 1
    fleet.rc = 0
    code, _ = run(fleet, st, T0 + 3600)
    assert code == 0 and text_of(fleet).startswith("RECOVERED")


# ------------------------------------------------------------------ the json source


def test_the_json_file_stands_in_for_gcloud(tmp_path):
    f = tmp_path / "i.json"
    f.write_text(json.dumps([inst("gw-prod-7", upcoming=WIN)]))
    fleet = Fleet()
    code, text = run(fleet, tmp_path / "s.json", T0, "--maintenance-json", str(f))
    assert code == 1 and "gw-prod-7" in text and fleet.calls == []
    assert len(fleet.posts) == 1


def test_a_top_level_upcomingMaintenance_field_is_read_too(tmp_path):
    d = inst("gw-prod-7")
    d["upcomingMaintenance"] = WIN
    f = tmp_path / "i.json"
    f.write_text(json.dumps([d]))
    code, _ = run(Fleet(), tmp_path / "s.json", T0, "--maintenance-json", str(f), "--dry-run")
    assert code == 1


def test_the_maintenance_module_has_no_write_verbs():
    src = open(maintenance_watch.__file__, encoding="utf-8").read()
    for verb in ('"stop"', '"start"', '"delete"', '"create"', '"update"', '"reset"', '"set-'):
        assert verb not in src
