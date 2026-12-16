"""``fugal-gateway check --outside``: the probe of the sealed gateway from another machine.
The network, the clock and the certificate are faked; nothing here opens a socket."""

from __future__ import annotations

import json
import ssl
import urllib.parse

import pytest

from fugal_gateway import check, cli, outside

BASE = "https://api.fugalai.com"
TOKEN = "ops-token-0123456789abcdef-SECRET"
BOT = "123456:SECRET-BOT-TOKEN-abcdef"
TG = {
    "FUGAL_ALERT_KIND": "telegram",
    "FUGAL_ALERT_URL": f"https://api.telegram.org/bot{BOT}/sendMessage",
    "FUGAL_ALERT_CHAT_ID": "-1009876543210",
}
HEAD = "ab" * 32
OTHER = "cd" * 32


class Out:
    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s


class Td:
    """A fake gateway: one handler per path, each replaceable by a test."""

    def __init__(self):
        self.requests: list[tuple[str, str, dict, bytes | None]] = []
        self.clock = 0.0
        self.route_takes = 0.5
        self.ops_problems: list[str] = []
        self.handlers = {
            "/health": lambda: (200, {"status": "ok", "router": {"head_sha256": HEAD}}),
            "/v1/prices": lambda: (200, {"models": [{"id": "fugal/auto"}]}),
            "/v1/route": self.route,
            "/ops/v1/health": self.ops,
        }
        self.posts: list[tuple[str, bytes, dict]] = []

    def route(self):
        self.clock += self.route_takes
        return 200, {"ranked": [{"model": "m"}]}

    def ops(self):
        return 200, {"status": "ok", "problems": list(self.ops_problems)}

    def http(self, method, url, headers, body, timeout):
        parts = urllib.parse.urlsplit(url)
        self.requests.append((method, url, dict(headers), body))
        if parts.path == "/attestation":
            nonce = urllib.parse.parse_qs(parts.query)["nonce"][0]
            handler = self.handlers.get(
                "/attestation",
                lambda: (200, {"schema": "fugal-gateway-attestation/1", "nonce": nonce}),
            )
        else:
            handler = self.handlers[parts.path]
        result = handler()
        if isinstance(result, Exception):
            raise result
        status, doc = result
        return status, json.dumps(doc).encode()

    def post(self, url, body, headers):
        self.posts.append((url, body, dict(headers)))
        return 200


def run(td, *args, env=None, state=None, cert=lambda host, port, t: 60.0, now=1_000_000.0):
    out = Out()
    argv = ["--outside", BASE, *args] + (["--state", str(state)] if state else [])
    code = check.run(
        argv,
        dict(env or {}),
        post=td.post,
        out=out,
        host="gw1",
        http=td.http,
        cert=cert,
        clock=lambda: now,
    )
    return code, out.text


def problems_of(td, **kw):
    prober = outside.Prober(BASE, td.http, cert=lambda h, p, t: 60.0, clock=lambda: td.clock, **kw)
    return prober.run()


def alert_text(td, i=-1):
    return urllib.parse.parse_qs(td.posts[i][1].decode())["text"][0]


# ------------------------------------------------------------------ the probes


def test_everything_passing_is_exit_0_one_sentence_and_no_alert(tmp_path):
    td = Td()
    code, text = run(td, state=tmp_path / "s.json", env=TG)
    assert code == 0 and text == "The outside checks all pass.\n"
    assert td.posts == []


def test_each_probe_asks_the_way_a_customer_does():
    td = Td()
    problems_of(td)
    asked = {(m, urllib.parse.urlsplit(u).path) for m, u, _, _ in td.requests}
    assert asked == {
        ("GET", "/health"),
        ("GET", "/v1/prices"),
        ("POST", "/v1/route"),
        ("GET", "/attestation"),
    }
    route = next(r for r in td.requests if r[1].endswith("/v1/route"))
    assert json.loads(route[3]) == {"query": outside.ROUTE_QUERY}
    # No credential goes anywhere without an operator token.
    assert all("authorization" not in h for _, _, h, _ in td.requests)


