"""Capability-aware intelligent model router backed by real Freefall provider adapters."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from ..config import Config, split_spec
from ..providers import get_provider
from ..providers.base import Message
from .security import redact_secrets

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

_ENV_KEY_NAMES = (
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)


def hydrate_env_keys() -> None:
    """Populate missing provider API keys from Windows HKCU\\Environment into os.environ (never logs values)."""
    if sys.platform != "win32" or winreg is None:
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ) as key:
            for name in _ENV_KEY_NAMES:
                if os.environ.get(name):
                    continue
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                    if isinstance(val, str) and val.strip():
                        os.environ[name] = val.strip()
                except OSError:
                    continue
    except OSError:
        pass


@dataclass(frozen=True)
class ModelCandidate:
    spec: str
    vendor: str
    model: str
    capabilities: frozenset[str]
    tier: str  # fast | balanced | reasoning | coding | vision


DEFAULT_MODEL_CATALOG: tuple[ModelCandidate, ...] = (
    ModelCandidate(
        "openrouter:openai/gpt-4o",
        "openrouter",
        "openai/gpt-4o",
        frozenset({"intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis", "reasoning"}),
        "coding",
    ),
    ModelCandidate(
        "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free",
        "openrouter",
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        frozenset({"intent", "planning", "coding", "tool_calling", "verification", "diagnosis", "reasoning"}),
        "coding",
    ),
    ModelCandidate(
        "openrouter:google/gemma-4-31b-it:free",
        "openrouter",
        "google/gemma-4-31b-it:free",
        frozenset({"intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis", "reasoning"}),
        "coding",
    ),
    ModelCandidate(
        "openrouter:z-ai/glm-5.3:free",
        "openrouter",
        "z-ai/glm-5.3:free",
        frozenset({"intent", "planning", "coding", "tool_calling", "verification", "diagnosis", "reasoning"}),
        "coding",
    ),
    ModelCandidate(
        "openrouter:google/gemma-4-26b-a4b-it:free",
        "openrouter",
        "google/gemma-4-26b-a4b-it:free",
        frozenset({"intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis"}),
        "fast",
    ),
    ModelCandidate(
        "openrouter:nvidia/nemotron-3.5-super-vl:free",
        "openrouter",
        "nvidia/nemotron-3.5-super-vl:free",
        frozenset({"intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis"}),
        "fast",
    ),
    ModelCandidate(
        "openrouter:deepseek/deepseek-chat",
        "openrouter",
        "deepseek/deepseek-chat",
        frozenset({"planning", "coding", "tool_calling", "verification", "diagnosis", "reasoning"}),
        "coding",
    ),
    ModelCandidate(
        "openrouter:openai/gpt-4o-mini",
        "openrouter",
        "openai/gpt-4o-mini",
        frozenset({"intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis"}),
        "fast",
    ),
    ModelCandidate(
        "openrouter:google/gemini-3.1-flash-lite",
        "openrouter",
        "google/gemini-3.1-flash-lite",
        frozenset({"intent", "planning", "vision", "tool_calling", "verification"}),
        "fast",
    ),
    ModelCandidate(
        "openrouter:openrouter/free",
        "openrouter",
        "openrouter/free",
        frozenset({"intent", "planning", "coding", "tool_calling", "verification", "diagnosis"}),
        "fast",
    ),
    ModelCandidate(
        "openai:gpt-4o",
        "openai",
        "gpt-4o",
        frozenset({"intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis", "reasoning"}),
        "reasoning",
    ),
    ModelCandidate(
        "openai:gpt-4o-mini",
        "openai",
        "gpt-4o-mini",
        frozenset({"intent", "planning", "vision", "tool_calling", "verification"}),
        "fast",
    ),
    ModelCandidate(
        "deepseek:deepseek-chat",
        "deepseek",
        "deepseek-chat",
        frozenset({"intent", "planning", "coding", "tool_calling", "diagnosis", "reasoning"}),
        "coding",
    ),
    ModelCandidate(
        "anthropic:claude-sonnet-4-20250514",
        "anthropic",
        "claude-sonnet-4-20250514",
        frozenset({"intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis", "reasoning"}),
        "coding",
    ),
    ModelCandidate(
        "gemini:gemini-2.5-flash",
        "gemini",
        "gemini-2.5-flash",
        frozenset({"intent", "planning", "vision", "tool_calling", "realtime"}),
        "fast",
    ),
)


@dataclass
class ProviderHealth:
    failures: int = 0
    cooldown_until: float = 0.0
    last_error: str = ""


@dataclass
class ModelResponse:
    ok: bool
    spec: str
    text: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float = 0.0
    error: str = ""
    finish_reason: str = "stop"
    continuations: int = 0


_TRUNCATED_FINISH_REASONS = frozenset({"length", "max_tokens", "max_output_tokens"})


def _run_coro_sync(coro: Any) -> Any:
    """Execute an async coroutine safely whether or not an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    result_box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            result_box["value"] = asyncio.run(coro)
        except Exception as exc:
            result_box["error"] = exc

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join()
    if "error" in result_box:
        raise result_box["error"]
    return result_box.get("value")


