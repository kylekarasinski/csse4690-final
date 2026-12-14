"""Compatibility import for the archived UDP MIM fallback.

The archived control.py sends loss as a percent (0 to 100); router.effects
wants a fraction, so decide() converts it. Jitter adds 0 to jitter_ms.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROUTER_DIR = str(Path(__file__).resolve().parents[2] / "chaos-router")
_ADDED_PATH = _ROUTER_DIR not in sys.path
if _ADDED_PATH:
    sys.path.insert(0, _ROUTER_DIR)

try:
    from router.effects import DEFAULTS, decide as _decide
finally:
    if _ADDED_PATH:
        sys.path.remove(_ROUTER_DIR)


def decide(settings):
    """Return a delay in seconds, or None to drop. settings["loss"] is a percent."""
    return _decide({**settings, "loss": settings["loss"] / 100})


__all__ = ["DEFAULTS", "decide"]
