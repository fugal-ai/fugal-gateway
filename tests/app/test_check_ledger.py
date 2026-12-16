"""``fugal-gateway check --ledger``: the late-ledger watch. The network and the clock are
faked; nothing here opens a socket."""

from __future__ import annotations

import json
import urllib.parse

import pytest

from fugal_gateway import check, ledger_late

BASE = "https://fugalai.com/ledger/inference/v1"
BOT = "123456:SECRET-BOT-TOKEN-abcdef"
TG = {
    "FUGAL_ALERT_KIND": "telegram",
    "FUGAL_ALERT_URL": f"https://api.telegram.org/bot{BOT}/sendMessage",
    "FUGAL_ALERT_CHAT_ID": "-1009876543210",
}
EPOCH = ledger_late.EPOCH_S  # 4320 s
T0 = 1_000_000.0


class Out:
    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s


def eid(i: int) -> str:
    return f"e{i:08d}"


class Ledger:
    """A fake public ledger: the index, and which epochs have their marker."""

    def __init__(self, newest=27035, count=4):
        self.epochs = [newest - k for k in range(count)]
        self.markers = set(self.epochs)
        self.index_status = 200
        self.index_body: bytes | None = None
        self.raises: Exception | None = None
        self.requests: list[str] = []
        self.posts: list[tuple[str, bytes, dict]] = []

    def publish(self, i: int):
        self.epochs.insert(0, i)
        self.markers.add(i)

    def http(self, method, url, headers, body, timeout):
        self.requests.append(url)
        assert method == "GET" and body is None
        if self.raises:
            raise self.raises
        path = urllib.parse.urlsplit(url).path.removeprefix("/ledger/inference/v1")
        if path == "/index.json":
            doc = {
                "epochs": [{"epoch_id": eid(i), "epoch_index": i} for i in self.epochs],
                "mechid": 1,
                "netuid": 70,
                "schema": "fugal.inference.index/1",
            }
            return self.index_status, self.index_body or json.dumps(doc).encode()
        epoch, _, name = path.strip("/").partition("/")
        assert name == "_FINALIZED"
        return (200, b"ab" * 32) if int(epoch[1:]) in self.markers else (404, b"")

    def post(self, url, body, headers):
        self.posts.append((url, body, dict(headers)))
        return 200


def run(ledger, state, now, *args, env=TG):
    out = Out()
    code = check.run(
        ["--ledger", BASE, "--state", str(state), *args],
        dict(env),
        post=ledger.post,
        out=out,
        host="gw1",
        http=ledger.http,
        clock=lambda: now,
    )
    return code, out.text


def text_of(ledger, i=-1):
    return urllib.parse.parse_qs(ledger.posts[i][1].decode())["text"][0]


# ------------------------------------------------------------------ healthy


def test_a_healthy_ledger_is_exit_0_one_sentence_and_no_message(tmp_path):
    led, st = Ledger(), tmp_path / "s.json"
    code, text = run(led, st, T0)
    assert code == 0
    assert text == "The ledger is on time: the newest finalized epoch is e00027035.\n"
    assert led.posts == []
    assert json.loads(st.read_text())["newest"] == 27035


def test_a_normal_cadence_never_alerts(tmp_path):
    """A new ledger every epoch, seen on a 10-minute timer with up to 10 minutes of lag."""
    led, st = Ledger(27035), tmp_path / "s.json"
    now = T0
    for k in range(1, 12):
        led.publish(27035 + k)
        for lag in range(0, EPOCH, 600):  # runs every 600 s until the next publication
            code, _ = run(led, st, now + lag)
            assert code == 0
        now += EPOCH + 600  # the next ledger is seen up to one interval late
    assert led.posts == []


def test_the_marker_is_what_makes_an_epoch_finalized(tmp_path):
    led, st = Ledger(27035), tmp_path / "s.json"
    led.markers.discard(27035)  # indexed, but _FINALIZED is not there
    code, text = run(led, st, T0)
    assert code == 0 and "e00027034" in text
    assert json.loads(st.read_text())["newest"] == 27034


# ------------------------------------------------------------------ late, deduped, recovered


def test_late_after_1_5_epochs_alerts_once_then_recovers(tmp_path):
    led, st = Ledger(), tmp_path / "s.json"
    run(led, st, T0)
    code, _ = run(led, st, T0 + 1.5 * EPOCH - 1)
    assert code == 0 and led.posts == []

    code, text = run(led, st, T0 + 1.5 * EPOCH)
    assert code == 1
    assert "e00027035" in text and "late" in text
    assert len(led.posts) == 1
    msg = text_of(led)
    assert msg.startswith("PROBLEM: mechanism-1 ledger at ")
    assert "e00027036" in msg and "burns" in msg and "108 minutes" in msg
    assert "gw1" in msg

    # Every later run of the same incident is the same sentence: no more messages.
    for k in range(1, 8):
        code, _ = run(led, st, T0 + 1.5 * EPOCH + 600 * k)
        assert code == 1
    assert len(led.posts) == 1

    led.publish(27036)
    code, text = run(led, st, T0 + 3 * EPOCH)
    assert code == 0 and "on time" in text
    assert len(led.posts) == 2
    assert text_of(led) == (
        "RECOVERED: mechanism-1 ledger at https://fugalai.com/ledger/inference/v1 "
        "(checked from gw1): the ledger is on time again."
    )
    run(led, st, T0 + 3 * EPOCH + 600)
    assert len(led.posts) == 2