@pytest.mark.parametrize(
    ("path", "result", "words"),
    [
        ("/health", (503, {}), "answered /health with HTTP 503"),
        ("/health", (200, {"status": "degraded"}), "reports status 'degraded'"),
        ("/v1/prices", (500, {}), "answered /v1/prices with HTTP 500"),
        ("/v1/prices", (200, {"models": []}), "/v1/prices with no model"),
        ("/v1/route", (502, {}), "answered /v1/route with HTTP 502"),
        ("/v1/route", (200, {"ranked": []}), "/v1/route with no pick"),
        ("/attestation", (404, {}), "answered /attestation with HTTP 404"),
        (
            "/attestation",
            (200, {"schema": "something/2", "nonce": "x"}),
            "a schema other than fugal-gateway-attestation/1",
        ),
        (
            "/attestation",
            (200, {"schema": "fugal-gateway-attestation/1", "nonce": "not-yours"}),
            "did not echo the nonce",
        ),
    ],
)
def test_a_bad_answer_is_one_plain_sentence(path, result, words):
    td = Td()
    td.handlers[path] = lambda: result
    found = problems_of(td).problems
    assert len(found) == 1 and words in found[0]


def test_a_connection_failure_names_the_class_and_never_its_text():
    td = Td()
    td.handlers["/health"] = lambda: ConnectionRefusedError(f"refused {BASE} {TOKEN}")
    (sentence,) = problems_of(td).problems
    assert sentence == "api.fugalai.com is not answering /health (ConnectionRefusedError)."


def test_rate_limited_public_answers_are_not_problems():
    td = Td()
    for path in ("/v1/prices", "/v1/route", "/attestation"):
        td.handlers[path] = lambda: (429, {})
    assert problems_of(td).problems == []


def test_a_slow_route_pick_is_a_problem_and_a_fast_one_is_not():
    td = Td()
    td.route_takes = 4.0
    assert problems_of(td).problems == []
    td.route_takes = 12.0
    (sentence,) = problems_of(td).problems
    assert sentence == "A free /v1/route pick took longer than 10 s."


def test_a_route_that_times_out_is_reported_as_slow():
    td = Td()
    td.handlers["/v1/route"] = lambda: TimeoutError("timed out")
    (sentence,) = problems_of(td, route_limit_s=3.0).problems
    assert sentence == "A free /v1/route pick took longer than 3 s."


@pytest.mark.parametrize(
    ("days", "words"),
    [
        (60.0, None),
        (13.5, "expires in under 14 days"),
        (2.0, "expires in under 3 days"),
        (-1.0, "has expired"),
    ],
)
def test_certificate_days_left(days, words):
    td = Td()
    prober = outside.Prober(BASE, td.http, cert=lambda h, p, t: days, clock=lambda: td.clock)
    found = prober.certificate()
    assert (found == []) if words is None else (words in found[0])


def test_a_certificate_that_does_not_verify_is_a_problem():
    td = Td()

    def bad(host, port, timeout):
        raise ssl.SSLCertVerificationError(f"hostname mismatch {TOKEN}")

    found = outside.Prober(BASE, td.http, cert=bad).certificate()
    assert found == [
        "The TLS certificate of api.fugalai.com does not verify (SSLCertVerificationError)."
    ]


def test_the_sentences_carry_no_changing_number():
    """So the state-change alert fires once per problem, not once a minute."""
    td = Td()
    td.handlers["/health"] = lambda: (503, {})
    a = problems_of(td).problems
    b = problems_of(td).problems
    assert a == b


# ------------------------------------------------------------------ the operator view


def test_the_operator_view_is_read_with_the_token_and_only_then():
    td = Td()
    assert problems_of(td, ops_token=TOKEN).problems == []
    ops = [r for r in td.requests if "/ops/v1/" in r[1]]
    assert len(ops) == 1 and ops[0][2]["authorization"] == f"Bearer {TOKEN}"
    td2 = Td()
    problems_of(td2)
    assert not [r for r in td2.requests if "/ops/v1/" in r[1]]


def test_the_journal_problems_come_through_as_the_gateways_own_sentences():
    td = Td()
    td.ops_problems = [
        "Journal rows are open past their deadline: nothing is reconciling.",
        "Settlement is failing: billing has not confirmed a charge for over 15 minutes.",
        "The reconciler's last pass failed (OperationalError).",
    ]
    found = problems_of(td, ops_token=TOKEN).problems
    assert found == [f"Operator view: {p}" for p in td.ops_problems]


