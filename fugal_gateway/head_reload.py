"""In-process head reload: serve the head fugal-core's follower lands, without a restart.

On the production server the follower (fugal-core ``scripts/follow_champion.py``) writes a
pointer, and a root oneshot (``fugal-apply-head-gateway``) copies the head, writes a systemd
drop-in and RESTARTS the gateway, putting the old drop-in back if the new head does not
come up. In the sealed box there is no systemd, no root shell and no restart to spare, so
the serving process does it itself (docs/SEALED_GATEWAY_DESIGN.md 8, step 4):

1. Every ``FUGAL_GATEWAY_HEAD_RELOAD_S`` it reads the pointer ``FUGAL_HEAD_POINTER`` names
   (the same file, checked the way the applier checks it: a version-1 pointer, the head and
   menu named by their sha256, protocol 4 or 5, the head beside the pointer).
2. If it names a head other than the one served, it builds a NEW router beside the served
   one (``fugal.router.Fugal()``, which reads the same pointer and refuses bytes that are
   not their hash). The served router keeps answering meanwhile.
3. It checks the new router names exactly the pointer's head, menu and protocol (and, for a
   v5 head, the lam of its landing record, as the applier checked ``/health``), and that a
   route and a pick answer for a fixed question (a local forward pass; nothing is called).
4. With the safety floor set (router_floor.py, ``FUGAL_GATEWAY_ROUTER_FLOOR``), both heads
   pick on our fixed labelled test set and the new one must score at least the served one.
5. Only then is it swapped in (``CorePicker.replace``): passes already running finish on the
   old head, the next one runs on the new.

A head that fails any step is not served and not tried again while the pointer names it;
the previous head keeps serving and the operator ``/health`` says why. Unlike the applier
it writes no ``HOLD`` into the follower's directory: in the sealed box nobody could remove
it, so the next champion the follower lands is tried as usual. A protocol 3 pointer is
refused, as the applier refused it (v3 heads were a manual switch).

THE LAST GOOD HEAD. Each time a head is served (at start and after each reload) the
pointer bytes that named it are kept beside the pointer as ``last-good.json``, and
``served.json`` records what is served (head, menu, protocol, epoch, backbone) for the
``/attestation`` document. At a restart ``start_router`` tries the follower's pointer
first; if that head does not load it serves the last good pointer instead, and, with
none, the head the image ships (fugal-core's own choice when no pointer exists). Only
when nothing loads does ``serve`` stop. The head that failed is marked failed for the
reload, so it is not loaded again while the pointer names it, and the operator
``/health`` says what happened.

Building the new router loads a second copy of the backbone (about 2.4 GB in fp32) for the
length of the check; it is released when the old router is no longer referenced. Reusing
the served backbone would save that, but a head may name another backbone revision
(fugal-core backbone v2), so the safe choice is a full, independent load.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("fugal_gateway.head_reload")

HEX = re.compile(r"[0-9a-f]{64}")
MAX_POINTER, MAX_RECORD = 64 << 10, 256 << 10
PROBE_QUERY = "What is 15% of 240?"  # the applier's own check question
RELOADABLE_PROTOCOLS = (4, 5)


class Refuse(Exception):
    """A pointer or head that is not served. The message is shown to the operator."""


@dataclass(frozen=True)
class Wanted:
    head_sha256: str
    menu_hash: str | None
    protocol: int
    head_path: str
    epoch: str = "?"
    uid: Any = "?"

    @property
    def key(self) -> tuple[str, str | None, int]:
        return (self.head_sha256, self.menu_hash, self.protocol)


def _read_regular(path: str, limit: int) -> bytes | None:
    """A regular file's bytes (no symlink), at most ``limit``; None when it does not exist."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as e:
        what = "a symlink" if e.errno == errno.ELOOP else f"unreadable ({type(e).__name__})"
        raise Refuse(f"{path} is {what}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refuse(f"{path} is not a regular file")
        if st.st_size > limit:
            raise Refuse(f"{path} is larger than {limit} bytes")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise Refuse(f"{path} is larger than {limit} bytes")
    return data


def read_pointer(path: str) -> Wanted | None:
    """The pointer at ``path`` as the applier reads it; None when there is none yet."""
    data = _read_regular(path, MAX_POINTER)
    if data is None:
        return None
    return parse_pointer(data, path)


def parse_pointer(data: bytes, path: str) -> Wanted:
    """``data``, read from ``path``, as a pointer (``read_pointer``'s checks)."""
    try:
        p = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refuse("the head pointer is not JSON") from None
    if not isinstance(p, dict) or p.get("version") != 1:
        raise Refuse("the head pointer is not a version-1 pointer")
    h = p.get("head_sha256")
    if not isinstance(h, str) or not HEX.fullmatch(h) or p.get("head") != h + ".npz":
        raise Refuse("the head pointer's head_sha256 / head are malformed")
    here = os.path.dirname(os.path.realpath(path))
    named = p.get("dir")
    if named is not None and (not isinstance(named, str) or os.path.realpath(named) != here):
        raise Refuse("the head pointer names a directory other than its own")
    proto = p.get("protocol")
    if isinstance(proto, bool) or proto not in (3, 4, 5):
        raise Refuse(f"the head pointer's protocol {proto!r} is not 3, 4 or 5")
    menu = None
    if proto in (4, 5):
        menu = p.get("menu_hash")
        if (
            not isinstance(menu, str)
            or not HEX.fullmatch(menu)
            or p.get("menu") != (f"menus/{menu}.json")
        ):
            raise Refuse("the head pointer's menu_hash / menu are malformed")
    epoch = p.get("epoch") if isinstance(p.get("epoch"), str) else "?"
    uid = (
        p.get("uid")
        if isinstance(p.get("uid"), int) and not isinstance(p.get("uid"), bool)
        else "?"
    )
    return Wanted(h, menu, proto, os.path.join(here, h + ".npz"), epoch[:32], uid)


def landed_lam(head_path: str, head_sha256: str) -> float:
    """The lam a v5 head is served at: its landing record's (beside the head, same stem),
    in (0, 10000], and only from a record that names this head."""
    stem = head_path[:-4] if head_path.endswith(".npz") else head_path
    data = _read_regular(stem + ".landed.json", MAX_RECORD)
    if data is None:
        raise Refuse("the v5 head has no landing record")
    try:
        r = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refuse("the landing record is not JSON") from None
    if not isinstance(r, dict) or r.get("head_sha256") != head_sha256:
        raise Refuse("the landing record does not name this head")
    lam = r.get("lam")
    if isinstance(lam, bool) or not isinstance(lam, int | float) or not 0 < lam <= 10000:
        raise Refuse(f"the v5 landing record names no lam in (0, 10000]: {lam!r}")
    return float(lam)


def served_key(identity: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    """(head sha256, menu hash, protocol) of what a router's identity says it serves."""
    return (identity.get("head_sha256"), identity.get("menu_hash"), identity.get("protocol"))


def default_build() -> Any:
    """A new ``fugal.router.Fugal``: it reads ``FUGAL_HEAD_POINTER`` itself."""
    from fugal.router import Fugal  # lazy: private, and torch is behind it

    return Fugal()


# The files kept beside the follower's pointer (same directory, so a kept pointer names
# the same heads and menus).
LAST_GOOD_NAME = "last-good.json"
SERVED_NAME = "served.json"
SHIPPED = "the head the image ships"
SEED = "the seed head"


def last_good_path(pointer_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(pointer_path)), LAST_GOOD_NAME)


def served_path(pointer_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(pointer_path)), SERVED_NAME)


