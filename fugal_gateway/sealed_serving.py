"""The serving process's sealed-gateway parts, in one place (``Gateway.sealed``).

Built by ``cli.serve`` from ``SealedConfig`` (config.py) only when at least one of them is
configured; otherwise ``Gateway.sealed`` is None and the gateway is exactly as before:

- ``files``: ``/live/*`` and ``/ledger/*`` (public_files.py);
- ``ops``: the operator view ``/ops/v1/*`` (opsview.py);
- ``reloader``: the in-process head reload (head_reload.py);
- ``baked``: the baked supplier list in force (baked.py), with ``FUGAL_GATEWAY_SEALED=1``;
- ``sealed_mode``: ``FUGAL_GATEWAY_SEALED=1``, which also closes the loopback operator
  ``/health`` (only the token opens it).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from fugal_gateway import httpclient, sealed_bundle


@dataclass
class SealedServing:
    sealed_mode: bool = False
    files: Any = None  # public_files.PublicFiles
    ops: Any = None  # opsview.OpsView
    reloader: Any = None  # head_reload.HeadReloader
    baked: Any = None  # baked.BakedList

    async def route(
        self, gw: Any, request: Request, path: str, not_found: Callable[[], Response]
    ) -> Response | None:
        """The response for a GET (or an operator view POST) this part serves, or None (the
        ordinary dispatch then answers, with its 404). ``not_found`` makes that same 404."""
        from fugal_gateway.handlers import info

        if request.method == "POST":
            if self.ops is not None and self.ops.enabled and path.startswith("/ops/v1/"):
                return await self.ops.respond(
                    gw, request, path, info.address_of(gw, request), not_found
                )
            return None
        if self.files is not None and self.files.target(path) is not None:
            return await self.files.respond(request, path, not_found)
        if self.ops is not None and self.ops.enabled and path.startswith("/ops/v1/"):
            return await self.ops.respond(
                gw, request, path, info.address_of(gw, request), not_found
            )
        return None

    def problems(self) -> list[str]:
        return [] if self.reloader is None else self.reloader.problems()

    def state(self) -> dict[str, Any]:
        """For ``/ops/v1/sealed``: names, hosts and states, never a secret value."""
        bundle = sealed_bundle.active()
        egress = httpclient.supplier_egress()
        return {
            "sealed_mode": self.sealed_mode,
            "bundle": None
            if bundle is None
            else {
                "source": bundle.source,
                "env": sorted(bundle.env),
                "supplier_keys": sorted(bundle.supplier_keys),
                "ledger_signing_key": bool(bundle.ledger_signing_key),
                "operator_token": bool(bundle.operator_token_sha256),
                "acme_dns_token": bundle.acme_dns_token_present,
            },
            "baked_suppliers": None if self.baked is None else self.baked.statement(),
            "egress": None if egress is None else {k: sorted(v) for k, v in sorted(egress.items())},
            "head_reload": None if self.reloader is None else self.reloader.snapshot(),
            "public_files": None
            if self.files is None
            else {"live": bool(self.files.live_dir), "ledger": bool(self.files.ledger_dir)},
        }


__all__ = ["SealedServing"]
