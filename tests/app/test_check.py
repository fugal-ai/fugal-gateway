"""``fugal-gateway check``: one sentence and an exit code, alerts on a change of state only,
a labelled test message, and no token or chat id ever printed. The network is faked."""

from __future__ import annotations

import json
import os
import urllib.parse

import pytest

from fugal_gateway import check, cli

TOKEN = "123456:SECRET-BOT-TOKEN-abcdef"
CHAT = "-1009876543210"
TG = {
    "FUGAL_ALERT_KIND": "telegram",
    "FUGAL_ALERT_URL": f"https://api.telegram.org/bot{TOKEN}/sendMessage",
    "FUGAL_ALERT_CHAT_ID": CHAT,
}
KEY_REFUSED = (
    "Supplier openrouter refused the gateway's key; replace FUGAL_API_KEY or top up the account."
)


class Out:
    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s


class Net:
    """A fake /health and a fake alert endpoint."""

    def __init__(self, problems=(), status=200, down=False, post_status=200):
        self.health = {"status": "ok", "problems": list(problems)}
        self.status, self.down, self.post_status = status, down, post_status
        self.posts: list[tuple[str, bytes, dict]] = []

    def get(self, url):
        if self.down:
            raise ConnectionRefusedError("refused")
        return self.status, json.dumps(self.health).encode()

    def post(self, url, body, headers):
        self.posts.append((url, body, dict(headers)))
        if self.post_status == -1:
            raise TimeoutError(f"timed out talking to {url}")  # a message quoting the URL
        return self.post_status


def run(net, *args, env=None, state=None):
    out = Out()
    argv = [*args] + (["--state", str(state)] if state else [])
    code = check.run(argv, dict(env or {}), get=net.get, post=net.post, out=out, host="gw1")
    return code, out.text


def sent_text(net, i=-1) -> str:
    return urllib.parse.parse_qs(net.posts[i][1].decode())["text"][0]


def test_up_and_clean_is_exit_0_with_one_sentence(tmp_path):
    code, text = run(Net(), state=tmp_path / "s.json")
    assert code == 0 and text == "The gateway is up and reports no problem.\n"


def test_down_is_exit_1_and_says_so():
    code, text = run(Net(down=True))
    assert code == 1
    assert text.strip() == (
        "The gateway at http://127.0.0.1:8090 is not answering (ConnectionRefusedError)."
    )


def test_a_problem_is_exit_1_with_the_first_sentence_and_a_count():
    code, text = run(Net(problems=[KEY_REFUSED, "Settlement is failing: x."]))
    assert code == 1 and text.strip() == KEY_REFUSED + " (and 1 more)"


def test_the_public_view_is_not_enough():
    net = Net()
    del net.health["problems"]
    code, text = run(net)
    assert code == 1 and "operator view" in text


def test_alerts_go_out_on_a_change_of_state_only(tmp_path):
    state = tmp_path / "state.json"
    net = Net()
    assert run(net, env=TG, state=state)[0] == 0
    assert net.posts == []  # a fresh install that is fine is not news
    net.health["problems"] = [KEY_REFUSED]
    assert run(net, env=TG, state=state)[0] == 1
    assert len(net.posts) == 1
    assert sent_text(net) == f"PROBLEM: fugal-gateway on gw1:\n- {KEY_REFUSED}"
    url, body, headers = net.posts[0]
    assert url == TG["FUGAL_ALERT_URL"] and urllib.parse.parse_qs(body.decode())["chat_id"] == [
        CHAT
    ]
    run(net, env=TG, state=state)
    run(net, env=TG, state=state)
    assert len(net.posts) == 1  # the same problem again: silence
    net.down = True
    run(net, env=TG, state=state)
    assert len(net.posts) == 2 and "not answering" in sent_text(net)
    net.down = False
    net.health["problems"] = []
    assert run(net, env=TG, state=state)[0] == 0
    assert len(net.posts) == 3
    assert sent_text(net).startswith("RECOVERED: fugal-gateway on gw1")
    run(net, env=TG, state=state)
    assert len(net.posts) == 3