def build_at(pointer: str | None) -> Any:
    """A ``fugal.router.Fugal`` serving the pointer at ``pointer`` (None: no pointer, so the
    configured head). fugal-core reads ``FUGAL_HEAD_POINTER`` once, at import, into
    ``fugal.router.HEAD_POINTER``; it is set for this one load and put back, so the reload
    keeps reading the follower's pointer."""
    import fugal.router as core  # lazy: private, and torch is behind it

    before = core.HEAD_POINTER
    core.HEAD_POINTER = pointer
    try:
        return core.Fugal()
    finally:
        core.HEAD_POINTER = before


def _write_atomic(path: str, data: bytes) -> None:
    directory = os.path.dirname(path)
    tmp = os.path.join(directory, f".tmp.{os.path.basename(path)}.{os.getpid()}")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def remember_served(pointer_path: str, identity: Mapping[str, Any]) -> bool:
    """After a head is served: write ``served.json`` and, when the follower's pointer names
    exactly what is served, keep its bytes as ``last-good.json``. Returns whether it was
    kept. Never raises: a failure here is logged and serving goes on."""
    try:
        kept = False
        want = None
        data = _read_regular(pointer_path, MAX_POINTER)
        if data is not None:
            want = parse_pointer(data, pointer_path)
            if served_key(identity) == want.key:
                _write_atomic(last_good_path(pointer_path), data)
                kept = True
        doc = {
            "head_sha256": identity.get("head_sha256"),
            "menu_hash": identity.get("menu_hash"),
            "protocol": identity.get("protocol"),
            "epoch": want.epoch if kept and want is not None else identity.get("menu_epoch"),
            "backbone": identity.get("backbone_revision"),
            "from": "pointer" if kept else "other",
        }
        _write_atomic(served_path(pointer_path), (json.dumps(doc, sort_keys=True) + "\n").encode())
        return kept
    except (Refuse, OSError) as e:
        log.error("head reload: could not record the served head (%s)", e)
        return False


