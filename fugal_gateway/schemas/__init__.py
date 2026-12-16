"""JSON Schemas for everything that crosses a process or repo boundary.

The subnet repo carries its own copies of the artifact schemas (it cannot import this
private package); `tests/test_schemas.py` pins their hashes so the two cannot drift.
"""

from __future__ import annotations

import json
from functools import cache
from importlib import resources
from typing import Any

import jsonschema


@cache
def load(name: str) -> dict[str, Any]:
    return json.loads(resources.files(__package__).joinpath(f"{name}.schema.json").read_text())


def validate(name: str, instance: Any) -> None:
    """Raise jsonschema.ValidationError if ``instance`` does not match schema ``name``."""
    jsonschema.validate(instance, load(name), format_checker=jsonschema.FormatChecker())
