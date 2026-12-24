"""Optional native Rust (`vcam_core`) fast-path loader with deterministic pure-Python fallback."""

from __future__ import annotations

import os
from typing import Any

try:
    import vcam_core as _vcam_core
except ImportError:  # pragma: no cover - pure-Python fallback when extension is not built
    _vcam_core = None


def rust_enabled() -> bool:
    """Return True when the compiled Rust `vcam_core` extension is active and not disabled."""
    if _vcam_core is None:
        return False
    disable = os.environ.get("VCAM_DISABLE_RUST", "").strip().lower()
    return disable not in ("1", "true", "yes", "on")


def get_rust_core() -> Any | None:
    return _vcam_core if rust_enabled() else None
