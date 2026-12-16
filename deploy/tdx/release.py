#!/usr/bin/env python3
"""Blue/green release of the sealed gateway: new TD, sealed push, certificate, checks, IP move.

    python3 deploy/tdx/release.py plan    --tag T --new gw-T-green --old gw-S-blue
    python3 deploy/tdx/release.py create  --tag T --new gw-T-green  [--execute]
    python3 deploy/tdx/release.py push    --new gw-T-green --bundle FILE [--execute]
    python3 deploy/tdx/release.py cert    --new gw-T-green --old gw-S-blue [--execute]
    python3 deploy/tdx/release.py check   --tag T --new gw-T-green [--execute]
    python3 deploy/tdx/release.py move-ip --to gw-T-green --from gw-S-blue [--execute]
    python3 deploy/tdx/release.py rollback --to gw-S-blue --from gw-T-green [--execute]
    python3 deploy/tdx/release.py retire  --old gw-S-blue --confirm gw-S-blue [--execute]
    python3 deploy/tdx/release.py notes   --tag T
    python3 deploy/tdx/release.py handoff --from gw-S-blue --to gw-T-green --token-header F \
        --peers PEERS.json [--execute]
    python3 deploy/tdx/release.py bridge  --from gw-S-blue --to gw-T-green --token-header F \
        --first-epoch N [--execute]
    python3 deploy/tdx/release.py fetch-ledger --base https://NAME/ledger --out FILE.tar

**Dry run by default.** Every subcommand prints the exact commands it would run, in order,
and runs nothing. ``--execute`` runs them, stopping at the first failure. Nothing here was
run against GCP when it was written (build step 7); the first real run is build step 8, on a
test TD, with the owner's OK. Creating a TD costs money (a c3-standard-8 TD is about
$0.45 an hour, docs/SEALED_GATEWAY_DESIGN.md section 6): ``create --execute`` prints that
and asks for the instance name to be typed again.

The release, in the design's order (section 5):

1. ``create``: a fresh dstack project for the release tag (its frozen compose, byte for
   byte; `prepare`'s output must equal the frozen file or it stops), ``dstack-cloud deploy``,
   then the VM is stopped, its service account removed (relay finding: the VM gets none) and
   started again. The TD has an ephemeral IP.
2. ``push``: the operator push tool (``verify/gateway_push.py``) checks the TD's quote
   (DCAP, not debug, the approved base and compose hash, the instance id) and only then
   sends the sealed secret bundle to port 8444. ``--inspect`` first prints what the TD
   runs, so the base can be measured on the live TD before it is approved.
3. ``cert``: waits for the TLS front to report its ACME account, prints the CAA records to
   publish (this TD's account beside the live one's), then waits for ``ready``.
4. ``check``: on the new TD's own address, with the real name (``curl --resolve``): the
   certificate names api.fugalai.com and the TD's own name; ``/health`` names the same head
   and menu as production; the public verifier passes on ``/attestation``.
5. ``move-ip``: the reserved static IP moves from the old TD to the new one (seconds). The
   old TD gets an ephemeral IP back so its control process can still settle its journal.
6. ``rollback`` is ``move-ip`` the other way. ``retire`` deletes the old TD, after its
   journal has no open rows (its operator view says so), and only when its name is typed.
7. ``notes`` writes the release note skeleton (deploy/tdx/release-notes/TEMPLATE.md).

State (docs/SEALED_STATE_CARRYOVER.md): between ``cert`` and ``check``, ``handoff`` moves the
old TD's state to the new one (the old TD fences, the new one imports a sealed archive; the
API is down from the fence until ``move-ip``), so ``check`` sees the new TD with the real
journal and registry. A release that follows a TD without the carry-over code (up to
gateway-tdx-v2026.12.15d) uses ``bridge`` instead. ``--token-header`` names a mode-600 file
holding the line ``Authorization: Bearer <operator token>``: curl reads it with ``-H @file``
and nothing prints it.

Settings come from flags or the environment: FUGAL_TDX_PROJECT (the GCP project),
FUGAL_TDX_ZONE (us-central1-a), FUGAL_TDX_ADDRESS (the reserved static IP's name,
fugal-gateway-ip), FUGAL_TDX_WORKDIR (where dstack projects are made, ~/fugal-deploy/tdx).
Never prints a secret: the bundle is a file path handed to the push tool.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))
import app_compose  # noqa: E402

PUBLIC_NAME = "api.fugalai.com"
PRODUCTION_NAME = "api.fugalai.com"  # what serves today: the reference for parity checks
MACHINE = "c3-standard-8"  # the default shape; FUGAL_TDX_MACHINE / --machine picks another
# On-demand TDX price per hour, rounded (docs/SEALED_GATEWAY_DESIGN.md section 6).
COST_PER_HOUR = {"c3-standard-8": "$0.45", "c3-highcpu-8": "$0.39", "c3-standard-4": "$0.23"}
NETWORK_TAG = "fugal-gateway"
# The measured settings app.json holds (dstack-cloud adds manifest_version and runner itself
# when it writes app-compose.json).
APP_JSON_KEYS = (
    "name",
    "gateway_enabled",
    "public_logs",
    "public_sysinfo",
    "public_tcbinfo",
    "key_provider_id",
    "allowed_envs",
    "no_instance_id",
    "secure_time",
    "key_provider",
    "storage_fs",
)
NAME_RE = re.compile(r"^[a-z]([-a-z0-9]{0,61}[a-z0-9])?$")


@dataclass
class Step:
    """One command (argv), or one wait done in Python (``wait``), with what it is for."""

    why: str
    argv: list[str] = field(default_factory=list)
    capture: str | None = None  # store stdout (stripped) under this name for later steps
    wait: str | None = None  # name of a Python wait in WAITS
    cwd: str | None = None

    def render(self, values: dict[str, str]) -> list[str]:
        return [_fill(a, values) for a in self.argv]


def _fill(text: str, values: dict[str, str]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), "<" + m.group(1) + ">"), text)


@dataclass
class Settings:
    project: str
    zone: str
    address: str
    workdir: Path
    # The images are private (owner decision 2026-12-14): the TD keeps a service account
    # that may only pull from the release's Artifact Registry repo, and prelaunch.sh asks
    # the metadata server for its token. Empty: the old way (public images, no account).
    pull_sa: str = ""
    # dstack-cloud wants the boot image's disk.raw on this machine even when the GCP image
    # exists already; a file older than that GCP image makes it skip the upload.
    boot_image_tar: str = ""
    # The VM shape. It is in app.json's gcp_config, not in the compose, so the compose hash
    # does not depend on it; measure the base on the live TD as always (release.py push
    # --inspect). Production moved to c3-standard-4 on 2026-12-16 (owner).
    machine: str = MACHINE

    @property
    def cost_per_hour(self) -> str:
        return COST_PER_HOUR.get(self.machine, "<see the GCP price list>")

    @property
    def region(self) -> str:
        return self.zone.rsplit("-", 1)[0]

    def gcloud(self, *args: str) -> list[str]:
        return ["gcloud", "compute", *args, "--project", self.project]

    def instance(self, verb: str, name: str, *args: str) -> list[str]:
        return self.gcloud("instances", verb, name, "--zone", self.zone, *args)


# ---------------------------------------------------------------------------------------
# The steps of each subcommand


def frozen_path(tag: str) -> Path:
    return HERE / f"app-compose.frozen-{tag}.json"


def steps_create(s: Settings, tag: str, new: str) -> list[Step]:
    parent = s.workdir / new
    project_dir = parent / app_compose.NAME  # `dstack-cloud new <name>` makes ./<name>
    frozen = frozen_path(tag)
    app_settings = {k: v for k, v in app_compose.SETTINGS.items() if k in APP_JSON_KEYS}
    gcp = {
        "project": s.project,
        "zone": s.zone,
        "instance_name": new,
        "machine_type": s.machine,
        "data_size": 50,
        "tags": [NETWORK_TAG],
        "service_account": s.pull_sa,
        "scopes": ["cloud-platform"] if s.pull_sa else [],
        "provisioning_model": "STANDARD",
    }
    if s.boot_image_tar:
        gcp["boot_image_tar"] = s.boot_image_tar
    edit = (
        "import json,sys; p=sys.argv[1]; a=json.load(open(p)); "
        "a.update(json.loads(sys.argv[2])); a['gcp_config'].update(json.loads(sys.argv[3])); "
        "json.dump(a, open(p, 'w'), indent=2)"
    )
    steps = [
        Step("the release's frozen compose is in git", ["test", "-f", str(frozen)]),
        Step(
            "a fresh dstack project (the app name is in the compose hash)",
            # Non-interactive `new` needs --instance-name (dstack-cloud 0.6.1 refuses
            # without it); the measured settings are written into app.json below anyway.
            [
                "dstack-cloud",
                "new",
                app_compose.NAME,
                "--instance-name",
                new,
                "--key-provider",
                "tpm",
            ],
            cwd=str(parent),
        ),
        Step(
            "the release's compose, byte for byte",
            [
                "sh",
                "-c",
                f"git -C {shlex.quote(str(REPO))} show {shlex.quote(tag)}:deploy/tdx/"
                f"docker-compose.yaml > docker-compose.yaml",
            ],
            cwd=str(project_dir),
        ),
        Step(
            "the release's prelaunch script, byte for byte",
            [
                "sh",
                "-c",
                f"git -C {shlex.quote(str(REPO))} show {shlex.quote(tag)}:deploy/tdx/"
                f"prelaunch.sh > prelaunch.sh",
            ],
            cwd=str(project_dir),
        ),
        Step(
            "measured settings and the VM shape into app.json",
            ["python3", "-I", "-c", edit, "app.json", json.dumps(app_settings), json.dumps(gcp)],
            cwd=str(project_dir),
        ),
        Step("no .env (allowed_envs is empty)", ["rm", "-f", ".env"], cwd=str(project_dir)),
        Step(
            "dstack-cloud writes shared/app-compose.json",
            ["dstack-cloud", "prepare"],
            cwd=str(project_dir),
        ),
        Step(
            "its bytes must equal the frozen file (else stop: the TD would not be the release)",
            [
                "python3",
                str(HERE / "app_compose.py"),
                "verify",
                "shared/app-compose.json",
                "--against",
                str(frozen),
            ],
            cwd=str(project_dir),
        ),
        Step(
            f"create the TD ({s.machine}, ~{s.cost_per_hour}/h from here on)",
            ["dstack-cloud", "deploy"],
            cwd=str(project_dir),
        ),
    ]
    if s.pull_sa:
        steps.append(
            Step(
                f"the TD keeps {s.pull_sa} (it may only pull the release's private images; "
                "prelaunch.sh uses its token at every boot)"
            )
        )
    else:
        steps += [
            Step(
                "stop it to remove the service account (outside the measurement)",
                s.instance("stop", new),
            ),
            Step(
                "no service account, no scopes",
                s.instance("set-service-account", new, "--no-service-account", "--no-scopes"),
            ),
            Step("start it again (same disk, same instance id)", s.instance("start", new)),
        ]
    steps += [
        Step(
            "its ephemeral IP",
            s.instance(
                "describe", new, "--format=get(networkInterfaces[0].accessConfigs[0].natIP)"
            ),
            capture="new_ip",
        ),
        Step("next: push the sealed bundle to http://{new_ip}:8444 (release.py push)"),
    ]
    return steps


SERIAL_INSTANCE_ID = r's/.*"instance_id": "\([0-9a-f]\{40\}\)".*/\1/p'


def steps_push(
    s: Settings, new: str, bundle: str, tag: str | None, base: str = "", instance_id: str = ""
) -> list[Step]:
    approved = "<base>:<compose_hash>"
    if tag and frozen_path(tag).exists():
        approved = (
            (base or "<base measured on this TD>")
            + ":"
            + hashlib.sha256(frozen_path(tag).read_bytes()).hexdigest()
        )
    return [
        Step(
            "the TD's IP",
            s.instance(
                "describe", new, "--format=get(networkInterfaces[0].accessConfigs[0].natIP)"
            ),
            capture="new_ip",
        ),
        Step(
            "the instance id the TD printed at boot: dstack-prepare's JSON on the serial "
            "console (dstack 0.6 mixes a per-instance platform binding into it, so it cannot "
            "be derived from app.json's seed and app id); --inspect must name the same",
            [
                "sh",
                "-c",
                shlex.join(s.instance("get-serial-port-output", new, "--port=1"))
                + " 2>/dev/null | sed -n "
                + shlex.quote(SERIAL_INSTANCE_ID)
                + " | tail -n 1",
            ],
            capture="instance_id",
        ),
        Step(
            "inspect the TD (pushes nothing): hardware checks, then base, compose, instance id",
            [
                "uvx",
                "--from",
                str(REPO / "verify"),
                "fugal-gateway-push",
                "--inspect",
                "--address",
                "http://{new_ip}:8444",
            ],
        ),
        Step(
            "verify the quote again, then push the bundle sealed to the TD (once)",
            [
                "uvx",
                "--from",
                str(REPO / "verify"),
                "fugal-gateway-push",
                "--address",
                "http://{new_ip}:8444",
                "--approved",
                approved,
                "--instance-id",
                instance_id or "{instance_id}",
                "--secrets",
                bundle,
            ],
        ),
    ]


def td_zone() -> str:
    """The zone of the per-TD names (FUGAL_TLS_TD_ZONE in the compose)."""
    m = re.search(r"FUGAL_TLS_TD_ZONE=(\S+)", (HERE / "docker-compose.yaml").read_text("utf-8"))
    return m.group(1) if m else "<FUGAL_TLS_TD_ZONE>"


def steps_cert(s: Settings, new: str, old: str | None) -> list[Step]:
    steps = [
        Step(
            "the TD's IP",
            s.instance(
                "describe", new, "--format=get(networkInterfaces[0].accessConfigs[0].natIP)"
            ),
            capture="new_ip",
        ),
        Step("wait for the TD's ACME account", wait="acme_account"),
        Step(
            "this TD's own name",
            ["curl", "-fsS", "http://{new_ip}/.well-known/fugal/td-name"],
            capture="td_name",
        ),
    ]
    if old:
        steps.append(
            Step(
                "the live TD's ACME account (keep it in CAA until it is retired)",
                ["curl", "-fsS", f"http://{PUBLIC_NAME}/.well-known/fugal/acme-account"],
                capture="old_account",
            )
        )
    steps += [
        Step(
            "PUBLISH these CAA records (DNS host, by hand), then this step waits for 'ready':\n"
            f'      {PUBLIC_NAME}. CAA 0 issue "letsencrypt.org; accounturi={{new_account}}; '
            'validationmethods=dns-01"\n'
            + (
                f'      {PUBLIC_NAME}. CAA 0 issue "letsencrypt.org; accounturi={{old_account}}; '
                'validationmethods=dns-01"\n'
                if old
                else ""
            )
            + f"      {td_zone()}. CAA (the same records)"
        ),
        Step("wait for the certificate (tls-state = ready)", wait="tls_ready"),
    ]
    return steps


def steps_check(s: Settings, tag: str, new: str) -> list[Step]:
    resolve = f"{PUBLIC_NAME}:443:{{new_ip}}"
    return [
        Step(
            "the TD's IP",
            s.instance(
                "describe", new, "--format=get(networkInterfaces[0].accessConfigs[0].natIP)"
            ),
            capture="new_ip",
        ),
        Step(
            "the certificate it serves names both names",
            [
                "sh",
                "-c",
                "openssl s_client -connect {new_ip}:443 -servername "
                f"{PUBLIC_NAME} </dev/null 2>/dev/null | openssl x509 -noout -ext subjectAltName",
            ],
        ),
        Step(
            "production's head and menu",
            ["curl", "-fsS", f"https://{PRODUCTION_NAME}/health"],
            capture="live_health",
        ),
        Step(
            "the new TD's head and menu, on its own address",
            ["curl", "-fsS", "--resolve", resolve, f"https://{PUBLIC_NAME}/health"],
            capture="new_health",
        ),
        Step("the same router (head, menu, protocol, backbone) as production", wait="same_head"),
        Step(
            "the public verifier, on the new TD's own address, against the frozen compose",
            [
                "uvx",
                "--from",
                str(REPO / "verify"),
                "fugal-verify",
                f"https://{PUBLIC_NAME}",
                "--connect",
                "{new_ip}",
                "--compose-file",
                str(frozen_path(tag)),
                "--expect-rtmr1",
                "<RTMR1 from the release notes>",
                "--expect-rtmr2",
                "<RTMR2 from the release notes>",
                "--strict",
            ],
        ),
        Step(
            "a $0 route (local forward pass, no model call), same pick as production",
            [
                "curl",
                "-fsS",
                "--resolve",
                resolve,
                f"https://{PUBLIC_NAME}/v1/route",
                "-H",
                "content-type: application/json",
                "-d",
                '{"query": "What is 15% of 240?"}',
            ],
        ),
    ]


def _access_config(s: Settings, name: str, var: str) -> Step:
    return Step(
        f"the access config name on {name}",
        s.instance("describe", name, "--format=get(networkInterfaces[0].accessConfigs[0].name)"),
        capture=var,
    )


def steps_move(s: Settings, to: str, frm: str) -> list[Step]:
    return [
        Step(
            "the reserved static IP",
            s.gcloud(
                "addresses", "describe", s.address, "--region", s.region, "--format=get(address)"
            ),
            capture="static_ip",
        ),
        _access_config(s, frm, "from_ac"),
        _access_config(s, to, "to_ac"),
        _ip(s, to, "to_ip"),
        Step(
            f"{to} serves (/health 200 on its own address): a TD that is parked, fenced or "
            "handed off answers 502, and then nothing moves (carry-over rehearsal 2026-12-15: "
            "the IP was moved to a handed-off TD)",
            [
                "curl",
                "-fsS",
                # a TD just made live needs ~15 s to load its head and serve: wait up to 2 min
                "--retry",
                "24",
                "--retry-delay",
                "5",
                "--retry-all-errors",
                "-o",
                "/dev/null",
                "--resolve",
                f"{PUBLIC_NAME}:443:{{to_ip}}",
                f"https://{PUBLIC_NAME}/health",
            ],
        ),
        Step(
            f"take the static IP off {frm} (traffic stops reaching it from here)",
            s.instance("delete-access-config", frm, "--access-config-name", "{from_ac}"),
        ),
        Step(
            f"take {to}'s ephemeral IP off",
            s.instance("delete-access-config", to, "--access-config-name", "{to_ac}"),
        ),
        Step(
            f"give {to} the static IP (traffic reaches it from here)",
            s.instance(
                "add-access-config",
                to,
                "--access-config-name",
                "external-nat",
                "--address",
                "{static_ip}",
            ),
        ),
        Step(
            f"give {frm} an ephemeral IP back, so it can still settle its journal",
            s.instance("add-access-config", frm, "--access-config-name", "external-nat"),
        ),
        Step(
            "from outside: the name now reaches the TD that holds the static IP",
            ["curl", "-fsS", f"http://{PUBLIC_NAME}/.well-known/fugal/td-name"],
        ),
    ]


def _ip(s: Settings, name: str, var: str) -> Step:
    return Step(
        f"{name}'s IP",
        s.instance("describe", name, "--format=get(networkInterfaces[0].accessConfigs[0].natIP)"),
        capture=var,
    )


def _co(ip_var: str, token_header: str, method: str, path: str, *extra: str) -> list[str]:
    """curl to a TD's /carryover/* through its own TLS front, by address (--resolve), so it
    works for the TD that does not hold the static IP."""
    return [
        "curl",
        "-sS",
        "--fail-with-body",
        "--resolve",
        f"{PUBLIC_NAME}:443:{{{ip_var}}}",
        "-H",
        f"@{token_header}",
        "-X",
        method,
        *extra,
        f"https://{PUBLIC_NAME}/carryover/{path}",
    ]


def steps_handoff(s: Settings, frm: str, to: str, token_header: str, peers: str) -> list[Step]:
    d = s.workdir / to
    attest_file, sealed = d / "carryover-attest.json", d / "state.sealed"
    return [
        _ip(s, frm, "old_ip"),
        _ip(s, to, "new_ip"),
        Step(
            "the signed peers list (both gateway composes) on the old TD",
            _co("old_ip", token_header, "PUT", "peers", "--data-binary", f"@{peers}"),
        ),
        Step(
            "and on the new TD",
            _co("new_ip", token_header, "PUT", "peers", "--data-binary", f"@{peers}"),
        ),
        Step("the new TD must be awaiting state", wait="new_awaiting"),
        Step(
            "the new TD's quote over its carry-over key and a fresh nonce",
            [
                "sh",
                "-c",
                shlex.join(
                    _co(
                        "new_ip",
                        token_header,
                        "POST",
                        "attest",
                        "-H",
                        "content-type: application/json",
                        "-o",
                        str(attest_file),
                        "--data-binary",
                        "@-",
                    )
                )
                + ' <<EOF\n{"nonce": "$(openssl rand -hex 32)"}\nEOF',
            ],
            cwd=str(d),
        ),
        Step(
            f"FENCE {frm}: serve and control drain and park (the API is down from here "
            "until move-ip)",
            _co("old_ip", token_header, "POST", "fence"),
        ),
        Step("both writers on the old TD have parked", wait="old_parked"),
        Step(
            "the old TD verifies the new TD's quote against the peers list, packs its state "
            "and seals it to that key (the file is ciphertext only)",
            [
                "sh",
                "-c",
                f'printf \'{{"answer": %s}}\' "$(cat {shlex.quote(str(attest_file))})" | '
                + shlex.join(
                    _co(
                        "old_ip",
                        token_header,
                        "POST",
                        "export",
                        "-H",
                        "content-type: application/json",
                        "--data-binary",
                        "@-",
                        "-o",
                        str(sealed),
                    )
                ),
            ],
            cwd=str(d),
        ),
        Step(
            "the new TD checks the old TD's quote, opens the archive and places it",
            _co(
                "new_ip",
                token_header,
                "POST",
                "import",
                "-H",
                "content-type: application/octet-stream",
                "-T",
                str(sealed),  # streamed from the file, never read into memory
            ),
        ),
        Step("the new TD is live (its serve and control start now)", wait="new_live"),
        Step(
            "next: release.py check on the new TD, then move-ip. If check fails: before "
            "move-ip, POST /carryover/reclaim on the old TD "
            '{"confirm": "the successor never served"} and delete the new TD; after it, '
            "hand the state back (handoff --from new --to old)"
        ),
    ]


def steps_bridge(s: Settings, frm: str, to: str, token_header: str, first_epoch: int) -> list[Step]:
    """From a TD without the carry-over code (<= 2026.12.15d): nothing secret can leave it,
    so the new TD starts fresh at ``first_epoch`` with the old TD's published ledger, and the
    miners register again."""
    d = s.workdir / to
    seed = d / "ledger-seed.tar"
    api = f"https://{PUBLIC_NAME}"
    return [
        _ip(s, to, "new_ip"),
        Step("the new TD must be awaiting state", wait="new_awaiting"),
        Step(
            f"miner supply OFF on the old TD (still on {PUBLIC_NAME}): no miner row is made "
            f"there after this, so epoch {first_epoch - 1} is its last",
            [
                "curl",
                "-fsS",
                "-H",
                f"@{token_header}",
                "-H",
                "content-type: application/json",
                "--data-binary",
                '{"on": false, "reason": "release bridge: the next TD takes over"}',
                f"{api}/ops/v1/miners/supply",
            ],
        ),
        Step(
            f"wait until the old TD has PUBLISHED epoch {first_epoch - 1} (after it ends, "
            "plus finality; at most one epoch, ~14.4 h)",
            wait="old_published",
        ),
        Step(
            "fetch every published epoch from the old TD (public, signed files)",
            [
                "python3",
                str(HERE / "release.py"),
                "fetch-ledger",
                "--base",
                f"{api}/ledger",
                "--out",
                str(seed),
            ],
        ),
        Step(
            "the new TD checks every epoch under its own ledger key and takes them",
            _co(
                "new_ip",
                token_header,
                "POST",
                "ledger-seed",
                "-T",
                str(seed),
            ),
        ),
        Step(
            f"start the new TD fresh: its finalizer begins at epoch {first_epoch}",
            _co(
                "new_ip",
                token_header,
                "POST",
                "fresh",
                "-H",
                "content-type: application/json",
                "--data-binary",
                json.dumps({"first_epoch": first_epoch}),
            ),
        ),
        Step("the new TD is live", wait="new_live"),
        Step(
            "next: release.py check, move-ip; then on the NEW TD: push the signed approved "
            "relay list, invite each miner's hotkey (/ops/v1/miners/invite), and ask each "
            "miner to register and post its offers again; supply is on in the new TD. Keep the "
            "old TD running (ephemeral IP) until its operator view shows no open journal "
            "rows, then retire it"
        ),
    ]


def steps_retire(s: Settings, old: str) -> list[Step]:
    return [
        Step(f"{old} must hold no open journal rows: read its operator view first (step 4)"),
        Step(
            f"delete {old} and its disk (the disk key dies with it)",
            s.instance("delete", old, "--delete-disks=all", "--quiet"),
        ),
        Step("then drop its CAA record (DNS host, by hand)"),
    ]


# ---------------------------------------------------------------------------------------
# Waits (run only with --execute)


def _get(url: str, timeout: float = 10) -> str:
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 (fixed URLs)
        return resp.read(64 * 1024).decode("utf-8").strip()


def wait_acme_account(values: dict[str, str]) -> None:
    for _ in range(120):
        try:
            values["new_account"] = _get(
                f"http://{values['new_ip']}/.well-known/fugal/acme-account"
            )
            print(f"    account: {values['new_account']}")
            return
        except OSError:
            time.sleep(10)
    raise SystemExit("no ACME account after 20 minutes: is the TD up, port 80 open?")


def wait_tls_ready(values: dict[str, str]) -> None:
    for _ in range(360):
        try:
            state = _get(f"http://{values['new_ip']}/.well-known/fugal/tls-state")
        except OSError:
            state = "unreachable"
        if state == "ready":
            return
        print(f"    tls-state: {state}")
        time.sleep(30)
    raise SystemExit("no certificate after 3 hours: read the TLS state above")


def wait_same_head(values: dict[str, str]) -> None:
    """/health's `router` object (head, menu, protocol, ...) must be the same on both."""
    live = json.loads(values["live_health"]).get("router")
    new = json.loads(values["new_health"]).get("router")
    if not live or live != new:
        diff = sorted(
            k for k in set(live or {}) | set(new or {}) if (live or {}).get(k) != (new or {}).get(k)
        )
        raise SystemExit(f"the new TD's router differs from production on: {', '.join(diff)}")
    print("    same router as production")


