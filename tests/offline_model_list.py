"""Importing this keeps a suite off the network: a role's model question reads one public list, OpenRouter's, over
HTTPS (SYRD-1096), and here it is never fetched, as if it could not be read. A suite that wants a list supplies it."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import model_menu  # noqa: E402


def _not_fetched() -> str:
    raise OSError("tests fetch no public model list")


model_menu._public_openrouter_models = _not_fetched
