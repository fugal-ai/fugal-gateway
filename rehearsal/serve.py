"""``fugal-gateway serve`` for the rehearsal, with the fake router in place of fugal-core.

The real router (fugal-core, with torch behind it) is not installed in the rehearsal's
environment. This runs the real ``cli.main(["serve", ...])`` with exactly one thing
replaced: ``cli.load_router`` returns the tests' priced fake picker. Named-model requests,
which are the only ones a miner serves, never consult the router; ``fugal/auto`` would get
the fake's fixed pick. Everything else (configuration, catalog, journal, Supabase billing,
the miner supplier reading the control process's snapshot, the app) is the shipped code.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fugal_gateway import cli  # noqa: E402
from tests.app import world as W  # noqa: E402


def _fake_router(env):
    return W.PricedPicker(always=W.ENTRY)


def main(argv: list[str] | None = None) -> int:
    cli.load_router = _fake_router
    return cli.main(["serve", *(argv if argv is not None else sys.argv[1:])])


if __name__ == "__main__":
    raise SystemExit(main())