MAX_MODEL_RESPONSE_BYTES = 262_144


def _repair_truncated_json(raw: str) -> dict[str, Any] | None:
    """Best-effort deterministic closing of truncated JSON objects (unclosed strings/brackets)."""
    s = (raw or "").strip()
    start = s.find("{")
    if start == -1:
        return None
    s = s[start:]
    stack: list[str] = []
    in_str = False
    esc = False
    for ch in s:
        if esc:
            esc = False
            continue
        if ch == "\\" and in_str:
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]") and stack and stack[-1] == ch:
            stack.pop()
    candidate = s
    if in_str:
        candidate += '"'
    candidate = re.sub(r",\s*$", "", candidate)
    candidate += "".join(reversed(stack))
    candidate = re.sub(r",(\s*[}\]])", r"\1", candidate)
    try:
        obj = json.loads(candidate)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Empty model response")
    if len(text.encode("utf-8", errors="replace")) > MAX_MODEL_RESPONSE_BYTES:
        raise ValueError(f"Model response exceeded {MAX_MODEL_RESPONSE_BYTES} byte limit")
    if text.startswith("```"):
        fenced = re.match(r"^```(?:json)?\s*\n?(.*?)\n?```\s*$", text, re.DOTALL | re.IGNORECASE)
        if fenced:
            text = fenced.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    candidate = text[start : end + 1] if (start != -1 and end > start) else text
    for attempt_str in (text, candidate, re.sub(r",(\s*[}\]])", r"\1", candidate)):
        try:
            obj = json.loads(attempt_str)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    repaired = _repair_truncated_json(text)
    if repaired is not None:
        return repaired
    raise ValueError("Response did not contain a valid JSON object")


def validate_agent_response_schema(obj: dict[str, Any]) -> dict[str, Any]:
    """Validate strict typed schema for autonomous agent JSON responses."""
    if not isinstance(obj, dict):
        raise ValueError("Agent response must be a JSON object")
    out = dict(obj)
    if "status" in out and out["status"] is not None:
        st = str(out["status"]).strip().lower()
        if st in ("complete", "completed", "done"):
            st = "continue"
        if st not in ("continue", "blocked"):
            raise ValueError(f"Invalid response status {st!r}; expected 'continue' or 'blocked'")
        out["status"] = st
    if "plan_steps" in out and out["plan_steps"] is not None:
        if not isinstance(out["plan_steps"], list):
            raise ValueError("'plan_steps' must be a list")
        for idx, step in enumerate(out["plan_steps"]):
            if not isinstance(step, dict):
                raise ValueError(f"plan_steps[{idx}] must be an object")
    if "tool_calls" in out and out["tool_calls"] is not None:
        if not isinstance(out["tool_calls"], list):
            raise ValueError("'tool_calls' must be a list")
        cleaned_calls: list[dict[str, Any]] = []
        for idx, tc in enumerate(out["tool_calls"]):
            if not isinstance(tc, dict):
                raise ValueError(f"tool_calls[{idx}] must be an object")
            tool_name = tc.get("tool")
            if not isinstance(tool_name, str) or not tool_name.strip():
                raise ValueError(f"tool_calls[{idx}].tool must be a non-empty string")
            args = tc.get("args", {})
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError as exc:
                    raise ValueError(f"tool_calls[{idx}].args JSON string invalid: {exc}") from exc
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise ValueError(f"tool_calls[{idx}].args must be an object")
            cleaned_calls.append({"tool": tool_name.strip(), "args": args})
        out["tool_calls"] = cleaned_calls
    return out


