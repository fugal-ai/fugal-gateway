"""The outside probe behind ``fugal-gateway check --outside <base url>``.

The sealed gateway (docs/SEALED_GATEWAY_DESIGN.md) serves from its own VM at
``https://api.fugalai.com``. Nobody can log in to it, and its loopback operator ``/health`` is
closed, so ``fugal-gateway check --url http://127.0.0.1:8190`` on the production server no
longer watches what customers use. This module asks the way a customer (and, with the operator
token, the operator) can ask, from another machine, and returns plain sentences, one per
problem. The sentences carry no changing number, so ``check.py`` can alert on a change of state.

Probes, all free (no key, no inference):

- ``GET /health``: answers 200 with status ``ok``; its ``router.head_sha256`` is kept for the
  head check;
- ``GET /v1/prices``: answers with a list of models, at least one;
- ``POST /v1/route`` with a fixed short query (a local forward pass, never a model call):
  answers with a pick within ``route_limit_s``;
- ``GET /attestation?nonce=<hex>``: answers with schema ``fugal-gateway-attestation/1`` and
  echoes the nonce (the quote itself is not verified here: that is the customer's check,
  docs/SEALED_GATEWAY_DESIGN.md);
- the TLS certificate: verifies, and is not about to expire;
- optional, ``expect_head``: the head ``/health`` names is the one the production server's
  follower expects;
- optional, with an operator token: ``GET /ops/v1/health``, the operator view: its
  ``problems``. The journal's (rows open past their deadline, charges unsettled for too
  long, the reconciler's last error, the journal unreadable) count with the customer-facing
  probes: they decide up or down. Every other sentence (a price that could not be refreshed,
  a route without an official row, a supplier note, ...) is an operator WARNING: it often
  stands for days, so it is announced once when it appears and once when it clears, and it
  never decides up or down. A warning can be acknowledged in an ignore file
  (``read_ignore``).

A 429 from a public probe means the gateway answered (the address is rate limited) and is
not reported. The token is only ever sent as ``Authorization: Bearer``; it is never printed
or put in a sentence, and an exception is reported by its class, never its text.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROUTE_QUERY = "Status check: what is 2 + 2?"
ATTEST_SCHEMA = "fugal-gateway-attestation/1"
DEFAULT_TIMEOUT_S = 8.0
DEFAULT_ROUTE_LIMIT_S = 10.0
CERT_WARN_DAYS = 14
CERT_URGENT_DAYS = 3
MAX_BODY = 1_000_000
DEFAULT_IGNORE_FILE = "/etc/fugal-gateway/outside-ignore.txt"
# An operator-view sentence holding one of these is a journal problem (handlers/info.py
# ``problems``): it counts with the customer-facing probes. Anything else is a warning.
JOURNAL_MARKERS = (
    "The request journal cannot be read",
    "Settlement is failing",
    "for billing to confirm its charge",
    "The reconciler's last pass failed",
    "Journal rows are open past their deadline",
)

# (method, url, headers, body or None, timeout_s) -> (HTTP status, body bytes). Raises on a
# transport failure or a timeout.
Http = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, bytes]]
# (host, port, timeout_s) -> days until the certificate expires. Raises ssl.SSLError when
# it does not verify, or OSError when the connection fails.
CertDays = Callable[[str, int, float], float]


def urllib_http(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, resp.read(MAX_BODY)
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read(MAX_BODY)
        except Exception:  # noqa: BLE001 - the status is what matters
            return e.code, b""


def cert_days_left(host: str, port: int, timeout: float) -> float:
    """Days until the certificate ``host:port`` presents expires, after the default
    verification (chain and name). Raises ``ssl.SSLError`` if it does not verify."""
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname=host) as tls:
            cert = tls.getpeercert()
    if not cert or "notAfter" not in cert:
        raise ssl.SSLError("no certificate")
    return (ssl.cert_time_to_seconds(str(cert["notAfter"])) - time.time()) / 86_400.0


def _json(body: bytes) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        return None


@dataclass
class Outcome:
    """What one probe run saw."""

    problems: list[str] = field(default_factory=list)  # decide up or down
    warnings: list[str] = field(default_factory=list)  # operator view only; never decide
    operator_read: bool = False  # the operator view answered with its problems list
    served_head: str | None = None  # router.head_sha256 from /health, when it answered


def warning_id(text: str) -> str:
    """A stable id for one warning sentence (a hash of its text)."""
    return hashlib.sha256(text.encode()).hexdigest()[:10]


def read_ignore(path: Path) -> tuple[list[str], str | None]:
    """(substrings, a problem sentence) from the ignore file: one substring per line, ``#``
    starts a comment, blank lines are skipped. A missing file ignores nothing and is not a
    problem; an unreadable one is (reported as a warning, never blocking)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], None
    except (OSError, ValueError) as e:
        return [], f"The check cannot read its ignore file ({type(e).__name__})."
    found = [ln.strip() for ln in text.splitlines()]
    return [ln for ln in found if ln and not ln.startswith("#")], None