@pytest.mark.parametrize("status", [401, 404])
def test_a_refused_token_is_a_warning_that_does_not_quote_it(status):
    td = Td()
    td.handlers["/ops/v1/health"] = lambda: (status, {})
    found = problems_of(td, ops_token=TOKEN)
    assert found.problems == []
    (sentence,) = found.warnings
    assert f"HTTP {status}" in sentence and TOKEN not in sentence


def test_an_operator_view_that_is_down_is_a_warning():
    td = Td()
    td.handlers["/ops/v1/health"] = lambda: OSError(TOKEN)
    (sentence,) = problems_of(td, ops_token=TOKEN).warnings
    assert sentence == "The operator view of api.fugalai.com is not answering (OSError)."


def test_an_operator_health_without_a_problems_list_is_a_warning():
    td = Td()
    td.handlers["/ops/v1/health"] = lambda: (200, {"status": "ok"})
    (sentence,) = problems_of(td, ops_token=TOKEN).warnings
    assert "gave no problems list" in sentence


def test_the_token_never_reaches_the_output_the_alert_or_the_state(tmp_path):
    td = Td()
    td.handlers["/ops/v1/health"] = lambda: (401, {})
    state = tmp_path / "s.json"
    code, text = run(td, "--confirm", "1", state=state, env={**TG, "FUGAL_OPS_TOKEN": TOKEN})
    assert code == 0 and "refused the check's token" in alert_text(td)
    assert TOKEN not in text and TOKEN not in alert_text(td) and TOKEN not in state.read_text()
    assert BOT not in text


def test_a_token_file_must_be_private_and_is_read(tmp_path):
    f = tmp_path / "ops-token"
    f.write_text(TOKEN + "\n")
    f.chmod(0o644)
    td = Td()
    code, text = run(td, "--ops-token-file", str(f))
    assert code == 2 and "mode 0600" in text and TOKEN not in text
    f.chmod(0o600)
    code, _ = run(td, "--ops-token-file", str(f))
    assert code == 0
    assert any(h.get("authorization") == f"Bearer {TOKEN}" for _, _, h, _ in td.requests)


def test_a_missing_or_empty_token_file_is_a_misconfiguration(tmp_path):
    code, text = run(Td(), "--ops-token-file", str(tmp_path / "nope"))
    assert code == 2 and "cannot read the token file" in text
    f = tmp_path / "empty"
    f.write_text("\n")
    f.chmod(0o600)
    code, text = run(Td(), "--ops-token-file", str(f))
    assert code == 2 and "is empty" in text


def test_the_env_file_may_carry_the_token(tmp_path):
    f = tmp_path / "outside.env"
    f.write_text(f"FUGAL_OPS_TOKEN={TOKEN}\nOTHER=1\n")
    f.chmod(0o600)
    td = Td()
    code, _ = run(td, "--env-file", str(f))
    assert code == 0
    assert any(h.get("authorization") == f"Bearer {TOKEN}" for _, _, h, _ in td.requests)


# ------------------------------------------------------------------ alerts on a change only


def test_a_problem_is_announced_when_two_runs_in_a_row_see_it_then_never_again(tmp_path):
    td, state = Td(), tmp_path / "s.json"
    run(td, state=state, env=TG)  # a clean first run: no record, nothing to say
    td.handlers["/v1/prices"] = lambda: (500, {})
    code, text = run(td, state=state, env=TG)
    assert code == 1 and "first sighting" in text and td.posts == []
    code, text = run(td, state=state, env=TG)
    assert code == 1 and "first sighting" not in text and len(td.posts) == 1
    sent = alert_text(td)
    assert sent.startswith("PROBLEM: api.fugalai.com (checked from gw1):")
    assert "/v1/prices with HTTP 500" in sent
    for _ in range(3):
        run(td, state=state, env=TG)
    assert len(td.posts) == 1  # the same problem is not said twice


def test_a_one_minute_blip_is_never_announced(tmp_path):
    td, state = Td(), tmp_path / "s.json"
    run(td, state=state, env=TG)
    td.handlers["/health"] = lambda: (503, {})
    run(td, state=state, env=TG)
    td.handlers["/health"] = lambda: (200, {"status": "ok", "router": {"head_sha256": HEAD}})
    run(td, state=state, env=TG)
    run(td, state=state, env=TG)
    assert td.posts == []


