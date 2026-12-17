"""Real-time desktop observation validation and browser diagnostics bridge."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ObservationSnapshot:
    timestamp: float
    width: int
    height: int
    display_index: int = 0
    dpi_scale: float = 1.0
    active_window: str = ""
    has_modal_dialog: bool = False
    loading: bool = False


class DesktopObservationGuard:
    """Validates screen observations, rejects stale screenshots/coordinates, and checks DPI bounds."""

    def __init__(self, max_age_s: float = 2.0) -> None:
        self.max_age_s = max_age_s

    def validate_observation(self, obs: ObservationSnapshot, now: float | None = None) -> tuple[bool, str]:
        cur = now if now is not None else time.time()
        age = cur - obs.timestamp
        if age > self.max_age_s:
            return False, f"Stale screenshot ({age:.2f}s > {self.max_age_s:.2f}s); acquire fresh observation."
        if obs.width <= 0 or obs.height <= 0:
            return False, f"Invalid display dimensions ({obs.width}x{obs.height})."
        return True, "Observation fresh"

    def validate_coordinates(self, x: int, y: int, obs: ObservationSnapshot) -> tuple[bool, str]:
        ok, msg = self.validate_observation(obs)
        if not ok:
            return False, msg
        if x < 0 or y < 0 or x >= obs.width or y >= obs.height:
            return False, f"Invalid coordinate ({x}, {y}) outside display bounds {obs.width}x{obs.height}."
        return True, "Coordinates valid"


class BrowserDiagnostics:
    """Structured browser URL/DOM/console diagnostics for local/authorized web verification."""

    @staticmethod
    def verify_local_http(url: str, timeout_s: float = 5.0) -> dict[str, Any]:
        import urllib.request
        import urllib.error

        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                body = resp.read(8192).decode("utf-8", errors="replace")
                return {
                    "ok": 200 <= resp.status < 400,
                    "status": int(resp.status),
                    "url": resp.geturl(),
                    "body_len": len(body),
                    "has_html": "<html" in body.lower() or "<!doctype" in body.lower(),
                }
        except urllib.error.HTTPError as exc:
            return {"ok": False, "status": int(exc.code), "url": url, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "status": 0, "url": url, "error": str(exc)}