class ModelRouter:
    """Selects healthy, capability-matched models and invokes live provider adapters with automatic fallback."""

    def __init__(
        self,
        available_vendors: set[str] | None = None,
        cooldown_s: float = 60.0,
        config: Config | None = None,
        hydrate_env: bool = True,
        retry_backoff_s: float = 0.25,
    ) -> None:
        if hydrate_env and available_vendors is None:
            hydrate_env_keys()
        self.config = config or Config()
        self.available_vendors = available_vendors if available_vendors is not None else self._detect_configured_vendors()
        self.cooldown_s = cooldown_s
        self.retry_backoff_s = retry_backoff_s
        self._health: dict[str, ProviderHealth] = {}
        self._spec_health: dict[str, ProviderHealth] = {}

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

    def is_healthy(self, vendor_or_spec: str) -> bool:
        now = time.time()
        h_s = self._spec_health.get(vendor_or_spec)
        if h_s is not None and now < h_s.cooldown_until:
            return False
        vendor = vendor_or_spec.split(":", 1)[0]
        if vendor == "openrouter" and ":" in vendor_or_spec:
            is_free_model = vendor_or_spec.endswith(":free") or vendor_or_spec == "openrouter:openrouter/free"
            if not is_free_model:
                hp = self._health.get("openrouter_paid")
                if hp is not None and now < hp.cooldown_until:
                    return False
        h_v = self._health.get(vendor)
        if h_v is not None and now < h_v.cooldown_until:
            return False
        return True

    def record_failure(self, spec: str, error: str) -> None:
        vendor, _ = split_spec(spec)
        err_l = (error or "").lower()
        clean = redact_secrets(error)[:240]
        # 404/400 model mismatch disables only that exact spec
        if any(k in err_l for k in ("404", "400", "no provider serves", "no longer available")):
            hs = self._spec_health.setdefault(spec, ProviderHealth())
            hs.failures += 1
            hs.last_error = clean
            hs.cooldown_until = time.time() + 600.0
            return
        # 402 on a paid OpenRouter model demotes openrouter_paid while preserving zero-cost :free models
        is_402 = "402" in err_l or "insufficient balance" in err_l or "no credits" in err_l or "more credits" in err_l
        if is_402 and vendor == "openrouter" and not (spec.endswith(":free") or spec == "openrouter:openrouter/free"):
            hp = self._health.setdefault("openrouter_paid", ProviderHealth())
            hp.failures += 1
            hp.last_error = clean
            hp.cooldown_until = time.time() + 300.0
            return
        mult = 5.0 if is_402 else 1.0
        hv = self._health.setdefault(vendor, ProviderHealth())
        hv.failures += 1
        hv.last_error = clean
        hv.cooldown_until = time.time() + min(self.cooldown_s * mult * (2 ** min(hv.failures - 1, 3)), 600.0)

    def record_success(self, spec: str) -> None:
        vendor, _ = split_spec(spec)
        self._health[vendor] = ProviderHealth()
        self._spec_health[spec] = ProviderHealth()

    def select(
        self,
        workload: str,
        preferred_spec: str | None = None,
    ) -> list[ModelCandidate]:
        candidates = [
            c for c in DEFAULT_MODEL_CATALOG
            if c.vendor in self.available_vendors
            and workload in c.capabilities
            and self.is_healthy(c.spec)
        ]
        if preferred_spec and preferred_spec.lower() != "auto":
            v, m = split_spec(preferred_spec)
            if v in self.available_vendors and self.is_healthy(preferred_spec):
                custom = ModelCandidate(preferred_spec, v, m, frozenset({workload}), "custom")
                candidates = [custom] + [c for c in candidates if c.spec != preferred_spec]

        if workload == "intent":
            candidates.sort(key=lambda c: (0 if c.tier == "fast" else (1 if c.tier == "custom" else 2)))
        elif workload in ("coding", "diagnosis", "reasoning", "tool_calling"):
            candidates.sort(key=lambda c: (0 if c.tier in ("custom", "coding", "reasoning") else 1))
        elif workload == "planning":
            candidates.sort(key=lambda c: (0 if c.tier in ("custom", "coding", "reasoning") else 1))
        return candidates

    def check_capability(self, workload: str) -> tuple[bool, str]:
        cands = self.select(workload)
        if not cands:
            return False, f"No healthy configured provider supports capability '{workload}'."
        return True, f"Routed '{workload}' to {cands[0].spec}"

    def call_model(
        self,
        workload: str,
        messages: Sequence[Message | tuple[str, str] | dict[str, str]],
        *,
        max_tokens: int = 4096,
        preferred_spec: str | None = None,
        custom_caller: Callable[[ModelCandidate, list[Message], int], Any] | None = None,
        max_continuations: int = 4,
    ) -> ModelResponse:
        """Actually invoke a live configured AI provider with automatic fallback and truncation continuation."""
        cands = self.select(workload, preferred_spec=preferred_spec)
        if not cands:
            return ModelResponse(
                ok=False,
                spec="",
                error=f"No healthy configured AI provider available for '{workload}'. Configured vendors: {sorted(self.available_vendors)}",
            )

        msg_objs: list[Message] = []
        for m in messages:
            if isinstance(m, Message):
                msg_objs.append(m)
            elif isinstance(m, dict):
                msg_objs.append(Message(str(m.get("role", "user")), str(m.get("content", ""))))
            else:
                msg_objs.append(Message(str(m[0]), str(m[1])))

        errors: list[str] = []
        for cand in cands:
            t0 = time.perf_counter()
            eff_tokens = max_tokens
            cur_msgs = list(msg_objs)
            stitched = ""
            total_in: int | None = None
            total_out: int | None = None
            last_fr = "stop"
            cont_count = 0
            failed_cand = False

            for cont in range(max_continuations + 1):
                chunk_text = ""
                fr = "stop"
                in_tok: int | None = None
                out_tok: int | None = None
                for _budget_retry in range(3):
                    try:
                        if custom_caller is not None:
                            raw_ret = custom_caller(cand, cur_msgs, eff_tokens)
                            if isinstance(raw_ret, dict):
                                chunk_text = str(raw_ret.get("text") or "")
                                fr = str(raw_ret.get("finish_reason") or "stop")
                            else:
                                chunk_text = str(raw_ret or "")
                                fr = "stop"
                        else:
                            provider = get_provider(cand.spec, self.config)

                            async def _consume() -> tuple[str, int | None, int | None, str]:
                                from ..providers._http import aclose_all
                                buf: list[str] = []
                                try:
                                    async for chunk in provider.stream(cur_msgs, max_tokens=eff_tokens):
                                        buf.append(str(chunk))
                                    t = getattr(provider, "timing", None)
                                    return (
                                        "".join(buf),
                                        getattr(t, "input_tokens", None),
                                        getattr(t, "output_tokens", None),
                                        str(getattr(t, "finish_reason", None) or "stop"),
                                    )
                                finally:
                                    try:
                                        await aclose_all()
                                    except Exception:
                                        pass

                            chunk_text, in_tok, out_tok, fr = _run_coro_sync(_consume())

                        if not (chunk_text or "").strip():
                            raise RuntimeError(f"Empty response from {cand.spec}")
                        break
                    except Exception as exc:
                        clean_err = redact_secrets(str(exc))
                        m_aff = re.search(r"can only afford (\d+)", clean_err, re.IGNORECASE)
                        if m_aff and _budget_retry == 0:
                            afford = int(m_aff.group(1))
                            if afford >= 400 and afford < eff_tokens:
                                eff_tokens = afford - 32
                                continue
                        err_l = clean_err.lower()
                        is_transient = any(
                            tok in err_l
                            for tok in ("429", "502", "503", "504", "timeout", "timed out", "connection", "econnreset", "temporarily unavailable")
                        )
                        if is_transient and _budget_retry < 2 and self.retry_backoff_s > 0 and custom_caller is None:
                            time.sleep(self.retry_backoff_s * (2 ** _budget_retry))
                            continue
                        self.record_failure(cand.spec, clean_err)
                        errors.append(f"{cand.spec}: {clean_err[:160]}")
                        failed_cand = True
                        break

                if failed_cand:
                    break

                stitched += chunk_text
                if in_tok is not None:
                    total_in = (total_in or 0) + in_tok
                if out_tok is not None:
                    total_out = (total_out or 0) + out_tok
                last_fr = fr or "stop"

                if last_fr.lower() in _TRUNCATED_FINISH_REASONS and cont < max_continuations:
                    cont_count += 1
                    cur_msgs = list(msg_objs) + [
                        Message("assistant", stitched),
                        Message(
                            "user",
                            "Your previous output was truncated (finish_reason=length). Continue EXACTLY from the next character with zero preamble and zero repetition.",
                        ),
                    ]
                    continue
                break

            if failed_cand:
                continue

            self.record_success(cand.spec)
            return ModelResponse(
                ok=True,
                spec=cand.spec,
                text=stitched,
                input_tokens=total_in,
                output_tokens=total_out,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                finish_reason=last_fr,
                continuations=cont_count,
            )

        return ModelResponse(
            ok=False,
            spec=cands[-1].spec,
            error="All AI providers failed: " + " | ".join(errors),
        )

    def call_json(
        self,
        workload: str,
        messages: Sequence[Message | tuple[str, str] | dict[str, str]],
        *,
        max_tokens: int = 4096,
        preferred_spec: str | None = None,
        custom_caller: Callable[[ModelCandidate, list[Message], int], Any] | None = None,
    ) -> tuple[bool, dict[str, Any], ModelResponse]:
        """Invoke a live AI provider and parse a validated JSON object response."""
        resp = self.call_model(
            workload,
            messages,
            max_tokens=max_tokens,
            preferred_spec=preferred_spec,
            custom_caller=custom_caller,
        )
        if not resp.ok:
            return False, {}, resp
        try:
            return True, validate_agent_response_schema(_extract_json_object(resp.text)), resp
        except ValueError as first_err:
            # Plain-text conversational reply (no JSON object, e.g. premature "I'm done"): let runner inject continue nudge
            if "{" not in resp.text and "}" not in resp.text:
                return True, {"_plain_text_reply": resp.text, "thought": resp.text, "tool_calls": []}, resp
            repair_msgs = list(messages) + [
                Message("assistant", resp.text[:1500]),
                Message("user", f"Your response failed schema/JSON validation ({first_err}). Reply ONLY with a valid JSON object matching the schema, no markdown prose."),
            ]
            resp2 = self.call_model(
                workload,
                repair_msgs,
                max_tokens=max_tokens,
                preferred_spec=resp.spec or preferred_spec,
                custom_caller=custom_caller,
            )
            if not resp2.ok:
                return False, {}, resp2
            try:
                return True, validate_agent_response_schema(_extract_json_object(resp2.text)), resp2
            except ValueError as second_err:
                if "{" not in resp2.text and "}" not in resp2.text:
                    return True, {"_plain_text_reply": resp2.text, "thought": resp2.text, "tool_calls": []}, resp2
                if resp.spec and custom_caller is None:
                    self._spec_health[resp.spec] = ProviderHealth(failures=1, cooldown_until=time.time() + 120.0, last_error="malformed_json")
                    resp3 = self.call_model(
                        workload,
                        messages,
                        max_tokens=max_tokens,
                        preferred_spec=None,
                        custom_caller=custom_caller,
                    )
                    if resp3.ok:
                        try:
                            return True, validate_agent_response_schema(_extract_json_object(resp3.text)), resp3
                        except ValueError:
                            pass
                resp2.ok = False
                resp2.error = f"Malformed JSON from {resp2.spec}: {second_err}"
                return False, {}, resp2

    def invoke_structured(
        self,
        workload: str,
        prompt: str,
        caller: Callable[[ModelCandidate, str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Backward-compatible wrapper; calls real provider if caller is omitted."""
        if caller is not None:
            cands = self.select(workload)
            if not cands:
                return {"ok": False, "error": f"No configured model available for workload '{workload}'."}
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

        resp = self.call_model(workload, [Message("user", prompt)])
        if not resp.ok:
            return {"ok": False, "error": resp.error}
        return {"ok": True, "selected_model": resp.spec, "text": resp.text, "latency_ms": resp.latency_ms}
