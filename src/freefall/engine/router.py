"""Capability-aware intelligent model router across configured providers."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..config import Config, split_spec


@dataclass(frozen=True)
class ModelCandidate:
    spec: str
    vendor: str
    model: str
    capabilities: frozenset[str]
    tier: str  # fast | balanced | reasoning | coding | vision


DEFAULT_MODEL_CATALOG: tuple[ModelCandidate, ...] = (
    ModelCandidate("openai:gpt-5.4", "openai", "gpt-5.4", frozenset({"intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis"}), "reasoning"),
    ModelCandidate("openai:gpt-4o-mini", "openai", "gpt-4o-mini", frozenset({"intent", "planning", "vision", "tool_calling", "verification"}), "fast"),
    ModelCandidate("deepseek:deepseek-reasoner", "deepseek", "deepseek-reasoner", frozenset({"planning", "coding", "verification", "diagnosis"}), "reasoning"),
    ModelCandidate("deepseek:deepseek-chat", "deepseek", "deepseek-chat", frozenset({"intent", "planning", "coding", "tool_calling", "diagnosis"}), "coding"),
    ModelCandidate("openrouter:anthropic/claude-sonnet-4", "openrouter", "anthropic/claude-sonnet-4", frozenset({"intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis"}), "coding"),
    ModelCandidate("openrouter:openai/gpt-4o-mini", "openrouter", "openai/gpt-4o-mini", frozenset({"intent", "planning", "vision", "tool_calling", "verification"}), "fast"),
    ModelCandidate("anthropic:claude-sonnet-4-20250514", "anthropic", "claude-sonnet-4-20250514", frozenset({"intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis"}), "coding"),
    ModelCandidate("gemini:gemini-2.5-flash", "gemini", "gemini-2.5-flash", frozenset({"intent", "planning", "vision", "tool_calling", "realtime"}), "fast"),
)


@dataclass
class ProviderHealth:
    failures: int = 0
    cooldown_until: float = 0.0
    last_error: str = ""


class ModelRouter:
    """Selects healthy, capability-matched models for each workload with fallback & cost controls."""

    def __init__(
        self,
        available_vendors: set[str] | None = None,
        cooldown_s: float = 60.0,
    ) -> None:
        self.available_vendors = available_vendors if available_vendors is not None else self._detect_configured_vendors()
        self.cooldown_s = cooldown_s
        self._health: dict[str, ProviderHealth] = {}

    @staticmethod
    def _detect_configured_vendors() -> set[str]:
        vendors: set[str] = set()
        if os.environ.get("OPENROUTER_API_KEY"):
            vendors.add("openrouter")
        if os.environ.get("OPENAI_API_KEY"):
            vendors.add("openai")
        if os.environ.get("DEEPSEEK_API_KEY"):
            vendors.add("deepseek")
        if os.environ.get("ANTHROPIC_API_KEY"):
            vendors.add("anthropic")
        if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
            vendors.add("gemini")
        return vendors

    def is_healthy(self, vendor: str) -> bool:
        h = self._health.get(vendor)
        if h is None:
            return True
        return time.time() >= h.cooldown_until

    def record_failure(self, spec: str, error: str) -> None:
        vendor, _ = split_spec(spec)
        h = self._health.setdefault(vendor, ProviderHealth())
        h.failures += 1
        h.last_error = error[:200]
        h.cooldown_until = time.time() + min(self.cooldown_s * (2 ** min(h.failures - 1, 3)), 300.0)

    def record_success(self, spec: str) -> None:
        vendor, _ = split_spec(spec)
        self._health[vendor] = ProviderHealth()

    def select(
        self,
        workload: str,
        preferred_spec: str | None = None,
    ) -> list[ModelCandidate]:
        """Return ordered candidate models supporting `workload` from healthy configured vendors."""
        candidates = [
            c for c in DEFAULT_MODEL_CATALOG
            if c.vendor in self.available_vendors
            and workload in c.capabilities
            and self.is_healthy(c.vendor)
        ]
        if preferred_spec and preferred_spec != "auto":
            v, m = split_spec(preferred_spec)
            if v in self.available_vendors and self.is_healthy(v):
                custom = ModelCandidate(preferred_spec, v, m, frozenset({workload}), "custom")
                candidates = [custom] + [c for c in candidates if c.spec != preferred_spec]

        # Prioritize fast models for intent, coding/reasoning for coding/planning/diagnosis
        if workload == "intent":
            candidates.sort(key=lambda c: (0 if c.tier == "fast" else 1))
        elif workload in ("coding", "diagnosis"):
            candidates.sort(key=lambda c: (0 if c.tier in ("coding", "reasoning") else 1))
        elif workload == "planning":
            candidates.sort(key=lambda c: (0 if c.tier == "reasoning" else 1))
        return candidates

    def check_capability(self, workload: str) -> tuple[bool, str]:
        cands = self.select(workload)
        if not cands:
            return False, f"No healthy configured provider supports capability '{workload}'."
        return True, f"Routed '{workload}' to {cands[0].spec}"

    def invoke_structured(
        self,
        workload: str,
        prompt: str,
        caller: Callable[[ModelCandidate, str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Invoke the best healthy model with automatic fallback if caller is provided."""
        cands = self.select(workload)
        if not cands:
            return {"ok": False, "error": f"No configured model available for workload '{workload}'."}
        if caller is None:
            return {"ok": True, "selected_model": cands[0].spec, "tier": cands[0].tier}

        last_err = ""
        for cand in cands:
            try:
                res = caller(cand, prompt)
                self.record_success(cand.spec)
                return {"ok": True, "selected_model": cand.spec, "result": res}
            except Exception as exc:
                last_err = str(exc)
                self.record_failure(cand.spec, last_err)
        return {"ok": False, "error": f"All candidates failed for '{workload}': {last_err}"}
