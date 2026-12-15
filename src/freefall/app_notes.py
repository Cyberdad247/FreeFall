"""Per-app notes: short instructions the user wants followed in one app only.

"In Mail, sign emails with 'Best, Sam'" reaches the model only while Mail is
the session's target app or the frontmost app the client reports, and never
in any other app. Notes are the user's own words, kept in one owner-only JSON
file in the data folder (~/.freefall/app-notes.json). They are capped so they
cannot crowd the prompt, and they never change the safety rules: the prompt
says so, and the gate, confirmations and modes do not read them at all.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

FILE_NAME = "app-notes.json"
MAX_APPS = 10
MAX_LINES = 5  # per app
MAX_CHARS = 200  # per line
MAX_APP_NAME = 256


class AppNotesError(ValueError):
    """A note or app name the store refuses, or a file it will not overwrite."""


def app_key(name: str) -> str:
    """How app names are compared: case, spaces and a trailing .app or .exe
    do not matter ("Mail", "mail.app"). Matching is exact otherwise, so notes
    for "Mail" never reach "Mailspring"."""
    key = name.strip().lower()
    for suffix in (".app", ".exe"):
        key = key.removesuffix(suffix)
    return key.strip()


def _check_app(name: str) -> str:
    if not isinstance(name, str) or not app_key(name):
        raise AppNotesError("app name is empty")
    name = name.strip()
    if len(name) > MAX_APP_NAME or not name.isprintable():
        raise AppNotesError(f"app name must be printable and at most {MAX_APP_NAME} characters")
    return name


def _check_line(line: str) -> str:
    if not isinstance(line, str) or not line.strip():
        raise AppNotesError("note is empty")
    line = line.strip()
    if not line.isprintable():
        raise AppNotesError("a note is one line of plain text")
    if len(line) > MAX_CHARS:
        raise AppNotesError(f"a note is at most {MAX_CHARS} characters")
    return line


class AppNotes:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()

    @classmethod
    def in_data_dir(cls, data_dir: str | Path) -> AppNotes:
        return cls(Path(data_dir).expanduser() / FILE_NAME)

    # ------------------------------------------------------------------ read
    def _read(self) -> dict[str, list[str]]:
        """The stored notes; raises AppNotesError when the file is unreadable."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise AppNotesError(f"cannot read {self.path}: {exc}") from exc
        apps = raw.get("apps") if isinstance(raw, dict) else None
        if not isinstance(apps, dict):
            raise AppNotesError(f"cannot read {self.path}: no apps table")
        # The file can be edited by hand: keep only what the caps allow.
        out: dict[str, list[str]] = {}
        for name, lines in apps.items():
            if len(out) >= MAX_APPS or not isinstance(lines, list):
                continue
            try:
                name = _check_app(name)
            except AppNotesError:
                continue
            kept = []
            for line in lines:
                try:
                    kept.append(_check_line(line))
                except AppNotesError:
                    continue
            if kept:
                out[name] = kept[:MAX_LINES]
        return out

    def all(self) -> dict[str, list[str]]:
        return self._read()

    def for_app(self, name: str | None) -> tuple[str, list[str]] | None:
        """(stored app name, its notes) for `name`, or None. Never raises: a
        broken file means no notes, not a failed task."""
        if not name or not app_key(name):
            return None
        try:
            notes = self._read()
        except AppNotesError:
            return None
        key = app_key(name)
        for app, lines in notes.items():
            if app_key(app) == key:
                return app, lines
        return None

    # ----------------------------------------------------------------- write
    def _write(self, notes: dict[str, list[str]]) -> None:
        if not notes:
            self.clear()
            return
        # Private like the rest of the data folder (tasks, control endpoint).
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "apps": notes}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def add(self, app: str, line: str) -> tuple[str, list[str]]:
        """Append one note for `app`; returns the app's stored name (as first
        added, so "mail.app" adds to "Mail") and its notes."""
        app, line = _check_app(app), _check_line(line)
        notes = self._read()
        stored = next((a for a in notes if app_key(a) == app_key(app)), None)
        if stored is None:
            if len(notes) >= MAX_APPS:
                raise AppNotesError(f"notes are kept for at most {MAX_APPS} apps; remove one first")
            stored, notes[app] = app, []
        if len(notes[stored]) >= MAX_LINES:
            raise AppNotesError(f"{stored} already has {MAX_LINES} notes; remove some first")
        notes[stored].append(line)
        self._write(notes)
        return stored, notes[stored]

    def remove(self, app: str) -> str | None:
        """Forget every note for `app`; returns its stored name, or None when
        it had none."""
        notes = self._read()
        stored = next((a for a in notes if app_key(a) == app_key(app)), None) if app_key(app) else None
        if stored is None:
            return None
        del notes[stored]
        self._write(notes)
        return stored

    def clear(self) -> None:
        """Delete the notes file (all apps)."""
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