def test_a_second_incident_alerts_again(tmp_path):
    led, st = Ledger(), tmp_path / "s.json"
    run(led, st, T0)
    run(led, st, T0 + 2 * EPOCH)  # late
    led.publish(27036)
    run(led, st, T0 + 2 * EPOCH + 600)  # recovered
    run(led, st, T0 + 4 * EPOCH + 1200)  # late again, on the new newest epoch
    assert [text_of(led, i).split(":")[0] for i in range(3)] == ["PROBLEM", "RECOVERED", "PROBLEM"]
    assert "e00027036" in text_of(led, 2)


def test_a_failed_send_is_retried_and_the_state_not_advanced(tmp_path):
    led, st = Ledger(), tmp_path / "s.json"
    run(led, st, T0)
    sent = led.post
    led.post = lambda url, body, headers: 500
    code, text = run(led, st, T0 + 2 * EPOCH)
    assert code == 1 and "refused (HTTP 500)" in text and "tried again" in text
    assert json.loads(st.read_text())["problems"] == []
    led.post = sent
    run(led, st, T0 + 2 * EPOCH + 600)
    assert len(led.posts) == 1  # sent on the retry


def test_no_alert_settings_still_prints_and_exits_1(tmp_path):
    led, st = Ledger(), tmp_path / "s.json"
    run(led, st, T0, env={})
    code, text = run(led, st, T0 + 2 * EPOCH, env={})
    assert code == 1 and "late" in text and led.posts == []


def test_the_threshold_is_an_option(tmp_path):
    led, st = Ledger(), tmp_path / "s.json"
    run(led, st, T0, "--late-after-epochs", "1")
    assert run(led, st, T0 + EPOCH - 1, "--late-after-epochs", "1")[0] == 0
    code, text = run(led, st, T0 + EPOCH, "--late-after-epochs", "1")
    assert code == 1 and "72 minutes" in text and len(led.posts) == 1
    out = Out()
    assert check.run(["--ledger", BASE, "--late-after-epochs", "-1"], {}, out=out, host="gw1") == 2


def test_a_clock_that_went_back_does_not_alert(tmp_path):
    led, st = Ledger(), tmp_path / "s.json"
    run(led, st, T0 + 10 * EPOCH)
    code, _ = run(led, st, T0)
    assert code == 0 and led.posts == []


# ------------------------------------------------------------------ unreadable


def test_an_unreadable_ledger_is_announced_after_three_runs_and_keeps_the_clock(tmp_path):
    led, st = Ledger(), tmp_path / "s.json"
    run(led, st, T0)
    led.raises = OSError("connection refused: https://secret.example/")
    for k in (1, 2):
        code, text = run(led, st, T0 + 600 * k)
        assert code == 0 and "not yet announced" in text and led.posts == []
    code, text = run(led, st, T0 + 1800)
    assert code == 1 and "OSError" in text and "secret.example" not in text
    assert len(led.posts) == 1 and "cannot be read" in text_of(led)
    run(led, st, T0 + 2400)
    assert len(led.posts) == 1
    led.raises = None
    code, _ = run(led, st, T0 + 3000)
    assert code == 0 and text_of(led).startswith("RECOVERED")
    assert json.loads(st.read_text())["first_seen"] == T0  # the epoch's clock ran on


@pytest.mark.parametrize(
    ("status", "body", "words"),
    [
        (503, b"", "answered HTTP 503"),
        (200, b"not json", "not in its published shape"),
        (200, b'{"epochs": [{"epoch_id": "e1"}]}', "not in its published shape"),
        (200, b'{"epochs": []}', "lists no epoch"),
    ],
)
def test_a_bad_index_is_one_plain_sentence(status, body, words):
    led = Ledger()
    led.index_status, led.index_body = status, body
    obs = ledger_late.read_newest(BASE, led.http)
    assert obs.newest is None and words in (obs.error or "")


def test_no_marker_anywhere_is_unreadable():
    led = Ledger()
    led.markers.clear()
    obs = ledger_late.read_newest(BASE, led.http)
    assert obs.newest is None and "_FINALIZED" in (obs.error or "")
    assert len([r for r in led.requests if r.endswith("_FINALIZED")]) == ledger_late.MARKER_TRIES


# ------------------------------------------------------------------ dry run


def test_dry_run_prints_the_alert_and_sends_and_writes_nothing(tmp_path):
    led, st = Ledger(), tmp_path / "s.json"
    code, text = run(led, st, T0, "--late-after-epochs", "0", "--dry-run")
    assert code == 1
    assert "DRY RUN: nothing sent. Would send:" in text
    assert "PROBLEM: mechanism-1 ledger at" in text and "e00027036" in text
    assert led.posts == [] and not st.exists()
    assert BOT not in text and TG["FUGAL_ALERT_CHAT_ID"] not in text


def test_the_bot_token_never_reaches_the_output(tmp_path):
    led, st = Ledger(), tmp_path / "s.json"
    run(led, st, T0)
    _, text = run(led, st, T0 + 2 * EPOCH)
    assert BOT not in text and TG["FUGAL_ALERT_CHAT_ID"] not in text
