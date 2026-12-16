"""Compare two JSON values by shape: keys and types, never values.

Used by every lane that checks output against ``tests/fixtures/web/``::

    from tests.shape import assert_same_shape, same_shape, load_fixture

    assert not same_shape(actual, load_fixture("chat_nonstream"))
    assert_same_shape(actual, fixture)          # raises with the readable diff

Rules (``fixture`` is the reference):

- dict: same set of keys. A fixture key starting with ``_`` is a note and is ignored (an
  ``_`` key in ``actual`` is NOT ignored, so a stray note cannot leak into a response).
- list: by element shape. Every actual element must match at least one fixture element
  (a one-element fixture list is a homogeneous template; a mixed one lists each kind).
  An empty fixture list accepts a list of anything; an empty actual list always passes.
- ``None`` in the fixture matches any value. ``None`` in ``actual`` matches only a
  fixture ``None``.
- scalars: str, bool and number are distinct types (``True`` is not a number; JSON has no
  int/float split, so 1 and 1.5 are both "number").
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "web"


def load_fixture(name: str) -> Any:
    """Load ``tests/fixtures/web/<name>.json``."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


def _kind(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int | float):
        return "number"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list | tuple):
        return "list"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


def _walk(actual: Any, fixture: Any, path: str, out: list[str]) -> None:
    if fixture is None:
        return
    ka, kf = _kind(actual), _kind(fixture)
    if ka != kf:
        out.append(f"{path}: expected {kf}, got {ka}")
        return
    if kf == "object":
        want = {k for k in fixture if not (isinstance(k, str) and k.startswith("_"))}
        have = set(actual)
        for k in sorted(want - have, key=str):
            out.append(f"{path}: missing key {k!r}")
        for k in sorted(have - want, key=str):
            out.append(f"{path}: unexpected key {k!r}")
        for k in sorted(want & have, key=str):
            _walk(actual[k], fixture[k], f"{path}.{k}", out)
    elif kf == "list":
        if not fixture:
            return
        for i, item in enumerate(actual):
            tried: list[list[str]] = []
            for template in fixture:
                sub: list[str] = []
                _walk(item, template, f"{path}[{i}]", sub)
                if not sub:
                    break
                tried.append(sub)
            else:
                # No template fits: report the closest one (fewest differences).
                out.extend(min(tried, key=len))


def same_shape(actual: Any, fixture: Any) -> list[str]:
    """Differences between ``actual`` and ``fixture`` by shape; an empty list means they match.

    Each line starts with a path from ``$``, e.g. ``$.fugal.meta: missing key 'supplier'``.
    """
    out: list[str] = []
    _walk(actual, fixture, "$", out)
    return out


def assert_same_shape(actual: Any, fixture: Any, what: str = "value") -> None:
    diff = same_shape(actual, fixture)
    if diff:
        raise AssertionError(f"{what} differs in shape from the fixture:\n  " + "\n  ".join(diff))