def test_recovery_is_announced_at_once(tmp_path):
    td, state = Td(), tmp_path / "s.json"
    td.handlers["/health"] = lambda: (503, {})
    run(td, state=state, env=TG)
    run(td, state=state, env=TG)
    assert len(td.posts) == 1
    td.handlers["/health"] = lambda: (200, {"status": "ok", "router": {"head_sha256": HEAD}})
    code, _ = run(td, state=state, env=TG)
    assert code == 0 and len(td.posts) == 2
    assert (
        alert_text(td) == "RECOVERED: api.fugalai.com (checked from gw1): all outside checks pass."
    )


def test_confirm_1_announces_at_once(tmp_path):
    td = Td()
    td.handlers["/health"] = lambda: (503, {})
    run(td, "--confirm", "1", state=tmp_path / "s.json", env=TG)
    assert len(td.posts) == 1


def test_a_new_problem_is_a_change_and_the_message_lists_both(tmp_path):
    td, state = Td(), tmp_path / "s.json"
    td.handlers["/health"] = lambda: (503, {})
    run(td, state=state, env=TG)
    run(td, state=state, env=TG)
    td.handlers["/v1/prices"] = lambda: (500, {})
    run(td, state=state, env=TG)
    run(td, state=state, env=TG)
    assert len(td.posts) == 2
    sent = alert_text(td)
    assert sent.count("\n- ") == 2 and len(sent) < 400


def test_a_failed_send_is_retried_on_the_next_run(tmp_path):
    td, state = Td(), tmp_path / "s.json"
    td.handlers["/health"] = lambda: (503, {})
    td.post = lambda url, body, headers: (td.posts.append((url, body, headers)), 500)[1]
    run(td, "--confirm", "1", state=state, env=TG)
    code, text = run(td, "--confirm", "1", state=state, env=TG)
    assert len(td.posts) == 2 and "will be tried again" in text and BOT not in text


def test_without_alert_settings_it_still_prints_and_exits_1(tmp_path):
    td = Td()
    td.handlers["/health"] = lambda: (503, {})
    code, text = run(td, state=tmp_path / "s.json")
    assert code == 1 and "HTTP 503" in text and td.posts == []


def test_a_clean_first_run_and_a_problem_on_the_first_run(tmp_path):
    td = Td()
    td.handlers["/health"] = lambda: (503, {})
    run(td, state=tmp_path / "s.json", env=TG)  # no history to confirm with: announced
    assert len(td.posts) == 1


# ------------------------------------------------------------------ the head


def pointer(tmp_path, head=HEAD):
    f = tmp_path / "current.json"
    f.write_text(json.dumps({"version": 1, "head_sha256": head}))
    return f


def test_a_served_head_that_differs_waits_out_its_grace(tmp_path):
    td, state = Td(), tmp_path / "s.json"
    ptr = pointer(tmp_path, OTHER)
    args = ("--expect-head-pointer", str(ptr), "--head-grace-s", "1800")
    code, text = run(td, *args, state=state, env=TG, now=1000.0)
    assert code == 0 and td.posts == []
    code, text = run(td, *args, state=state, env=TG, now=1000.0 + 1799)
    assert code == 0
    run(td, *args, state=state, env=TG, now=1000.0 + 1801)
    code, text = run(td, *args, state=state, env=TG, now=1000.0 + 1861)
    assert code == 1 and "head other than the one the production server's follower expects" in text
    assert len(td.posts) == 1


def test_a_head_that_catches_up_resets_the_grace(tmp_path):
    td, state = Td(), tmp_path / "s.json"
    ptr = pointer(tmp_path, OTHER)
    args = ("--expect-head-pointer", str(ptr), "--head-grace-s", "100")
    run(td, *args, state=state, now=0.0)
    ptr.write_text(json.dumps({"head_sha256": HEAD}))
    run(td, *args, state=state, now=50.0)
    assert json.loads(state.read_text())["head_mismatch_since"] is None


def test_a_missing_pointer_expects_nothing_and_an_unreadable_one_is_said(tmp_path):
    td = Td()
    code, _ = run(td, "--expect-head-pointer", str(tmp_path / "none.json"))
    assert code == 0
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    code, text = run(td, "--expect-head-pointer", str(bad))
    assert code == 1 and "holds no head_sha256" in text


def test_the_head_check_is_off_unless_asked():
    td = Td()
    td.handlers["/health"] = lambda: (200, {"status": "ok", "router": {"head_sha256": OTHER}})
    assert problems_of(td).problems == []


