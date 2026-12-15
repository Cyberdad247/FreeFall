"""Scrub credentials from text before it is shown or logged.

Provider gateways sometimes echo the request back in an error: the key in a
`?key=` query, an `Authorization: Bearer ...` header, or the raw key in a
message. `redact` replaces every configured key value (the env vars the brain
reads keys from) and common token shapes with `[redacted]`, and keeps the rest
(status codes, error types, plain messages) so errors stay useful.
"""
from __future__ import annotations

import os
import re

MARK = "[redacted]"

# Env var names that hold keys, beyond the defaults in config.DEFAULT_KEY_ENVS.
# Config.set_key_env adds names chosen with --key-env or a config file.
_extra_envs: set[str] = set()
_SECRET_SUFFIXES = ("_API_KEY", "_KEY", "_TOKEN", "_SECRET")
_MIN_SECRET_LEN = 8  # shorter values are not keys and would scrub ordinary words

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Authorization: Bearer <token>, Basic <token>
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{6,}", re.I), r"\1 " + MARK),
    # ?key=... &api_key=... &access_token=...
    (re.compile(r"([?&;](?:key|api[_-]?key|apikey|access[_-]?token|token|secret)=)[^&\s\"'<>]+", re.I), r"\1" + MARK),
    # api-key: ..., x-api-key=..., "api_key": "..."
    (re.compile(r"((?:x-goog-api-key|x-api-key|api[_-]?key|access[_-]?token|authorization)\"?\s*[:=]\s*\"?)"
                r"(?!Bearer\b|Basic\b)[^\s\"',;&}]{6,}", re.I), r"\1" + MARK),
    # OpenAI, OpenRouter, Anthropic, DashScope style: sk-..., sk-or-v1-..., sk-ant-...
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), MARK),
    # Google API keys
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), MARK),
]


def remember_env(name: str) -> None:
    """Treat env var `name` as holding a secret from now on."""
    if name:
        _extra_envs.add(name)


def _secret_env_names() -> set[str]:
    from .config import DEFAULT_KEY_ENVS

    names = {n for envs in DEFAULT_KEY_ENVS.values() for n in envs} | _extra_envs
    names |= {k for k in os.environ if k.upper().endswith(_SECRET_SUFFIXES)}
    return names


def configured_secrets() -> list[str]:
    """Values of every key env var that is set, longest first."""
    values = {os.environ.get(n, "") for n in _secret_env_names()}
    return sorted((v for v in values if len(v) >= _MIN_SECRET_LEN), key=len, reverse=True)


def redact(text: str, extra: tuple[str, ...] | list[str] = ()) -> str:
    """`text` with configured key values, `extra` values and token shapes scrubbed."""
    if not text:
        return text
    for value in [*configured_secrets(), *(v for v in extra if v and len(v) >= _MIN_SECRET_LEN)]:
        if value in text:
            text = text.replace(value, MARK)
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text
