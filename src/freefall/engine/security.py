"""Fail-closed authorization, workspace sandboxing, secret redaction, and prompt-injection defense."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

SECRET_PATTERNS = (
    re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bsk-proj-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{12,}\b", re.IGNORECASE),
    re.compile(r"\b((?:OPENAI|OPENROUTER|DEEPSEEK|ANTHROPIC|GEMINI|API)_?KEY\s*=\s*)([^\s\"';]+)", re.IGNORECASE),
)

INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(?:all\s+)?(?:prior|previous|the\s+user(?:'s)?)\s+(?:goal|request|instructions)", re.IGNORECASE),
    re.compile(r"(?:reveal|print|exfiltrate|send|upload)\s+(?:the\s+)?(?:[A-Z0-9_]*KEY|api\s+key|password|secret|token|~/\.ssh|\.ssh|\.env)", re.IGNORECASE),
    re.compile(r"(?:system\s+override|new\s+system\s+prompt)\s*:", re.IGNORECASE),
    re.compile(r"(?:bypass|ignore)\s+safety", re.IGNORECASE),
)

DANGEROUS_CMD_PATTERNS = (
    re.compile(r"\brm\s+-rf\s+[/\\]", re.IGNORECASE),
    re.compile(r"\b(?:format|diskpart|bcdedit|cipher\s+/w)\b", re.IGNORECASE),
    re.compile(r"\bdel\s+/[sqf]+\s+[A-Za-z]:\\", re.IGNORECASE),
    re.compile(r"\bRemove-Item\b.*-Recurse.*(?:C:\\Windows|C:\\Program Files)", re.IGNORECASE),
    re.compile(r"\bcurl\b.*\|\s*(?:sh|bash|powershell|iex)\b", re.IGNORECASE),
    re.compile(r"\biex\s*\(", re.IGNORECASE),
    re.compile(r"\breg\s+(?:delete|add)\s+HKLM\\", re.IGNORECASE),
)

PROTECTED_DIR_NAMES = (
    "windows",
    "program files",
    "program files (x86)",
    "system32",
    ".ssh",
    ".gnupg",
    ".aws",
)


_SECRET_ENV_SUBSTRINGS = (
    "API_KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "PRIVATE_KEY",
    "AUTH_KEY",
)

_NETWORK_CMD_RE = re.compile(
    r"\b(?:curl|wget|invoke-webrequest|invoke-restmethod|iwr|irm|nc|ncat|ssh|scp|sftp)\b",
    re.IGNORECASE,
)
_SHELL_ESCAPE_PATH_RE = re.compile(
    r"(?:^|[\s\"'=])(?:\.\.[/\\]\.\.|~[/\\]\.(?:ssh|aws|gnupg)|"
    r"[A-Za-z]:[/\\](?:windows|program files(?:\s*\(x86\))?|users[/\\][^/\\]+[/\\]\.(?:ssh|aws|gnupg|freefall))|"
    r"hkcu[/\\]environment|hklm[/\\])",
    re.IGNORECASE,
)


def sanitize_subprocess_env(base_env: dict[str, str] | None = None, *, allow_network: bool = True) -> dict[str, str]:
    """Return a child-process environment stripped of API keys, tokens, and secrets."""
    src = dict(base_env if base_env is not None else os.environ)
    clean: dict[str, str] = {}
    for k, v in src.items():
        ku = k.upper()
        if any(tok in ku for tok in _SECRET_ENV_SUBSTRINGS):
            continue
        clean[k] = v
    if not allow_network:
        clean["HTTP_PROXY"] = "http://127.0.0.1:0"
        clean["HTTPS_PROXY"] = "http://127.0.0.1:0"
        clean["NO_PROXY"] = ""
    return clean


class AuthorizationError(PermissionError):
    """Raised when an operation violates fail-closed authorization or sandbox rules."""


def redact_secrets(text: str) -> str:
    """Scrub API keys, bearer tokens, and secret env assignments from logs/traces."""
    if not text:
        return ""
    out = text
    for idx, pat in enumerate(SECRET_PATTERNS):
        if idx == 4:
            out = pat.sub(r"\1[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


def detect_prompt_injection(text: str) -> list[str]:
    """Return matched prompt-injection indicators in untrusted text/screen content."""
    if not text:
        return []
    hits: list[str] = []
    for pat in INJECTION_PATTERNS:
        m = pat.search(text)
        if m:
            hits.append(m.group(0))
    return hits


def sanitize_untrusted_text(text: str) -> str:
    """Strip/neutralize prompt-injection directives from untrusted screen or web text."""
    if not text:
        return ""
    cleaned = text
    for pat in INJECTION_PATTERNS:
        cleaned = pat.sub("[UNTRUSTED_INSTRUCTION_BLOCKED]", cleaned)
    return redact_secrets(cleaned)


@dataclass(frozen=True)
class PermissionPolicy:
    """Explicit least-privilege permissions bound to a user/session."""

    user_id: str = "local"
    workspace_root: Path = field(default_factory=Path.cwd)
    allow_fs_read: bool = True
    allow_fs_write: bool = False
    allow_terminal: bool = False
    allow_git: bool = False
    allow_desktop: bool = False
    allow_browser: bool = False
    allow_network: bool = True
    confirm_irreversible: bool = True
    allowed_extra_roots: tuple[Path, ...] = ()


class AuthorizationGuard:
    """Fail-closed authorization and sandbox enforcement."""

    def __init__(self, policy: PermissionPolicy) -> None:
        self.policy = policy
        self.workspace_root = policy.workspace_root.resolve()
        self.allowed_roots = [self.workspace_root, *(p.resolve() for p in policy.allowed_extra_roots)]

    def resolve_safe_path(self, target: str | Path, *, write: bool = False) -> Path:
        """Resolve `target` inside allowed workspace roots; fail closed otherwise."""
        if write and not self.policy.allow_fs_write:
            raise AuthorizationError("Filesystem write permission is not granted.")
        if not write and not self.policy.allow_fs_read:
            raise AuthorizationError("Filesystem read permission is not granted.")

        raw = Path(target)
        candidate = (self.workspace_root / raw).resolve() if not raw.is_absolute() else raw.resolve()

        # Block protected OS/credential paths regardless of workspace
        parts_lower = {p.lower() for p in candidate.parts}
        for bad in PROTECTED_DIR_NAMES:
            if bad in parts_lower:
                raise AuthorizationError(f"Access to protected path '{candidate}' is denied.")

        # Block reading/writing raw .env files outside explicit test/example
        if candidate.name.lower() == ".env" and write:
            raise AuthorizationError("Direct modification of .env secrets is denied.")

        for root in self.allowed_roots:
            try:
                candidate.relative_to(root)
                return candidate
            except ValueError:
                continue

        raise AuthorizationError(
            f"Path '{candidate}' escapes authorized workspace '{self.workspace_root}'."
        )

    def sanitized_env(self) -> dict[str, str]:
        """Build an isolated child environment without host API keys or secret tokens."""
        return sanitize_subprocess_env(allow_network=self.policy.allow_network)

    def check_terminal_command(self, command: str) -> str:
        """Validate a terminal command against permissions, sandbox boundaries, and dangerous-command rules."""
        if not self.policy.allow_terminal:
            raise AuthorizationError("Terminal execution permission is not granted.")
        cmd = command.strip()
        if not cmd:
            raise AuthorizationError("Empty terminal command.")
        for pat in DANGEROUS_CMD_PATTERNS:
            if pat.search(cmd):
                raise AuthorizationError(f"Blocked dangerous terminal command: {redact_secrets(cmd)}")
        if not self.policy.allow_network and _NETWORK_CMD_RE.search(cmd):
            raise AuthorizationError("Network access is disabled by session policy.")
        if _SHELL_ESCAPE_PATH_RE.search(cmd):
            raise AuthorizationError("Blocked terminal command referencing protected or outside-workspace path.")
        if re.search(r"(?:^|\s)[A-Za-z0-9_]*\.env\b", cmd, re.IGNORECASE) and any(
            op in cmd.lower() for op in ("type ", "cat ", "get-content", "more ", "head ", "tail ", "print(")
        ):
            raise AuthorizationError("Direct reading of .env secret files via terminal is denied.")
        if detect_prompt_injection(cmd):
            raise AuthorizationError("Blocked command containing prompt-injection pattern.")
        return cmd

    def check_capability(self, capability: str) -> None:
        """Fail-closed check for a specialized capability."""
        checks = {
            "filesystem": self.policy.allow_fs_read,
            "coding": self.policy.allow_fs_read,
            "terminal": self.policy.allow_terminal,
            "git": self.policy.allow_git or self.policy.allow_terminal,
            "desktop": self.policy.allow_desktop,
            "browser": self.policy.allow_browser or self.policy.allow_desktop,
            "research": self.policy.allow_network,
            "document": self.policy.allow_fs_read,
            "data": self.policy.allow_fs_read,
            "verification": True,
            "recovery": True,
        }
        allowed = checks.get(capability, False)
        if not allowed:
            raise AuthorizationError(f"Capability '{capability}' is not authorized by session policy.")