# ------------------------------------------------------------------ the command line


def test_the_cli_routes_check_outside_to_this_mode(monkeypatch, capsys):
    seen = {}

    def fake_run(argv, env, **kw):
        seen["argv"] = list(argv)
        return 0

    monkeypatch.setattr(check, "run", fake_run)
    assert cli.main(["check", "--outside", BASE, "--confirm", "2"]) == 0
    assert seen["argv"] == ["--outside", BASE, "--confirm", "2"]


def test_the_test_message_still_works_beside_outside():
    td = Td()
    out = Out()
    code = check.run(["--outside", BASE, "--test"], dict(TG), post=td.post, out=out, host="gw1")
    assert code == 0 and "TEST from fugal-gateway check on gw1" in alert_text(td)


def test_the_local_check_is_unchanged_without_outside():
    assert check.alert_text(None, ["x"], "gw1") == "PROBLEM: fugal-gateway on gw1:\n- x"
    assert (
        check.alert_text(["x"], [], "gw1")
        == "RECOVERED: fugal-gateway on gw1: the gateway is up and reports no problem."
    )


# ------------------------------------------------------------------ standing operator warnings

STANDING = [
    "The price of route saygm/x could not be refreshed: PriceRowError.",
    "Router-menu model acme/y has no official price row.",
    "The SayGM attestation entry is provisional.",
]
ENV_OPS = {**TG, "FUGAL_OPS_TOKEN": TOKEN}


def wrun(td, tmp_path, *extra, ignore=None, now=1_000_000.0):
    """One run with the operator token, confirm 1, a state file and an ignore file."""
    f = tmp_path / "ignore.txt"
    f.write_text(ignore or "")
    return run(
        td, "--confirm", "1", "--ignore-file", str(f), *extra,
        state=tmp_path / "s.json", env=ENV_OPS, now=now,
    )  # fmt: skip


def texts(td):
    return [alert_text(td, i) for i in range(len(td.posts))]


def test_a_warning_never_fails_the_run_and_is_announced_once(tmp_path):
    td = Td()
    td.ops_problems = list(STANDING)
    code, text = wrun(td, tmp_path)
    assert code == 0 and "all pass" in text and "3 operator warnings standing" in text
    assert len(td.posts) == 1 and alert_text(td).startswith("NOTICE:")
    assert all(w in alert_text(td) for w in STANDING)
    for _ in range(4):
        assert wrun(td, tmp_path)[0] == 0
    assert len(td.posts) == 1  # standing means silent


def test_an_outage_while_warnings_stand_is_a_problem_alert_and_recovers(tmp_path):
    td = Td()
    td.ops_problems = list(STANDING)
    wrun(td, tmp_path)
    td.handlers["/v1/prices"] = lambda: (500, {})
    code, text = wrun(td, tmp_path)
    assert code == 1 and "/v1/prices with HTTP 500" in text
    assert len(td.posts) == 2 and alert_text(td).startswith("PROBLEM:")
    assert "NOTICE" not in alert_text(td) and STANDING[0] not in alert_text(td)
    td.handlers["/v1/prices"] = lambda: (200, {"models": [{"id": "m"}]})
    code, _ = wrun(td, tmp_path)
    assert code == 0 and len(td.posts) == 3
    assert (
        alert_text(td) == "RECOVERED: api.fugalai.com (checked from gw1): all outside checks pass."
    )


def test_a_gateway_that_is_down_while_warnings_stand_alerts_and_clears_nothing(tmp_path):
    td = Td()
    td.ops_problems = list(STANDING)
    wrun(td, tmp_path)
    td.handlers["/health"] = lambda: (503, {})
    td.handlers["/ops/v1/health"] = lambda: OSError("down")
    code, _ = wrun(td, tmp_path)
    assert code == 1
    kinds = [t.split(":")[0] for t in texts(td)]
    assert kinds == ["NOTICE", "PROBLEM", "NOTICE"]  # the last: the view itself is down
    assert "is not answering" in alert_text(td)
    td.handlers["/health"] = lambda: (200, {"status": "ok", "router": {"head_sha256": HEAD}})
    td.handlers["/ops/v1/health"] = td.ops
    wrun(td, tmp_path)
    kinds = [t.split(":")[0] for t in texts(td)]
    # The standing three were not "cleared" by the outage; only the view's own warning is.
    assert kinds[3:] == ["RECOVERED", "CLEARED"] or kinds[3:] == ["CLEARED", "RECOVERED"]
    assert STANDING[0] not in "".join(t for t in texts(td) if t.startswith("CLEARED"))