@dataclass
class StartedRouter:
    fugal: Any
    served_from: str  # "pointer", "last-good", SEED or SHIPPED
    failed: dict[tuple[str, str | None, int], str]  # for HeadReloader.failed
    problem: str | None = None  # for the operator /health


def start_router(
    pointer_path: str,
    *,
    build: Callable[[str | None], Any] = build_at,
    seed_pointer: str | None = None,
) -> StartedRouter:
    """The router a restart serves: the follower's pointer, else the last good pointer,
    else the seed (a pointer baked into the image naming the head production served when
    the image was built, ``FUGAL_GATEWAY_SEED_POINTER``), else the shipped head. With no
    follower pointer yet (a fresh TD), the last good pointer, then the seed, come first.
    Raises the first error only when none of them loads."""

    def attempt(path: str | None) -> tuple[Any, str | None]:
        try:
            return build(path), None
        except BaseException as e:  # noqa: BLE001 - fugal-core stops with SystemExit
            if isinstance(e, KeyboardInterrupt | asyncio.CancelledError):
                raise
            return None, f"{type(e).__name__}: {str(e)[:200]}"

    failed: dict[tuple[str, str | None, int], str] = {}
    tried: list[str | None] = []
    have_pointer = os.path.lexists(pointer_path)
    why = None
    if have_pointer:
        fugal, why = attempt(pointer_path)
        if fugal is not None:
            return StartedRouter(fugal, "pointer", {})
        log.error("head reload: the follower's head did not load at start (%s)", why)
        try:
            want = read_pointer(pointer_path)
        except Refuse:
            want = None
        if want is not None:
            failed[want.key] = f"it did not load at start ({why})"
        tried.append(why)
    last_good = last_good_path(pointer_path)
    if os.path.isfile(last_good):
        fugal, why2 = attempt(last_good)
        if fugal is not None:
            return StartedRouter(
                fugal,
                "last-good",
                failed,
                None
                if not have_pointer
                else f"Head reload: the follower's head did not load at start ({why}); serving "
                "the last good head instead.",
            )
        tried.append(why2)
        log.error("head reload: the last good head did not load (%s)", why2)
    if seed_pointer and os.path.isfile(seed_pointer):
        fugal, why_seed = attempt(seed_pointer)
        if fugal is not None:
            if not have_pointer:
                log.info(
                    "head reload: no follower pointer yet; serving %s from %s until the "
                    "follower lands one",
                    SEED,
                    seed_pointer,
                )
            return StartedRouter(
                fugal,
                SEED,
                failed,
                None
                if not have_pointer
                else f"Head reload: neither the follower's head nor a last good head loaded at "
                f"start ({why}); serving {SEED}.",
            )
        tried.append(why_seed)
        log.error("head reload: the seed head did not load (%s)", why_seed)
    fugal, why3 = attempt(pointer_path if not have_pointer else None)
    if fugal is not None:
        return StartedRouter(
            fugal,
            SHIPPED,
            failed,
            None
            if not have_pointer and not seed_pointer
            else f"Head reload: no follower, last good or seed head loaded at start "
            f"({'; '.join(t for t in tried if t) or 'none there'}); serving {SHIPPED}.",
        )
    tried.append(why3)
    raise RuntimeError("no head loads: " + "; ".join(t for t in tried if t))


