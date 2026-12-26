"""A suite's own projects declared not commercial (SYRD-1092).

A project that records nothing counts as commercial for every new choice of a model, so a suite whose fixtures name
made-up models, or Chinese ones, on purpose declares that. The records are this run's own: root's are not read.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import tempfile
from pathlib import Path


_records: Path | None = None


def not_commercial(*slugs: str) -> None:
    """Declare each slug not commercial. Calls add up, for a suite that imports another's fixtures."""
    global _records
    from scripts.ticket_board import model_policy

    if _records is None:
        _records = Path(tempfile.mkdtemp(prefix="syrd1092-records."))
        atexit.register(shutil.rmtree, _records, ignore_errors=True)
    for slug in slugs:
        (_records / f"{slug}.json").write_text(json.dumps({"slug": slug, "commercial": {"value": False}}))
        (_records / f"{slug}.json").chmod(0o644)
    model_policy.REGISTRY_DIR = _records
    # Nor a local model served by this host (SYRD-1129).
    if hasattr(model_policy, "CLASSIFICATION_PATH"):
        model_policy.CLASSIFICATION_PATH = _records / "none" / "model-makers.json"
    model_policy.LOCAL_SERVICE_RECORD = _records / "none" / "local-model-service.json"
    model_policy.TRUSTED_OWNER_UIDS = frozenset({0, os.getuid()})


def no_records() -> None:
    """Root's records as a host that has none: for a guard-only suite (SYRD-808), which reads no host state."""
    not_commercial()
