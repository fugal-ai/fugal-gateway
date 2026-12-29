"""The sealed gateway's TLS front, dstack compose and release script (deploy/tdx/, build
steps 6 and 7). Nothing here talks to GCP, Docker or a network: the release script is run
in its default dry-run mode with subprocess forbidden."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TDX = ROOT / "deploy" / "tdx"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, TDX / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


app_compose = _load("app_compose")
release = _load("release")

COMPOSE = (TDX / "docker-compose.yaml").read_text(encoding="utf-8")
PINS = json.loads((TDX / "pins.json").read_text(encoding="utf-8"))


# --- app-compose.json ---------------------------------------------------------------------


def test_render_reproduces_dstack_clouds_bytes_for_the_relay():
    # fugal-subnet deploy/relay: docker-compose.yaml of relay image 2 and its frozen
    # app-compose.json, whose sha256 is the relay's published compose hash.
    compose = (FIXTURES / "relay-docker-compose.yaml").read_text(encoding="utf-8")
    obj = dict(app_compose.SETTINGS, name="fugal-relay", docker_compose_file=compose)
    obj["pre_launch_script"] = DSTACK_DEFAULT_PRELAUNCH
    raw = json.dumps(obj, indent=2).encode()
    assert (
        hashlib.sha256(raw).hexdigest()
        == "95f8572b85cfb01adb006b5244e3e79c603a36295576fc3b4327cb721eaf8aa1"
    )


def test_the_settings_are_the_relays():
    s = app_compose.SETTINGS
    assert s["key_provider"] == "tpm" and s["allowed_envs"] == [] and s["key_provider_id"] == ""
    assert not any(s[k] for k in ("public_logs", "public_sysinfo", "public_tcbinfo"))
    assert s["gateway_enabled"] is False and s["no_instance_id"] is False
    assert s["name"] == "fugal-gateway"


DSTACK_DEFAULT_PRELAUNCH = "#!/bin/sh\n# Prelaunch script - runs before starting containers\n"


def test_prelaunch_pulls_exactly_the_composes_images_and_holds_no_secret():
    # The images are private (owner decision 2026-12-14), so the measured prelaunch pulls
    # them with the VM's metadata token: dstack-cloud's default header, then the pull.
    text = (TDX / "prelaunch.sh").read_text(encoding="utf-8")
    assert text.startswith(DSTACK_DEFAULT_PRELAUNCH)
    images = re.search(r"^IMAGES='([^']*)'$", text, re.M).group(1).split()
    assert sorted(images) == sorted(app_compose.IMAGE_LINE.findall(COMPOSE))
    assert all(app_compose.PINNED.match(i) for i in images)
    # The token comes from the metadata server at boot and is never written into the file.
    assert "computeMetadata/v1/instance/service-accounts/default/token" in text
    assert "--password-stdin" in text and 'rm -rf "$D"' in text
    for banned in ("password=", "--password ", "_json_key", "BEGIN PRIVATE", "ya29."):
        assert banned not in text, banned


def test_the_compose_is_ready_but_for_its_digests():
    assert app_compose.check_compose(COMPOSE, allow_placeholder=True) == []
    problems = app_compose.check_compose(COMPOSE)
    # Before a release only placeholders are left (none once its digests are filled in).
    assert all("placeholder" in p for p in problems)
    assert app_compose.check_compose(_filled(COMPOSE)) == []


def test_the_attestation_binds_the_name_the_tls_front_serves():
    # attest dials the TLS front and hashes the key served for FUGAL_ATTEST_PUBLIC_HOST.
    tls, attest = _service("tls"), _service("attest")
    name = re.search(r"FUGAL_TLS_NAME=(\S+)", tls).group(1)
    assert f"FUGAL_ATTEST_PUBLIC_HOST: {name}" in attest
    assert "FUGAL_ATTEST_TLS_CONNECT: tls:443" in attest
    ip = re.search(r"ipv4_address: (\S+)", tls).group(1)
    assert f"FUGAL_ATTEST_TRUSTED_PROXIES: {ip}/32" in attest
    other = _filled(COMPOSE).replace(
        f"FUGAL_ATTEST_PUBLIC_HOST: {name}", "FUGAL_ATTEST_PUBLIC_HOST: other.example"
    )
    assert any("differs from FUGAL_TLS_NAME" in p for p in app_compose.check_compose(other))
    # The Caddyfile serves that name with the certificate lego wrote; attest's settings
    # are ones the service reads.
    caddy = (TDX / "tls" / "Caddyfile").read_text(encoding="utf-8")
    assert "https://{$FUGAL_TLS_NAME}" in caddy and "reverse_proxy attest:8445" in caddy
    from fugal_gateway.attest.service import ATTEST_ENV

    for var in re.findall(r"^\s+(FUGAL_ATTEST_[A-Z_]+):", attest, re.M):
        assert var in ATTEST_ENV, var


def test_secrets_reach_only_the_containers_that_read_them():
    for name in ("gateway", "control"):
        svc = _service(name)
        assert "secrets:/run/fugal-secrets:ro" in svc, name
        assert "FUGAL_GATEWAY_SEALED_BUNDLE: /run/fugal-secrets/bundle.json" in COMPOSE
    assert "      - secrets:/run/fugal-secrets\n" in _service("attest")  # the one writer
    for name in ("live", "init"):
        assert "secrets:" not in _service(name), name
    attest = _service("attest")
    assert "FUGAL_ATTEST_SECRETS_DIR: /run/fugal-secrets" in attest
    assert "FUGAL_ATTEST_SECRETS_PERSIST: /var/lib/fugal/secrets/bundle.json" in attest
    assert re.search(
        r"^  secrets:\n    driver: local\n    driver_opts:\n      type: tmpfs", COMPOSE, re.M
    )
    assert "uid=10001,gid=10001" in COMPOSE
    # Every Python container runs as the one uid that owns the mode-600 files.
    assert 'user: "10001:10001"' in COMPOSE
    from fugal_gateway import sealed_bundle

    for var in sealed_bundle.FORBIDDEN_ENV:
        assert var not in COMPOSE, var


def test_the_commands_are_ones_the_image_has():
    from fugal_gateway import cli

    commands = set(cli.COMMANDS)
    for found in re.findall(r'command: \["([a-z-]+)"', COMPOSE):
        assert found in commands, found


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("image: a/b:latest\n", "not pinned"),
        ("image: a/b@sha256:" + "1" * 64 + "\nenvironment:\n  - X=${Y}\n", "'$'"),
        ("image: a/b@sha256:" + "1" * 64 + "\nenv_file: .env\n", "env_file"),
        ("image: a/b@sha256:" + "1" * 64 + "\ncommand: [x, --mock-attestation]\n", "--mock"),
        ("image: a/b@sha256:" + "1" * 64 + "\nprivileged: true\n", "privileged"),
        ("image: a/b@sha256:" + "1" * 64 + "\nvolumes: [/var/run/docker.sock:/s]\n", "Docker"),
    ],
)
def test_check_compose_refuses(text, problem):
    assert any(problem in p for p in app_compose.check_compose(text)), problem


def test_a_mock_flag_in_a_comment_is_only_a_comment():
    text = "image: a/b@sha256:" + "1" * 64 + "\n# NOT passed: --mock-attestation\n"
    assert app_compose.check_compose(text) == []


def _filled(text: str) -> str:
    """The compose with its digests and <placeholders> filled, as a release fills them."""
    text = text.replace("0" * 64, "ab" * 32)
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for value in set(re.findall(r"<[^<>\n]+>", code)):
        text = text.replace(value, "filled-value")
    return text


def test_freeze_writes_once_and_verify_accepts_it(tmp_path, monkeypatch):
    compose = _filled(COMPOSE)
    (tmp_path / "docker-compose.yaml").write_text(compose, encoding="utf-8")
    shutil.copy(TDX / "prelaunch.sh", tmp_path / "prelaunch.sh")
    monkeypatch.setattr(app_compose, "HERE", tmp_path)
    monkeypatch.setattr(app_compose, "COMPOSE", tmp_path / "docker-compose.yaml")
    monkeypatch.setattr(app_compose, "PRELAUNCH", tmp_path / "prelaunch.sh")
    tag = "gateway-tdx-v2026.12.20"
    assert app_compose.main(["freeze", "--tag", tag]) == 0
    frozen = tmp_path / f"app-compose.frozen-{tag}.json"
    raw = frozen.read_bytes()
    assert json.loads(raw)["docker_compose_file"] == compose
    assert app_compose.check_app_compose(raw) == []
    assert app_compose.main(["freeze", "--tag", tag]) == 1  # never rewritten
    assert app_compose.main(["verify", str(frozen), "--against", str(frozen)]) == 0
    reserialised = json.dumps(json.loads(raw), indent=4).encode()
    assert any("re-serialised" in p for p in app_compose.check_app_compose(reserialised))


def test_freeze_refuses_the_placeholder_and_a_bad_tag(tmp_path, monkeypatch):
    # The compose with its digests back to the placeholder (a release has filled them in).
    unfilled = re.sub(r"@sha256:[0-9a-f]{64}", "@sha256:" + "0" * 64, COMPOSE)
    (tmp_path / "docker-compose.yaml").write_text(unfilled, encoding="utf-8")
    shutil.copy(TDX / "prelaunch.sh", tmp_path / "prelaunch.sh")
    monkeypatch.setattr(app_compose, "HERE", tmp_path)
    monkeypatch.setattr(app_compose, "COMPOSE", tmp_path / "docker-compose.yaml")
    monkeypatch.setattr(app_compose, "PRELAUNCH", tmp_path / "prelaunch.sh")
    assert app_compose.main(["freeze", "--tag", "gateway-tdx-v2026.12.20"]) == 1
    assert app_compose.main(["freeze", "--tag", "latest"]) == 2
    assert not list(tmp_path.glob("app-compose.frozen-*"))


# --- the compose's shape ------------------------------------------------------------------


def _service(name: str) -> str:
    m = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z]+:\n|^volumes:)", COMPOSE, re.M | re.S)
    assert m, name
    return m.group(1)


def test_no_mapping_repeats_a_key():
    # docker compose refuses a mapping that names a key twice ("mapping key ... already
    # defined"), and inside a TD that is a boot that never starts: release 2026.12.15b had
    # FUGAL_GATEWAY_REGISTRY_CLIENT_HEADER twice in control's environment (a merge). A plain
    # indentation scan, so the test needs no YAML library: each block's keys must differ.
    stack: list[tuple[int, set[str]]] = [(-1, set())]
    repeats = []
    for n, line in enumerate(COMPOSE.splitlines(), 1):
        body = line.split(" #", 1)[0].rstrip()
        if not body.strip() or body.lstrip().startswith("#"):
            continue
        indent = len(body) - len(body.lstrip())
        m = re.match(r"\s*([A-Za-z0-9_.<-]+):(\s|$)", body)
        while stack and stack[-1][0] > indent:
            stack.pop()
        if body.lstrip().startswith("- ") or not m or m.group(1) == "<<":
            continue
        if stack[-1][0] < indent:
            stack.append((indent, set()))
        if m.group(1) in stack[-1][1]:
            repeats.append(f"line {n}: {m.group(1)}")
        stack[-1][1].add(m.group(1))
    assert repeats == []


def test_one_serving_process():
    assert COMPOSE.count('command: ["serve"]') == 1
    assert 'FUGAL_GATEWAY_PROCESSES: "1"' in _service("gateway")


def test_the_gateway_trusts_only_the_tls_containers_address():
    ip = re.search(r"ipv4_address: (\S+)", _service("tls")).group(1)
    assert f"FUGAL_GATEWAY_TRUSTED_PROXIES: {ip}\n" in _service("gateway")


def test_the_tls_address_is_never_handed_out_dynamically():
    # Compose starts the containers at once; a fixed address inside the dynamic range can be
    # taken by another container first ("Address already in use", first test TD 2026-12-15).
    import ipaddress

    ip = ipaddress.ip_address(re.search(r"ipv4_address: (\S+)", _service("tls")).group(1))
    subnet = ipaddress.ip_network(re.search(r"- subnet: (\S+)", COMPOSE).group(1))
    dynamic = ipaddress.ip_network(re.search(r"ip_range: (\S+)", COMPOSE).group(1))
    assert ip in subnet and dynamic.subnet_of(subnet) and ip not in dynamic


def test_only_tls_and_the_provisioning_port_are_published():
    published = re.findall(r'^\s+- "(\d+):(\d+)"', COMPOSE, re.M)
    assert sorted(published) == [("443", "443"), ("80", "80"), ("8444", "8444")]
    assert '"8444:8444"' in _service("attest")


def test_no_secret_and_no_debug_in_the_compose():
    lowered = COMPOSE.lower()
    for word in ("api_key=", "service_key=", "token=", "password", "debug"):
        assert word not in lowered, word
    assert "dstack.sock" in _service("attest")
    assert "dstack.sock" not in _service("gateway")


def test_the_router_is_pinned_and_the_follower_is_gone():
    gw = _service("gateway")
    assert re.search(r"^  follow:", COMPOSE, re.M) is None
    for line in (
        "FUGAL_GATEWAY_PINNED_HEAD: /app/data/pinned-head/current.json",
        "FUGAL_GATEWAY_SERVED_RECORD: /var/lib/fugal/heads/served.json",
        'FUGAL_GATEWAY_ROUTER_MAX_INPUT_TOKENS: "2048"',
        "FUGAL_BACKBONE_PROFILE: /app/core/data/profiles/launch-q35_08b-2048-v1.json",
        f"FUGAL_MODEL: /opt/backbones/{PINS['backbones'][1]['dir']}",
    ):
        assert line in gw, line
    sha = re.search(r"FUGAL_GATEWAY_PINNED_HEAD_SHA256: ([0-9a-f]{64})", gw).group(1)
    assert f"{sha}.npz" in PINS["seed_head"]["files"] and PINS["seed_head"]["dir"] == "pinned-head"
    # Refused beside a pinned head (pinned_head.REFUSED_BESIDE).
    for name in ("FUGAL_HEAD_POINTER", "FUGAL_GATEWAY_HEAD_RELOAD_S", "FUGAL_GATEWAY_SEED_POINTER"):
        assert name not in gw, name
    assert "FUGAL_ATTEST_ROUTER_FILE: /var/lib/fugal/heads/served.json" in _service("attest")


def test_everything_shares_the_one_encrypted_volume():
    for name in ("tls", "gateway", "control", "live", "attest", "init"):
        assert "fugal:/var/lib/fugal" in _service(name) or "*python" in _service(name), name
    assert re.search(r"^volumes:\n  fugal:\n", COMPOSE, re.M)


# --- the TLS front ------------------------------------------------------------------------


def test_entry_script_is_valid_posix_sh():
    sh = shutil.which("dash") or shutil.which("sh")
    subprocess.run([sh, "-n", str(TDX / "tls" / "entry.sh")], check=True)


def test_the_tls_front_reads_what_the_compose_sets():
    entry = (TDX / "tls" / "entry.sh").read_text(encoding="utf-8")
    tls = _service("tls")
    for var in re.findall(r'"\$\{(FUGAL_TLS_[A-Z_]+):\?', entry):
        assert f"- {var}=" in tls, var
    assert "TOKEN=/run/fugal-secrets/acme_dns_token" in entry
    assert "secrets:/run/fugal-secrets:ro" in tls
    assert '_FILE=$TOKEN"' in entry, "lego reads the token from a file, never the command line"
    assert '--domains "$FUGAL_TLS_NAME" --domains "$FUGAL_TLS_TD_FQDN"' in entry


def test_the_caddyfile_ends_tls_inside_and_keeps_no_access_log():
    full = (TDX / "tls" / "Caddyfile").read_text(encoding="utf-8")
    boot = (TDX / "tls" / "Caddyfile.bootstrap").read_text(encoding="utf-8")
    assert "tls /var/lib/fugal/tls/live/cert.pem /var/lib/fugal/tls/live/key.pem" in full
    assert "reverse_proxy gateway:8090" in full and "flush_interval -1" in full
    assert "reverse_proxy attest:8445" in full and "reverse_proxy control:8091" in full
    for text in (full, boot):
        assert "auto_https off" in text and "admin localhost:2019" in text
        assert not re.search(r"^\s*log\b", text, re.M)
    assert ":443" not in boot and "https://" not in boot


# --- release.py ---------------------------------------------------------------------------


@pytest.fixture
def no_subprocess(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a dry run must not run anything")

    monkeypatch.setattr(release.subprocess, "run", refuse)
    monkeypatch.setattr(release, "_get", refuse)


def _plan(capsys, *args: str) -> str:
    assert release.main(list(args)) == 0
    return capsys.readouterr().out


def test_plan_is_a_dry_run_in_the_designs_order(capsys, no_subprocess):
    out = _plan(
        capsys,
        "--project",
        "p",
        "plan",
        "--tag",
        "gateway-tdx-v2026.12.20",
        "--new",
        "gw-b",
        "--old",
        "gw-a",
    )
    assert out.startswith("DRY RUN")
    order = [
        "dstack-cloud prepare",
        "app_compose.py verify shared/app-compose.json --against",
        "dstack-cloud deploy",
        "set-service-account gw-b --zone us-central1-a --no-service-account --no-scopes",
        "fugal-gateway-push --inspect",
        "CAA 0 issue",
        "--resolve 'api.fugalai.com:443:<new_ip>' https://api.fugalai.com/health",
        "delete-access-config gw-a",
        "add-access-config gw-b --zone us-central1-a --access-config-name external-nat "
        "--address '<static_ip>'",
        "add-access-config gw-a --zone us-central1-a --access-config-name external-nat",
        "keep gw-a running for rollback",
    ]
    positions = [out.find(s) for s in order]
    assert -1 not in positions, [s for s, p in zip(order, positions, strict=True) if p == -1]
    assert positions == sorted(positions)


def test_the_machine_type_is_a_setting(capsys, no_subprocess, monkeypatch):
    # Production moved to c3-standard-4 on 2026-12-16; the default stays c3-standard-8.
    monkeypatch.delenv("FUGAL_TDX_MACHINE", raising=False)
    out = _plan(capsys, "--project", "p", "create", "--tag", "t", "--new", "gw-b")
    assert '"machine_type": "c3-standard-8"' in out and "(c3-standard-8, ~$0.45/h" in out
    out = _plan(
        capsys,
        "--project",
        "p",
        "--machine",
        "c3-standard-4",
        "create",
        "--tag",
        "t",
        "--new",
        "gw-b",
    )
    assert '"machine_type": "c3-standard-4"' in out and "(c3-standard-4, ~$0.23/h" in out
    monkeypatch.setenv("FUGAL_TDX_MACHINE", "c3-standard-4")
    out = _plan(capsys, "--project", "p", "create", "--tag", "t", "--new", "gw-b")
    assert '"machine_type": "c3-standard-4"' in out


def test_rollback_is_the_same_move_the_other_way(capsys, no_subprocess):
    out = _plan(capsys, "--project", "p", "rollback", "--to", "gw-a", "--from", "gw-b")
    assert (
        "add-access-config gw-a --zone us-central1-a --access-config-name external-nat "
        "--address" in out
    )


def test_retire_needs_the_name_typed_again(capsys, no_subprocess):
    assert release.main(["--project", "p", "retire", "--old", "gw-a", "--confirm", "gw-b"]) == 1
    out = _plan(capsys, "--project", "p", "retire", "--old", "gw-a", "--confirm", "gw-a")
    assert "instances delete gw-a" in out


def test_execute_needs_a_real_project(no_subprocess):
    assert release.main(["--execute", "move-ip", "--to", "gw-b", "--from", "gw-a"]) == 2


def test_instance_names_are_checked():
    with pytest.raises(SystemExit):
        release.main(["plan", "--tag", "t", "--new", "Bad_Name"])


def test_the_bundle_path_is_passed_never_read(capsys, no_subprocess):
    out = _plan(capsys, "push", "--new", "gw-b", "--bundle", "/secret/bundle.json")
    assert "--secrets /secret/bundle.json" in out
    assert out.index("fugal-gateway-push --inspect") < out.index("--secrets")


def test_a_failed_command_stops_the_run(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, stdout="")

    monkeypatch.setattr(release.subprocess, "run", fake_run)
    steps = [release.Step("one", ["false"]), release.Step("two", ["true"])]
    assert release.run(steps, execute=True, out=io.StringIO()) == 1
    assert calls == [["false"]]


def test_same_head_compares_the_whole_router_object():
    live = {"router": {"head_sha256": "a", "menu": "m", "protocol": 5}}
    values = {"live_health": json.dumps(live), "new_health": json.dumps(live)}
    release.wait_same_head(values)
    values["new_health"] = json.dumps({"router": {**live["router"], "menu": "other"}})
    with pytest.raises(SystemExit, match="menu"):
        release.wait_same_head(values)


def test_release_note_template_has_every_field_the_design_lists():
    text = (TDX / "release-notes" / "TEMPLATE.md").read_text(encoding="utf-8")
    for field in (
        "{commit}",
        "{gateway_image}",
        "{compose_hash}",
        "App id",
        "RTMR1",
        "RTMR2",
        "MRTD",
        "gce-tcb-verifier",
        "Every MRTD and base seen on the day",
    ):
        assert field in text, field


# --- mechanism 1 in the sealed TD (go-live item 10) ---------------------------------------


def _common_env() -> dict[str, str]:
    m = re.search(r"^x-common-env: &common-env\n(.*?)\n\n", COMPOSE, re.M | re.S)
    assert m
    out = {}
    for line in m.group(1).splitlines():
        kv = re.match(r"^  ([A-Z0-9_]+): (.*)$", line)
        if kv:
            out[kv.group(1)] = kv.group(2).strip().strip('"')
    return out


def test_miner_supply_is_on_with_real_attestation_and_the_d2_providers():
    env = _common_env()
    assert env["FUGAL_GATEWAY_MINERS"] == "1"
    assert env["FUGAL_GATEWAY_ATTESTATION"] == "real"
    # Venice and SayGM only from 2026.12.17a (owner decision 2026-12-16); SayGM also through
    # its Gemini-shaped API with relay image 4 (owner, 2026-12-29).
    assert env["FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS"] == "saygm,saygm_gemini,venice"
    refused = set(env["FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS"].split(","))
    assert not {"venice", "saygm", "saygm_gemini"} & refused
    assert {"anthropic", "openrouter"} <= refused
    # Open entry and the new-miner ramp (2026.12.17a), with the baked deny list.
    assert env["FUGAL_GATEWAY_MINERS_OPEN"] == "1" and env["FUGAL_GATEWAY_MINER_RAMP"] == "1"
    assert env["FUGAL_GATEWAY_MINERS_DENY_FILE"] == "/app/src/deploy/miners/deny.txt"
    assert env["FUGAL_EPOCH_INTERVAL"] == "4320" and env["FUGAL_GATEWAY_NETUID"] == "70"
    assert env["FUGAL_GATEWAY_CHAIN_NETWORK"].startswith("wss://archive.chain.opentensor.ai")
    assert "onfinality" in env["FUGAL_GATEWAY_CHAIN_FALLBACK"]
    # D7: the approved relay list is signed runtime data on the encrypted disk, not baked.
    assert env["FUGAL_GATEWAY_RELAY_APPROVED"].startswith("/var/lib/fugal/miners/")
    assert "FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY" in env
    assert "FUGAL_GATEWAY_RELAY_APPROVED_MIN_ISSUED_AT" in env
    # Relay image 4's upstream list (2026-12-29): reasoning on saygm and venice, plus
    # saygm_gemini. Image 3's relays refuse the reasoning the list now documents, so the
    # floor is relay 2.1.0. Receipts are still OFF.
    assert env["FUGAL_GATEWAY_MINER_RECEIPTS"] == "off"
    assert env["FUGAL_GATEWAY_MINER_MIN_RELAY_VERSION"] == "2.1.0"
    assert env["FUGAL_GATEWAY_RELAY_UPSTREAMS"].endswith("relay-upstreams.image4.json")
    assert env["FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS"] == "saygm,saygm_gemini,venice"
    # SayGM's attestation is advisory in this release (lead decision 2026-12-15).
    assert env["FUGAL_GATEWAY_SUPPLIER_ATTESTATION_ADVISORY"] == "1"
    # Never a key file or a mock in the measured settings.
    for never in ("FUGAL_GATEWAY_LEDGER_KEY_FILE", "FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE"):
        assert never not in COMPOSE


def test_the_miner_pay_and_capacity_settings_are_the_owners():
    """Owner, 2026-12-29: the 10% promo runs to its last epoch, then the 11% standing bonus
    with no end; the ramp's requests in flight doubled with no per-epoch dollar cap. A
    release that drops a line here silently changes miner pay, so the values are pinned."""
    from fugal_gateway.finalizer.promo import parse_bonus
    from fugal_gateway.registry.ramp import parse_tiers

    env = _common_env()
    assert env["FUGAL_GATEWAY_MINER_PROMO_BONUS"] == "1000:27195:27474"
    assert env["FUGAL_GATEWAY_MINER_STANDING_BONUS"] == "1100:27475"
    bonus = parse_bonus(
        env["FUGAL_GATEWAY_MINER_PROMO_BONUS"], env["FUGAL_GATEWAY_MINER_STANDING_BONUS"]
    )
    assert [bonus.bp_for(e) for e in (27474, 27475, 30000)] == [1000, 1100, 1100]
    assert env["FUGAL_GATEWAY_MINER_RAMP_TIERS"] == "0:32:-,20:48:-,80:64:-,250:-:-"
    parse_tiers(env["FUGAL_GATEWAY_MINER_RAMP_TIERS"])
    # Router picks may go to vetted miner routes (owner, 2026-12-29).
    assert 'FUGAL_GATEWAY_ROUTER_MINER_SUPPLY: "1"' in COMPOSE
    assert 'FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY: "1"' in COMPOSE


def test_the_miner_files_the_compose_names_are_baked_and_load():
    from fugal_gateway.control import load_model_ids, load_probe_plan
    from fugal_gateway.registry.terms import Terms

    env = _common_env()
    control = _service("control")
    dockerfile = (TDX / "Dockerfile").read_text(encoding="utf-8")
    named = {
        env["FUGAL_GATEWAY_RELAY_UPSTREAMS"],
        env["FUGAL_GATEWAY_MINER_MODEL_IDS"],
        re.search(r"FUGAL_GATEWAY_MINERS_TERMS_FILE: (\S+)", control).group(1),
    }
    for path in named:
        assert path.startswith("/app/src/deploy/"), path
        local = ROOT / "deploy" / path.removeprefix("/app/src/deploy/")
        assert local.is_file(), path
        assert f"gateway/deploy/{local.name}" in dockerfile, path
    plan = load_probe_plan(str(ROOT / "deploy" / "relay-upstreams.image2.json"))
    assert plan is not None and plan.wire_for("saygm").wire == "openai"
    # Image 3's list drops in by changing one compose line: it loads, and its providers are
    # exactly the D2 ones.
    image3 = ROOT / "deploy" / "relay-upstreams.image3.json"
    assert load_probe_plan(str(image3)) is not None
    providers = {u["provider"] for u in json.loads(image3.read_text())["upstreams"]}
    assert providers == {"venice", "saygm", "openrouter"}
    assert "gateway/deploy/relay-upstreams.image3.json" in dockerfile
    # Image 4's list (the one the compose names): image 3's providers plus saygm_gemini, and
    # reasoning_effort on saygm and venice, so a router pick's effort can reach them.
    image4 = ROOT / "deploy" / "relay-upstreams.image4.json"
    plan4 = load_probe_plan(str(image4))
    assert plan4 is not None
    providers4 = {u["provider"] for u in json.loads(image4.read_text())["upstreams"]}
    assert providers4 == providers | {"saygm_gemini"}
    assert plan4.wire_for("saygm_gemini").wire == "gemini"
    assert plan4.wire_for("saygm_gemini").models_path is None
    for p in ("saygm", "venice"):
        assert "low" in plan4.wire_for(p).reasoning["reasoning_effort"]
    assert plan4.hosts["saygm_gemini"] == plan4.hosts["saygm"] == "api.saygm.com"
    assert "gateway/deploy/relay-upstreams.image4.json" in dockerfile
    assert load_model_ids(str(ROOT / "deploy" / "miner-model-ids.production.json"))
    terms = Terms.from_file("3", ROOT / "deploy" / "miner-terms.production.md")
    assert "Version 3" in (ROOT / "deploy" / "miner-terms.production.md").read_text()
    assert len(terms.text_sha256) == 64
    assert 'FUGAL_GATEWAY_MINERS_TERMS_VERSION: "3"' in control


def test_the_registry_and_the_ledger_reach_miners_and_validators_through_tls():
    caddy = (TDX / "tls" / "Caddyfile").read_text(encoding="utf-8")
    # /registry/v1/* (a registration carries a node secret) ends inside the TD, at control;
    # control's /health is never routed out.
    assert re.search(r"handle /registry/v1/\* \{\s*reverse_proxy control:8091", caddy)
    assert "handle /health" not in caddy and "control:8091/health" not in caddy
    # /ledger/* (D6: https://api.fugalai.com/ledger) is the gateway's checked file reader.
    assert "FUGAL_GATEWAY_SERVE_LEDGER_DIR: /var/lib/fugal/ledger" in _service("gateway")
    assert "FUGAL_GATEWAY_LEDGER_DIR: /var/lib/fugal/ledger" in _service("control")
    assert "FUGAL_GATEWAY_REGISTRY_CLIENT_HEADER: x-forwarded-for" in _service("control")


def test_only_the_carryover_endpoints_of_the_provisioning_port_go_through_tls():
    caddy = (TDX / "tls" / "Caddyfile").read_text(encoding="utf-8")
    assert re.search(r"handle /carryover/\* \{\s*reverse_proxy attest:8444\s*\}", caddy)
    assert caddy.count("attest:8444") == 1 and "/provision" not in caddy
    gate = "FUGAL_GATEWAY_STATE_GATE: /var/lib/fugal"
    assert gate in COMPOSE and "FUGAL_ATTEST_STATE_ROOT: /var/lib/fugal" in _service("attest")


def test_handoff_is_a_dry_run_in_the_protocols_order(capsys, no_subprocess):
    text = _plan(
        capsys,
        "--project",
        "p",
        "handoff",
        "--from",
        "gw-a",
        "--to",
        "gw-b",
        "--token-header",
        "/secret/token.header",
        "--peers",
        "peers.json",
    )
    order = ["/carryover/peers", "new_awaiting", "/carryover/attest", "/carryover/fence"]
    order += [
        "old_parked",
        "/carryover/export",
        "/carryover/import",
        "new_live",
        "next: release.py check",
    ]
    at = [text.index(word) for word in order]
    assert at == sorted(at)
    # The token travels only as curl's header file, over TLS checked for the public name.
    assert "-H @/secret/token.header" in text and "Bearer" not in text
    assert "http://" not in text and "--resolve" in text
    assert "-T " in text  # the archive is streamed from its file


def test_bridge_switches_supply_off_waits_for_the_last_epoch_then_seeds(capsys, no_subprocess):
    text = _plan(
        capsys,
        "--project",
        "p",
        "bridge",
        "--from",
        "gw-a",
        "--to",
        "gw-b",
        "--token-header",
        "/secret/token.header",
        "--first-epoch",
        "120",
    )
    order = ["new_awaiting", "/ops/v1/miners/supply", "old_published", "fetch-ledger"]
    order += ["/carryover/ledger-seed", '"first_epoch": 120', "new_live", "invite"]
    at = [text.index(word) for word in order]
    assert at == sorted(at)
    assert "epoch 119 is its last" in text


def test_init_makes_the_carryover_directory():
    # attest (uid 10001, read-only root) keeps /var/lib/fugal/carryover/state.json; the volume
    # root belongs to root, so init must make the directory or attest cannot start (the first
    # carry-over rehearsal TD, 2026-12-15: port 8444 refused).
    from fugal_gateway.carryover import gate

    init = _service("init")
    assert re.search(rf"install -d -m 0700 -o 10001 -g 10001 [^\n]*\b{gate.DIR}\b", init)