def _co_status(values: dict[str, str], ip_var: str) -> dict:
    """GET /carryover/status on a TD by address. The token is read from the header file
    and sent; it is never printed."""
    import http.client
    import socket
    import ssl

    line = Path(values["token_header"]).read_text(encoding="utf-8").strip()
    name, _, value = line.partition(":")
    ip = values[ip_var]

    class Pinned(http.client.HTTPSConnection):
        # Dial the TD by address but check its certificate for PUBLIC_NAME (as curl
        # --resolve does), so the token only ever goes to a TD with the real certificate.
        def connect(self) -> None:
            sock = socket.create_connection((ip, 443), timeout=20)
            self.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=PUBLIC_NAME)

    conn = Pinned(PUBLIC_NAME, 443, timeout=20)
    try:
        conn.request("GET", "/carryover/status", headers={name.strip(): value.strip()})
        resp = conn.getresponse()
        body = resp.read(1 << 20)
    finally:
        conn.close()
    if resp.status != 200:
        raise OSError(f"HTTP {resp.status}")
    return json.loads(body)


def _wait_status(values, ip_var, ok, what, tries=180, every=10):
    for _ in range(tries):
        try:
            st = _co_status(values, ip_var)
        except (OSError, ValueError) as e:
            print(f"    status unreadable ({type(e).__name__})")
        else:
            print(f"    state {st.get('state')}, parked {st.get('parked')}")
            if ok(st):
                return
        time.sleep(every)
    raise SystemExit(f"gave up waiting for {what}")