class HeadReloader:
    """The reload job for one ``CorePicker`` (``run_once`` is a ``PeriodicJob``)."""

    def __init__(
        self,
        picker: Any,
        pointer_path: str,
        *,
        build: Callable[[], Any] = default_build,
        wrap: Callable[[Any], Any] | None = None,
        clock: Callable[[], float] = time.time,
        input_cap: int | None = None,
        floor: Any = None,
    ) -> None:
        """``input_cap``: FUGAL_GATEWAY_ROUTER_MAX_INPUT_TOKENS; a head whose router does not
        report exactly that input cap is refused (pinned_head.cap_problem)."""
        if not callable(getattr(picker, "replace", None)):
            raise ValueError("head reload needs a picker that can replace its router")
        self.picker = picker
        self.pointer_path = pointer_path
        self.input_cap = input_cap
        # router_floor.RouterFloor, or None (no floor: every head that passes is served).
        self.floor = floor
        self._build = build
        self._wrap = wrap or _core_picker
        self._clock = clock
        self._lock = asyncio.Lock()
        # (head, menu, protocol) -> why it was not served. Not tried again while named.
        self.failed: dict[tuple[str, str | None, int], str] = {}
        self.pointer_problem: str | None = None
        self.applied: list[dict[str, Any]] = []  # newest last, at most 20
        self.last_checked_at: float | None = None
        self.start_problem: str | None = None  # set by cli when start_router fell back

    # ------------------------------------------------------------------ the job

    async def run_once(self) -> str:
        """One look at the pointer. Returns what happened, for logs and tests:
        ``none`` (no pointer yet), ``unchanged``, ``skipped`` (failed before),
        ``refused``, ``failed`` or ``applied``. Never raises for a bad head."""
        async with self._lock:
            self.last_checked_at = self._clock()
            try:
                want = read_pointer(self.pointer_path)
            except Refuse as e:
                if self.pointer_problem != str(e):
                    log.error("head reload: %s; still serving the current head", e)
                self.pointer_problem = str(e)
                return "refused"
            self.pointer_problem = None
            if want is None:
                return "none"
            if served_key(self.picker.identity) == want.key:
                # The follower landed what is already served (e.g. the seed's head): keep
                # its pointer as the last good one, once.
                if not os.path.isfile(last_good_path(self.pointer_path)):
                    remember_served(self.pointer_path, self.picker.identity)
                return "unchanged"
            if want.key in self.failed:
                return "skipped"
            try:
                return await self._apply(want)
            except Refuse as e:
                self._fail(want, str(e))
                return "refused" if want.protocol not in RELOADABLE_PROTOCOLS else "failed"

    async def _apply(self, want: Wanted) -> str:
        if want.protocol not in RELOADABLE_PROTOCOLS:
            raise Refuse(f"protocol {want.protocol} heads are switched by hand, not reloaded")
        lam = landed_lam(want.head_path, want.head_sha256) if want.protocol == 5 else None
        started = time.monotonic()
        log.info(
            "head reload: loading %s (v%d, epoch %s, uid %s) beside the served head",
            want.head_sha256[:16],
            want.protocol,
            want.epoch,
            want.uid,
        )
        try:
            fugal = await asyncio.to_thread(self._build)
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # noqa: BLE001 - fugal-core stops with SystemExit
            if isinstance(e, KeyboardInterrupt):
                raise
            raise Refuse(f"the router did not load it ({type(e).__name__})") from None
        candidate = self._wrap(fugal)
        got = dict(candidate.identity or {})
        if served_key(got) != want.key:
            # The pointer moved while loading, or fugal-core read something else. Not a
            # failure of this head: look again at the next tick.
            if got.get("head_sha256") != want.head_sha256:
                log.warning("head reload: the pointer moved while loading; trying again")
                return "unchanged"
            raise Refuse(
                f"the router loaded menu {str(got.get('menu_hash'))[:16]} / protocol "
                f"{got.get('protocol')}, the pointer names {str(want.menu_hash)[:16]} / "
                f"{want.protocol}"
            )
        if self.input_cap is not None:
            from fugal_gateway.pinned_head import cap_problem

            why = cap_problem(got, self.input_cap)
            if why:
                raise Refuse(why)
        if lam is not None:
            served_lam = got.get("lambda")
            if isinstance(served_lam, bool) or not isinstance(served_lam, int | float):
                raise Refuse("the router reports no lambda for the v5 head")
            if float(served_lam) != lam:
                raise Refuse(f"the router serves lam {served_lam}, the landing record says {lam}")
        try:
            rows = await asyncio.to_thread(candidate.ranking, PROBE_QUERY)
            if not rows:
                raise Refuse("the new head ranked no model")
            await asyncio.to_thread(
                candidate.pick, PROBE_QUERY, max_tokens=None, client_system=None
            )
        except Refuse:
            raise
        except Exception as e:  # noqa: BLE001 - any failure of the check refuses the head
            raise Refuse(f"the check route or pick failed ({type(e).__name__})") from None
        if self.floor is not None:
            try:
                why = await self.floor.judge(candidate, self.picker)
            except Exception as e:  # noqa: BLE001 - a floor that cannot score refuses
                raise Refuse(f"the safety floor could not score it ({type(e).__name__})") from None
            if why:
                raise Refuse(why)
        old = served_key(self.picker.identity)
        self.picker.replace(fugal)
        self.start_problem = None
        await asyncio.to_thread(remember_served, self.pointer_path, got)
        took = time.monotonic() - started
        self.applied = [
            *self.applied[-19:],
            {
                "at": int(self._clock()),
                "head_sha256": want.head_sha256,
                "menu_hash": want.menu_hash,
                "protocol": want.protocol,
                "epoch": want.epoch,
                "uid": want.uid,
                "lam": lam,
                "ready_s": round(took, 1),
                "previous_head_sha256": old[0],
            },
        ]
        log.info(
            "head reload: APPLIED %s (v%d%s); was %s; ready after %.0f s",
            want.head_sha256[:16],
            want.protocol,
            f", lam {lam:g}" if lam is not None else "",
            str(old[0])[:16],
            took,
        )
        return "applied"

    def _fail(self, want: Wanted, why: str) -> None:
        self.failed[want.key] = why
        log.error(
            "head reload: NOT serving %s (v%d): %s; still serving %s",
            want.head_sha256[:16],
            want.protocol,
            why,
            str(self.picker.identity.get("head_sha256"))[:16],
        )

    # ------------------------------------------------------------------ for /health

    def problems(self) -> list[str]:
        out = [self.start_problem] if self.start_problem else []
        if self.pointer_problem:
            out.append(f"Head reload: {self.pointer_problem}; the current head keeps serving.")
        try:
            want = read_pointer(self.pointer_path)
        except Refuse:
            want = None
        if want is not None and want.key in self.failed:
            out.append(
                f"Head reload: the follower's head {want.head_sha256[:16]} (v{want.protocol}) "
                f"is not served: {self.failed[want.key]}. The previous head keeps serving."
            )
        return out

    def snapshot(self) -> dict[str, Any]:
        return {
            "floor": None if self.floor is None else self.floor.snapshot(),
            "pointer": self.pointer_path,
            "last_checked_at": self.last_checked_at,
            "applied": list(self.applied[-5:]),
            "failed": [
                {"head_sha256": k[0], "menu_hash": k[1], "protocol": k[2], "why": v}
                for k, v in self.failed.items()
            ],
        }


def _core_picker(fugal: Any) -> Any:
    from fugal_gateway.selection import CorePicker

    return CorePicker(fugal)


__all__ = [
    "HeadReloader",
    "Refuse",
    "StartedRouter",
    "Wanted",
    "build_at",
    "landed_lam",
    "last_good_path",
    "parse_pointer",
    "read_pointer",
    "remember_served",
    "served_key",
    "served_path",
    "start_router",
]
