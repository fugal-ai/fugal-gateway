"""What the gateway does with a request: the HTTP handlers behind ``fugal_gateway.app``,
the request run that owns one answer from the first supplier call to the settled charge,
and the periodic job runner the control process uses.

- ``limits``: per-key sliding-window rate limits and the client address.
- ``ask``: a request body and its buyer headers, parsed and validated.
- ``picks``: running the blocking router pick off the event loop, bounded, with a deadline.
- ``charge``: the money for one finished supplier call, including the awkward cases.
- ``run``: the request run (attempts, fallback, journal, settlement).
- ``answer``: ``POST /v1/chat/completions``, ``POST /v1/messages`` and ``POST /v1/responses``.
- ``info``: ``/health``, ``/v1/models``, ``/v1/me``, ``/v1/route`` and the auth stubs.
- ``jobs``: periodic jobs (the reconciler; with miner supply on, the registry's jobs and
  the epoch finalizer from ``fugal_gateway.control``; credit grants later).
"""