def wait_new_awaiting(values: dict[str, str]) -> None:
    # A rollback hands the state back to a TD that is handed_off; the TD accepts that import
    # (handoff.py), so the tool must too (carry-over rehearsal 2026-12-15).
    _wait_status(
        values,
        "new_ip",
        lambda st: st.get("state") in ("awaiting", "handed_off"),
        "awaiting (or handed_off, for a rollback)",
        30,
    )


def wait_new_live(values: dict[str, str]) -> None:
    _wait_status(values, "new_ip", lambda st: st.get("state") == "live", "live")


def wait_old_parked(values: dict[str, str]) -> None:
    _wait_status(
        values,
        "old_ip",
        lambda st: st.get("state") == "fenced" and all((st.get("parked") or {"": False}).values()),
        "the old TD's writers to park",
    )


def wait_old_published(values: dict[str, str]) -> None:
    want = int(values["first_epoch"]) - 1
    for _ in range(1000):
        try:
            idx = json.loads(_get(f"https://{PUBLIC_NAME}/ledger/inference/v1/index.json"))
            if any(e.get("epoch_index") == want for e in idx.get("epochs", [])):
                print(f"    epoch {want} is published")
                return
        except (OSError, ValueError):
            pass
        time.sleep(60)
    raise SystemExit(f"epoch {want} was not published")