def is_ignored(sentence: str, ignore: Sequence[str]) -> bool:
    """True when a line of the ignore file is a substring of ``sentence`` (any case)."""
    low = sentence.lower()
    return any(i.lower() in low for i in ignore)


def head_from_pointer(text: str) -> str | None:
    """``head_sha256`` of fugal-follow's pointer (``current.json``), or None when the
    file does not hold one."""
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    head = doc.get("head_sha256") if isinstance(doc, dict) else None
    return head if isinstance(head, str) and len(head) == 64 else None


# --------------------------------------------------------------------------- the probes


class Prober:
    def __init__(
        self,
        base_url: str,
        http: Http = urllib_http,
        *,
        cert: CertDays = cert_days_left,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        route_limit_s: float = DEFAULT_ROUTE_LIMIT_S,
        ops_token: str = "",
        nonce: Callable[[], str] = lambda: secrets.token_hex(16),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base = base_url.rstrip("/")
        parsed = urllib.parse.urlsplit(self.base)
        self.host = parsed.hostname or self.base
        self.port = parsed.port or 443
        self.https = parsed.scheme == "https"
        self.http, self.cert = http, cert
        self.timeout_s, self.route_limit_s = timeout_s, route_limit_s
        self.ops_token = ops_token.strip()
        self.nonce = nonce
        self.clock = clock
        self.served_head: str | None = None
        self.warnings: list[str] = []
        self.operator_read = False

    # --- plumbing

    def _call(
        self,
        method: str,
        path: str,
        body: Any = None,
        timeout: float | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, Any]:
        h = {"accept": "application/json", "user-agent": "fugal-gateway-check"}
        h.update(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["content-type"] = "application/json"
        status, raw = self.http(method, self.base + path, h, data, timeout or self.timeout_s)
        return status, _json(raw)

    @staticmethod
    def _class(e: BaseException) -> str:
        return type(e).__name__  # never str(e): it can quote a URL or a header

    # --- one function per probe; each returns a list of sentences

    def health(self) -> list[str]:
        try:
            status, doc = self._call("GET", "/health")
        except Exception as e:  # noqa: BLE001
            return [f"{self.host} is not answering /health ({self._class(e)})."]
        if status != 200:
            return [f"{self.host} answered /health with HTTP {status}."]
        if not isinstance(doc, dict):
            return [f"{self.host} answered /health with something that is not JSON."]
        router = doc.get("router")
        head = router.get("head_sha256") if isinstance(router, dict) else None
        self.served_head = head if isinstance(head, str) else None
        if doc.get("status") != "ok":
            return [f"{self.host} reports status {doc.get('status')!r}."]
        return []

    def prices(self) -> list[str]:
        try:
            status, doc = self._call("GET", "/v1/prices")
        except Exception as e:  # noqa: BLE001
            return [f"{self.host} is not answering /v1/prices ({self._class(e)})."]
        if status == 429:
            return []
        if status != 200:
            return [f"{self.host} answered /v1/prices with HTTP {status}."]
        models = doc.get("models") if isinstance(doc, dict) else None
        if not isinstance(models, list) or not models:
            return [f"{self.host} answered /v1/prices with no model."]
        return []

    def route(self) -> list[str]:
        started = self.clock()
        try:
            status, doc = self._call(
                "POST", "/v1/route", {"query": ROUTE_QUERY}, timeout=self.route_limit_s
            )
        except Exception as e:  # noqa: BLE001
            took = self.clock() - started
            if isinstance(e, TimeoutError) or took >= self.route_limit_s:
                return [f"A free /v1/route pick took longer than {self.route_limit_s:g} s."]
            return [f"{self.host} is not answering /v1/route ({self._class(e)})."]
        if status == 429:
            return []
        if status != 200:
            return [f"{self.host} answered /v1/route with HTTP {status}."]
        if self.clock() - started > self.route_limit_s:
            return [f"A free /v1/route pick took longer than {self.route_limit_s:g} s."]
        ranked = doc.get("ranked") if isinstance(doc, dict) else None
        if not isinstance(ranked, list) or not ranked:
            return [f"{self.host} answered /v1/route with no pick."]
        return []

    def attestation(self) -> list[str]:
        nonce = self.nonce()
        try:
            status, doc = self._call("GET", "/attestation?nonce=" + nonce)
        except Exception as e:  # noqa: BLE001
            return [f"{self.host} is not answering /attestation ({self._class(e)})."]
        if status == 429:
            return []
        if status != 200:
            return [f"{self.host} answered /attestation with HTTP {status}."]
        if not isinstance(doc, dict) or doc.get("schema") != ATTEST_SCHEMA:
            return [f"{self.host} answered /attestation with a schema other than {ATTEST_SCHEMA}."]
        if doc.get("nonce") != nonce:
            return [f"{self.host} did not echo the nonce in /attestation."]
        return []

    def certificate(self) -> list[str]:
        if not self.https:
            return []
        try:
            days = self.cert(self.host, self.port, self.timeout_s)
        except ssl.SSLError as e:
            return [f"The TLS certificate of {self.host} does not verify ({self._class(e)})."]
        except Exception as e:  # noqa: BLE001
            return [
                f"{self.host} could not be reached to read its TLS certificate ({self._class(e)})."
            ]
        if days < 0:
            return [f"The TLS certificate of {self.host} has expired."]
        if days < CERT_URGENT_DAYS:
            return [f"The TLS certificate of {self.host} expires in under {CERT_URGENT_DAYS} days."]
        if days < CERT_WARN_DAYS:
            return [f"The TLS certificate of {self.host} expires in under {CERT_WARN_DAYS} days."]
        return []

    def operator(self) -> list[str]:
        """The operator view's journal problems (they decide up or down). Its other
        sentences, and any trouble reading the view, are kept in ``self.warnings``."""
        if not self.ops_token:
            return []
        view = f"The operator view of {self.host}"
        try:
            status, doc = self._call(
                "GET",
                "/ops/v1/health",
                headers={"authorization": "Bearer " + self.ops_token},
            )
        except Exception as e:  # noqa: BLE001
            self.warnings = [f"{view} is not answering ({self._class(e)})."]
            return []
        if status in (401, 404):
            self.warnings = [
                f"{view} refused the check's token (HTTP {status}): "
                "replace the token file or the sealed bundle's operator token."
            ]
            return []
        if status == 429:
            return []
        if status != 200:
            self.warnings = [f"{view} answered with HTTP {status}."]
            return []
        found = doc.get("problems") if isinstance(doc, dict) else None
        if not isinstance(found, list):
            self.warnings = [f"{view} gave no problems list."]
            return []
        self.operator_read = True
        listed = [f"Operator view: {p}" for p in found if p]
        if isinstance(doc, dict) and doc.get("status") not in ("ok", None) and not listed:
            listed.append(f"Operator view: status is {doc.get('status')!r}.")
        journal = [s for s in listed if any(m in s for m in JOURNAL_MARKERS)]
        self.warnings = [s for s in listed if s not in journal]
        return journal

    # --- all of them, at once (the run takes about one probe's time, not the sum)

    def run(self) -> Outcome:
        steps: list[Callable[[], list[str]]] = [
            self.health,
            self.prices,
            self.route,
            self.attestation,
            self.certificate,
            self.operator,
        ]
        with ThreadPoolExecutor(max_workers=len(steps)) as pool:
            futures = [pool.submit(s) for s in steps]
            results = [f.result() for f in futures]
        return Outcome(
            problems=[p for r in results for p in r],
            warnings=list(dict.fromkeys(self.warnings)),
            operator_read=self.operator_read,
            served_head=self.served_head,
        )


def read_outcome(base_url: str, http: Http = urllib_http, **kw: Any) -> Outcome:
    """One run of every probe against ``base_url``."""
    return Prober(base_url, http, **kw).run()


def head_problem(expected: str | None, served: str | None, host: str) -> str | None:
    """The sentence for a served head that is not the expected one, or None. An unknown
    expectation (no pointer yet) or an unknown served head (``/health`` down, already
    reported) is not a mismatch."""
    if not expected or not served or expected == served:
        return None
    return f"{host} serves a head other than the one the production server's follower expects."


def sentences(problems: Sequence[str]) -> str:
    """The one line printed: the first problem, and how many more there are."""
    if not problems:
        return "The outside checks all pass."
    more = len(problems) - 1
    return problems[0] + (f" (and {more} more)" if more else "")
