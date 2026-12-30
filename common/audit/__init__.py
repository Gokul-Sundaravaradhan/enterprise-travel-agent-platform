"""Security audit trail: who acted, under whose authority, what happened, and when.

Design: docs/06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md. Task: docs/subprojects/sp00_platform_and_dx/TASK-0.7_*.md.

This package is deliberately separate from operational telemetry (logs, traces): it is lossless for state-changing
actions, append-only, tamper-evident, and kept far longer. Modules arrive in batches:

- Batch 1 (this): ``constants``, ``errors``, ``canonical``, ``redact``, ``models``, ``tables``, ``partitions``,
  ``migrate`` and the ``migrations`` folder.
- Batch 2: the write path (``context``, ``emitter``, ``chain``, ``seal``, ``spool``).
- Batch 3: integrity and archive (``keys``, ``sign``, ``verify``, ``export``, ``archive``, ``queries``).
"""
