"""State carry-over between releases of the sealed gateway (docs/SEALED_STATE_CARRYOVER.md).

A dstack TD's data disk opens only under the compose it was made with (the vTPM seal covers
PCR 14, the compose hash), so a new release cannot read the old disk. The old TD hands its
state to the new one instead, sealed to an attested key: ``gate`` (who owns the state, and
the start gate of serve and control), ``archive`` (what moves), ``channel`` (the sealed
envelope), ``peers`` (the signed list of images that may hold the state), ``handoff`` (the
rules), ``ledger_seed`` (the bridge from a release that cannot export) and ``routes`` (the
operator endpoints on the attest service's provisioning port).
"""