def test_a_new_warning_is_one_alert_and_only_the_new_one(tmp_path):
    td = Td()
    td.ops_problems = STANDING[:2]
    wrun(td, tmp_path)
    td.ops_problems = STANDING
    wrun(td, tmp_path)
    wrun(td, tmp_path)
    assert len(td.posts) == 2
    sent = alert_text(td)
    assert sent.startswith("NOTICE:") and STANDING[2] in sent and STANDING[0] not in sent


def test_a_cleared_warning_is_one_alert(tmp_path):
    td = Td()
    td.ops_problems = STANDING
    wrun(td, tmp_path)
    td.ops_problems = STANDING[:2]
    wrun(td, tmp_path)
    wrun(td, tmp_path)
    assert len(td.posts) == 2
    sent = alert_text(td)
    assert sent.startswith("CLEARED:") and STANDING[2] in sent and STANDING[0] not in sent


def test_an_ignored_warning_is_never_announced_and_dropping_it_is_silent(tmp_path):
    td = Td()
    td.ops_problems = STANDING
    ignore = "# acknowledged 2026-12-15\n\nPriceRowError\nno official price row\n"
    code, text = wrun(td, tmp_path, ignore=ignore)
    assert code == 0 and "1 operator warning standing" in text
    assert len(td.posts) == 1 and STANDING[2] in alert_text(td)
    assert STANDING[0] not in alert_text(td) and STANDING[1] not in alert_text(td)
    # Ignoring the last one too: it drops from the state without a "cleared" message.
    code, text = wrun(td, tmp_path, ignore="provisional")
    assert len(td.posts) == 2  # the two now-unignored ones are new
    wrun(td, tmp_path, ignore="PriceRowError\nofficial price row\nPROVISIONAL")
    assert len(td.posts) == 2


def test_everything_ignored_is_silent_and_says_all_pass(tmp_path):
    td = Td()
    td.ops_problems = STANDING
    code, text = wrun(td, tmp_path, ignore="route\nrouter-menu\nSayGM")
    assert code == 0 and text == "The outside checks all pass.\n" and td.posts == []


def test_a_missing_ignore_file_is_fine_and_an_unreadable_one_is_a_warning(tmp_path):
    td = Td()
    state = tmp_path / "s.json"
    missing = str(tmp_path / "none.txt")
    code, _ = run(td, "--ignore-file", missing, state=state, env=ENV_OPS)
    assert code == 0 and td.posts == []
    d = tmp_path / "dir.txt"
    d.mkdir()  # reading a directory fails
    code, text = run(td, "--confirm", "1", "--ignore-file", str(d), state=state, env=ENV_OPS)
    assert code == 0 and "ignore file" in alert_text(td)


def test_journal_problems_count_as_problems_not_warnings(tmp_path):
    td = Td()
    td.ops_problems = [
        "Journal rows are open past their deadline: nothing is reconciling.",
        STANDING[0],
    ]
    code, text = wrun(td, tmp_path, ignore="Journal rows")  # the ignore file cannot hide them
    assert code == 1 and "Journal rows are open" in text
    kinds = [t.split(":")[0] for t in texts(td)]
    assert kinds == ["PROBLEM", "NOTICE"]


def test_a_warning_waits_for_confirm_like_a_problem(tmp_path):
    td, state = Td(), tmp_path / "s.json"
    f = tmp_path / "i.txt"
    f.write_text("")
    args = ("--ignore-file", str(f))
    run(td, *args, state=state, env=ENV_OPS)  # a clean run first, so there is history
    td.ops_problems = [STANDING[0]]
    run(td, *args, state=state, env=ENV_OPS)
    assert td.posts == []
    run(td, *args, state=state, env=ENV_OPS)
    assert len(td.posts) == 1


def test_an_old_state_with_operator_sentences_does_not_announce_a_recovery(tmp_path):
    state = tmp_path / "s.json"
    state.write_text(json.dumps({"problems": ["Operator view: The price of route r failed."]}))
    td = Td()
    wrun(td, tmp_path)
    assert td.posts == []