def test_a_failed_send_is_retried_next_run_and_never_shows_a_secret(tmp_path):
    state = tmp_path / "state.json"
    net = Net(problems=[KEY_REFUSED], post_status=-1)
    code, text = run(net, env=TG, state=state)
    assert (
        code == 1 and "Alert not sent: the telegram alert could not be sent (TimeoutError)" in text
    )
    assert TOKEN not in text and CHAT not in text
    net.post_status = 403
    code, text = run(net, env=TG, state=state)
    assert "refused (HTTP 403)" in text and TOKEN not in text
    net.post_status = 200
    run(net, env=TG, state=state)
    assert len(net.posts) == 3  # sent at last
    run(net, env=TG, state=state)
    assert len(net.posts) == 3


def test_with_no_alert_settings_it_still_reports_and_exits_non_zero(tmp_path):
    net = Net(problems=[KEY_REFUSED])
    code, text = run(net, state=tmp_path / "s.json")
    assert code == 1 and text.strip() == KEY_REFUSED and net.posts == []


def test_the_test_flag_sends_one_labelled_message():
    net = Net()
    code, text = run(net, "--test", env=TG)
    assert code == 0 and text.strip() == "Test alert sent."
    assert sent_text(net).startswith("TEST from fugal-gateway check on gw1")
    assert "nothing is wrong" in sent_text(net)
    code, text = run(Net(), "--test")
    assert code == 2 and "no alert is configured" in text


@pytest.mark.parametrize(
    ("kind", "content_type"),
    [("ntfy", "text/plain; charset=utf-8"), ("discord", "application/json")],
)
def test_the_other_kinds_match_the_subnet_watcher(kind, content_type):
    url, body, headers = check.build_request(kind, "https://alerts.example/x", "", "PROBLEM: y")
    assert headers["Content-Type"] == content_type
    if kind == "discord":
        assert json.loads(body) == {"content": "PROBLEM: y"}
    else:
        assert headers["Title"] == "fugal-gateway" and headers["Priority"] == "high"


def test_half_made_settings_are_refused_without_quoting_them():
    for env in (
        {**TG, "FUGAL_ALERT_CHAT_ID": ""},
        {**TG, "FUGAL_ALERT_KIND": "pager"},
        {**TG, "FUGAL_ALERT_URL": f"http://api.telegram.org/bot{TOKEN}/sendMessage"},
    ):
        code, text = run(Net(), env=env)
        assert code == 2 and text.startswith("Check misconfigured") and TOKEN not in text


def test_the_env_file_must_be_private(tmp_path):
    f = tmp_path / "check.env"
    f.write_text("".join(f"{k}={v}\n" for k, v in TG.items()) + "OTHER=ignored\n")
    os.chmod(f, 0o644)
    code, text = run(Net(), "--test", "--env-file", str(f))
    assert code == 2 and "mode 0600" in text and TOKEN not in text
    os.chmod(f, 0o600)
    net = Net()
    code, text = run(net, "--test", "--env-file", str(f))
    assert code == 0 and len(net.posts) == 1


def test_alert_text_rules():
    assert check.alert_text(None, [], "h") is None
    assert check.alert_text([], [], "h") is None
    assert check.alert_text(["a"], ["a"], "h") is None
    assert check.alert_text(["a"], [], "h").startswith("RECOVERED")
    assert check.alert_text(["a"], ["b"], "h") == "PROBLEM: fugal-gateway on h:\n- b"


def test_the_cli_runs_the_check(monkeypatch):
    seen = {}

    def fake_run(argv, env=None, *, out=None, **kw):
        seen["argv"] = argv
        return 7

    monkeypatch.setattr(check, "run", fake_run)
    assert cli.main(["check", "--url", "http://127.0.0.1:9"], {}) == 7
    assert seen["argv"] == ["--url", "http://127.0.0.1:9"]