WAITS = {
    "acme_account": wait_acme_account,
    "tls_ready": wait_tls_ready,
    "same_head": wait_same_head,
    "new_awaiting": wait_new_awaiting,
    "new_live": wait_new_live,
    "old_parked": wait_old_parked,
    "old_published": wait_old_published,
}


def fetch_ledger(base: str, out: Path) -> int:
    """Every published epoch under ``base`` (…/ledger) into a tar, as the TD serves them.
    Public files; nothing is checked here (the new TD checks each under its ledger key)."""
    import io
    import tarfile

    files = (
        "aggregated.jsonl",
        "epoch_summary.json",
        "manifest.json",
        "manifest.sig",
        "_FINALIZED",
    )
    bundle = (
        "receipts.jsonl",
        "relays.jsonl",
        "receipts_manifest.json",
        "receipts_manifest.sig",
    )
    index = json.loads(_get_bytes(f"{base}/inference/v1/index.json"))
    n = 0
    with tarfile.open(out, "w") as tar:
        for e in index.get("epochs", []):
            eid = str(e["epoch_id"])
            if not re.fullmatch(r"[A-Za-z0-9._-]+", eid) or eid in (".", ".."):
                raise SystemExit(f"an unusable epoch id in the index: {eid[:40]!r}")
            for name in files + bundle:
                try:
                    data = _get_bytes(f"{base}/inference/v1/{eid}/{name}")
                except urllib.error.HTTPError as err:
                    if err.code == 404 and name in bundle:
                        continue
                    raise
                info = tarfile.TarInfo(f"inference/v1/{eid}/{name}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            n += 1
    print(f"{n} epochs into {out}")
    return 0


def _get_bytes(url: str, timeout: float = 30) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 (fixed URLs)
        return resp.read(256 << 20)


# ---------------------------------------------------------------------------------------


def run(steps: list[Step], execute: bool, out=None, values: dict[str, str] | None = None) -> int:
    out = out or sys.stdout
    values = dict(values or {})
    print("EXECUTING" if execute else "DRY RUN: nothing is run (add --execute)", file=out)
    for i, step in enumerate(steps, 1):
        print(f"\n[{i}] {_fill(step.why, values)}", file=out)
        if step.wait:
            print(f"    (waits: {step.wait})", file=out)
            if execute:
                WAITS[step.wait](values)
            continue
        if not step.argv:
            continue
        argv = step.render(values)
        where = f"(cd {shlex.quote(step.cwd)} && " if step.cwd else ""
        print(f"    $ {where}{shlex.join(argv)}{')' if step.cwd else ''}", file=out)
        if not execute:
            continue
        if step.cwd:
            Path(step.cwd).mkdir(parents=True, exist_ok=True)
        done = subprocess.run(
            argv,
            cwd=step.cwd,
            text=True,
            check=False,
            stdout=subprocess.PIPE if step.capture else None,
        )
        if done.returncode != 0:
            print(f"    FAILED (exit {done.returncode}); stopping here", file=out)
            return 1
        if step.capture:
            values[step.capture] = done.stdout.strip()
    return 0


def notes(tag: str) -> int:
    template = (HERE / "release-notes" / "TEMPLATE.md").read_text(encoding="utf-8")
    compose = (HERE / "docker-compose.yaml").read_text(encoding="utf-8")
    images = dict.fromkeys(("gateway", "tls"), "<digest>")
    for image in app_compose.IMAGE_LINE.findall(compose):
        images["tls" if "-tls@" in image else "gateway"] = image
    frozen = frozen_path(tag)
    values = {
        "tag": tag,
        "commit": subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"],
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip()
        or "<commit>",
        "gateway_image": images["gateway"],
        "tls_image": images["tls"],
        "compose_file": frozen.name,
        "compose_hash": hashlib.sha256(frozen.read_bytes()).hexdigest()
        if frozen.exists()
        else "<freeze first: app_compose.py freeze>",
    }
    out = HERE / "release-notes" / f"{tag}.md"
    if out.exists():
        print(f"{out.name} exists; not overwritten")
        return 1
    out.write_text(_fill(template, values), encoding="utf-8")
    print(f"wrote {out.relative_to(REPO)}: fill in every <...> from the live TD before publishing")
    return 0


def _name(text: str) -> str:
    if not NAME_RE.match(text):
        raise argparse.ArgumentTypeError(f"not a GCE instance name: {text!r}")
    return text


def main(argv: list[str] | None = None) -> int:
    global PUBLIC_NAME
    env = os.environ
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", default=env.get("FUGAL_TDX_PROJECT", "<gcp-project>"))
    ap.add_argument("--zone", default=env.get("FUGAL_TDX_ZONE", "us-central1-a"))
    ap.add_argument("--address", default=env.get("FUGAL_TDX_ADDRESS", "fugal-gateway-ip"))
    ap.add_argument(
        "--workdir",
        type=Path,
        default=Path(env.get("FUGAL_TDX_WORKDIR", "~/fugal-deploy/tdx")).expanduser(),
    )
    ap.add_argument(
        "--name",
        default=env.get("FUGAL_TDX_NAME", PUBLIC_NAME),
        help="the public API name (FUGAL_TDX_NAME; default api.fugalai.com). A test TD uses "
        "its own test name, which its frozen compose must name too",
    )
    ap.add_argument(
        "--pull-service-account",
        default=env.get("FUGAL_TDX_PULL_SA", ""),
        help="the service account the TD keeps to pull the private images "
        "(FUGAL_TDX_PULL_SA); empty: no account (public images)",
    )
    ap.add_argument(
        "--boot-image-tar",
        default=env.get("FUGAL_TDX_BOOT_IMAGE_TAR", ""),
        help="dstack-cloud's boot_image_tar (FUGAL_TDX_BOOT_IMAGE_TAR)",
    )
    ap.add_argument(
        "--machine",
        default=env.get("FUGAL_TDX_MACHINE", MACHINE),
        help=f"the TD's GCE machine type (FUGAL_TDX_MACHINE; default {MACHINE})",
    )
    ap.add_argument("--execute", action="store_true", help="run the commands (default: print)")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan", help="every step of a release, printed")
    p.add_argument("--tag", required=True)
    p.add_argument("--new", required=True, type=_name)
    p.add_argument("--old", type=_name)
    p = sub.add_parser("create")
    p.add_argument("--tag", required=True)
    p.add_argument("--new", required=True, type=_name)
    p = sub.add_parser("push")
    p.add_argument("--new", required=True, type=_name)
    p.add_argument("--bundle", required=True, help="path of the secret bundle (never printed)")
    p.add_argument("--tag")
    p.add_argument("--base", default="", help="the base --inspect measured on this TD")
    p.add_argument("--instance-id", default="", help="default: derived from the TD's app.json")
    p = sub.add_parser("cert")
    p.add_argument("--new", required=True, type=_name)
    p.add_argument("--old", type=_name)
    p = sub.add_parser("check")
    p.add_argument("--tag", required=True)
    p.add_argument("--new", required=True, type=_name)
    for verb in ("move-ip", "rollback"):
        p = sub.add_parser(verb)
        p.add_argument("--to", required=True, type=_name)
        p.add_argument("--from", dest="frm", required=True, type=_name)
    p = sub.add_parser("retire")
    p.add_argument("--old", required=True, type=_name)
    p.add_argument("--confirm", required=True, help="the old TD's name, typed again")
    p = sub.add_parser("notes")
    p.add_argument("--tag", required=True)
    for verb in ("handoff", "bridge"):
        p = sub.add_parser(verb)
        p.add_argument("--from", dest="frm", required=True, type=_name)
        p.add_argument("--to", required=True, type=_name)
        p.add_argument(
            "--token-header",
            required=True,
            help='mode-600 file: "Authorization: Bearer <operator token>" (never printed)',
        )
        if verb == "handoff":
            p.add_argument("--peers", required=True, help="the signed peers list (JSON)")
        else:
            p.add_argument(
                "--first-epoch", required=True, type=int, help="the first epoch the new TD closes"
            )
    p = sub.add_parser("fetch-ledger")
    p.add_argument("--base", required=True, help="https://<name>/ledger")
    p.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", args.name):
        print("--name must be a lower-case host name")
        return 2
    PUBLIC_NAME = args.name
    s = Settings(
        args.project,
        args.zone,
        args.address,
        args.workdir,
        pull_sa=args.pull_service_account,
        boot_image_tar=args.boot_image_tar,
        machine=args.machine,
    )

    if args.command == "notes":
        return notes(args.tag)
    if args.command == "fetch-ledger":
        return fetch_ledger(args.base.rstrip("/"), args.out)
    if args.command in ("handoff", "bridge"):
        values = {"token_header": args.token_header}
        if args.command == "handoff":
            steps = steps_handoff(s, args.frm, args.to, args.token_header, args.peers)
        else:
            values["first_epoch"] = str(args.first_epoch)
            steps = steps_bridge(s, args.frm, args.to, args.token_header, args.first_epoch)
        if args.execute:
            mode = os.stat(args.token_header).st_mode & 0o077
            if mode:
                print("--token-header must be mode 600 (no group or other bits)")
                return 2
        return run(steps, execute=args.execute, values=values)
    if args.execute and "<" in s.project:
        print("--execute needs --project or FUGAL_TDX_PROJECT")
        return 2
    if args.command == "plan":
        steps = steps_create(s, args.tag, args.new)
        steps += steps_push(s, args.new, "<bundle file>", args.tag)
        steps += steps_cert(s, args.new, args.old)
        steps += steps_check(s, args.tag, args.new)
        if args.old:
            steps += steps_move(s, args.new, args.old)
            steps.append(Step(f"keep {args.old} running for rollback; retire it later"))
        return run(steps, execute=False)
    if args.command == "create":
        steps = steps_create(s, args.tag, args.new)
        if args.execute:
            print(
                f"[PAID ~{s.cost_per_hour}/hour] this creates TD {args.new} ({s.machine}) "
                f"in {s.project}."
            )
            if input("type the instance name to go on: ").strip() != args.new:
                print("not confirmed; nothing created")
                return 1
    elif args.command == "push":
        steps = steps_push(s, args.new, args.bundle, args.tag, args.base, args.instance_id)
    elif args.command == "cert":
        steps = steps_cert(s, args.new, args.old)
    elif args.command == "check":
        steps = steps_check(s, args.tag, args.new)
    elif args.command in ("move-ip", "rollback"):
        steps = steps_move(s, args.to, args.frm)
    else:  # retire
        if args.confirm != args.old:
            print("--confirm must repeat --old exactly; nothing deleted")
            return 1
        steps = steps_retire(s, args.old)
    return run(steps, execute=args.execute)


if __name__ == "__main__":
    sys.exit(main())
