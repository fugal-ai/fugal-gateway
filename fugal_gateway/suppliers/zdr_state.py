"""Suppliers whose zero retention a receipt refuted, kept across restarts.

A receipt that says zero retention did not hold on a zero-retention route
(``suppliers/receipts.py``) takes every route of that supplier out of the Zero retention
preset at once. This file keeps that across restarts until an operator clears it::

    {"refuted": {"cheaperinference": {"at": 1796300000, "reason": "..."}}}

Path: ``FUGAL_GATEWAY_ZDR_STATE`` (default: ``zdr_refuted.json`` beside the journal).
``fugal-gateway zdr-refuted show`` prints it; ``fugal-gateway zdr-refuted clear <id>``
removes one supplier (then restart ``fugal-gateway``). Written atomically; no content,
no key.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Any


def read_state(path: str) -> dict[str, Any]:
    """The state; an absent file is no refutation. An unreadable one raises: a gateway
    must not forget a refutation because the file is broken."""
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        return {"refuted": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("refuted"), dict):
        raise ValueError(f"{path}: not a zero-retention state file")
    return doc


def refuted(path: str) -> frozenset[str]:
    return frozenset(read_state(path)["refuted"])


def _write(path: str, doc: dict[str, Any]) -> None:
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".zdr_refuted.", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1, sort_keys=True)
            f.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def record_refuted(path: str, supplier_id: str, reason: str) -> None:
    doc = read_state(path)
    if supplier_id not in doc["refuted"]:
        doc["refuted"][supplier_id] = {"at": int(time.time()), "reason": reason[:200]}
        _write(path, doc)


def clear(path: str, supplier_id: str) -> bool:
    """Remove one supplier; False when it was not listed."""
    doc = read_state(path)
    if doc["refuted"].pop(supplier_id, None) is None:
        return False
    _write(path, doc)
    return True
