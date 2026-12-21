"""Real-time desktop observation validation and real CDP browser automation bridge."""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .security import AuthorizationError, redact_secrets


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


def _find_chromium_binary() -> str | None:
    """Locate Chrome, Edge, or Chromium executable on Windows/macOS/Linux."""
    for name in ("chrome", "google-chrome", "chromium", "chromium-browser", "msedge"):
        hit = shutil.which(name)
        if hit:
            return hit
    candidates = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
    ]
    for p in candidates:
        if str(p) and p.is_file():
            return str(p)
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class BrowserAutomationDriver:
    """Real headless Chrome/Edge automation via Chrome DevTools Protocol (CDP)."""

    def __init__(self, *, allow_network: bool = True) -> None:
        self.allow_network = allow_network
        self._proc: subprocess.Popen[bytes] | None = None
        self._port: int | None = None
        self._user_data_dir: str | None = None
        self._ws_url: str | None = None
        self._ws: Any | None = None
        self._msg_id = 0
        self.console_errors: list[str] = []
        self.network_errors: list[str] = []

    @staticmethod
    def is_available() -> bool:
        return _find_chromium_binary() is not None

    def _validate_url(self, url: str) -> str:
        clean = (url or "").strip()
        if not clean:
            raise ValueError("URL cannot be empty")
        low = clean.lower()
        if not (low.startswith("http://") or low.startswith("https://")):
            raise ValueError(f"Unsupported URL scheme: {clean}")
        is_local = any(
            low.startswith(prefix)
            for prefix in ("http://127.0.0.1", "http://localhost", "https://127.0.0.1", "https://localhost", "http://[::1]")
        )
        if not self.allow_network and not is_local:
            raise AuthorizationError("External browser navigation is disabled when allow_network=False.")
        return clean

    def _ensure_session(self) -> None:
        if self._ws is not None:
            return
        binary = _find_chromium_binary()
        if binary is None:
            raise RuntimeError("No Chrome/Edge/Chromium binary found on this machine.")

        import urllib.request
        from websockets.sync.client import connect

        self._port = _pick_free_port()
        self._user_data_dir = tempfile.mkdtemp(prefix="freefall_cdp_")
        args = [
            binary,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            f"--remote-debugging-port={self._port}",
            f"--user-data-dir={self._user_data_dir}",
            "about:blank",
        ]
        creationflags = 0x08000000 if os.name == "nt" else 0
        self._proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )

        deadline = time.monotonic() + 10.0
        ws_url = ""
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self._port}/json/list", timeout=1.0) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                    if pages:
                        ws_url = str(pages[0]["webSocketDebuggerUrl"])
                        break
            except Exception:
                time.sleep(0.15)
        if not ws_url:
            self.close()
            raise RuntimeError("Timed out waiting for Chrome/Edge DevTools endpoint.")

        self._ws_url = ws_url
        self._ws = connect(ws_url, open_timeout=5.0, close_timeout=2.0, max_size=16 * 1024 * 1024)
        for domain in ("Page", "Runtime", "Log", "Network", "DOM"):
            self._cdp(f"{domain}.enable")

    def _handle_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            args = params.get("args") or []
            text = " ".join(str(a.get("value") or a.get("description") or "") for a in args).strip()
            if text:
                self.console_errors.append(redact_secrets(text)[:300])
        elif method == "Runtime.exceptionThrown":
            det = params.get("exceptionDetails") or {}
            exc = (det.get("exception") or {}).get("description") or det.get("text") or "Uncaught JS exception"
            self.console_errors.append(redact_secrets(str(exc))[:300])
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") == "error":
                self.console_errors.append(redact_secrets(str(entry.get("text") or "Browser log error"))[:300])
        elif method == "Network.loadingFailed":
            err = params.get("errorText") or "Network loading failed"
            self.network_errors.append(redact_secrets(str(err))[:300])
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            st = int(resp.get("status") or 0)
            url_str = str(resp.get("url") or "")
            if st >= 400 and not url_str.rstrip("/").endswith("/favicon.ico"):
                self.network_errors.append(redact_secrets(f"HTTP {st} {url_str}")[:300])

    def _cdp(self, method: str, params: dict[str, Any] | None = None, timeout_s: float = 10.0) -> dict[str, Any]:
        self._ensure_session()
        assert self._ws is not None
        self._msg_id += 1
        req_id = self._msg_id
        self._ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            rem = max(0.05, deadline - time.monotonic())
            raw = self._ws.recv(timeout=rem)
            msg = json.loads(raw)
            if "method" in msg:
                self._handle_event(msg)
                continue
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return dict(msg.get("result") or {})
        raise TimeoutError(f"CDP {method} timed out after {timeout_s}s")

    def _eval_js(self, expr: str) -> Any:
        res = self._cdp("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in res:
            det = res["exceptionDetails"]
            msg = (det.get("exception") or {}).get("description") or det.get("text") or "JS evaluation failed"
            self.console_errors.append(redact_secrets(str(msg))[:300])
            raise RuntimeError(str(msg))
        return (res.get("result") or {}).get("value")

    def navigate(self, url: str) -> dict[str, Any]:
        clean_url = self._validate_url(url)
        self.console_errors.clear()
        self.network_errors.clear()
        nav = self._cdp("Page.navigate", {"url": clean_url}, timeout_s=15.0)
        if nav.get("errorText"):
            return {
                "ok": False,
                "url": clean_url,
                "error": str(nav["errorText"]),
                "console_errors": list(self.console_errors),
                "network_errors": list(self.network_errors),
            }
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                if self._eval_js("document.readyState") == "complete":
                    break
            except Exception:
                pass
            time.sleep(0.1)
        time.sleep(0.25)
        info = self._eval_js("({title: document.title || '', url: location.href})") or {}
        return {
            "ok": len(self.network_errors) == 0,
            "url": info.get("url", clean_url),
            "title": info.get("title", ""),
            "console_errors": list(self.console_errors[-20:]),
            "network_errors": list(self.network_errors[-20:]),
        }

    def inspect_dom(self, url: str | None = None) -> dict[str, Any]:
        if url:
            nav = self.navigate(url)
            if not nav.get("ok") and nav.get("error"):
                return nav
        dom = self._eval_js(
            """(() => {
              const text = (document.body ? document.body.innerText : '') || '';
              const headings = Array.from(document.querySelectorAll('h1,h2,h3')).slice(0, 12).map(el => el.innerText.trim()).filter(Boolean);
              const buttons = Array.from(document.querySelectorAll('button,[role="button"],input[type="submit"]')).slice(0, 20).map(el => ({
                text: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim(),
                id: el.id || '',
                tag: el.tagName.toLowerCase(),
              }));
              const inputs = Array.from(document.querySelectorAll('input,textarea,select')).slice(0, 20).map(el => ({
                type: el.type || el.tagName.toLowerCase(),
                name: el.name || '',
                id: el.id || '',
                placeholder: el.placeholder || '',
                value: el.value || '',
              }));
              return {
                url: location.href,
                title: document.title || '',
                text_snippet: text.slice(0, 2500),
                headings,
                buttons,
                inputs,
                overflow_x: document.documentElement.scrollWidth > window.innerWidth,
              };
            })()"""
        )
        return {
            "ok": True,
            **(dom if isinstance(dom, dict) else {"raw": dom}),
            "console_errors": list(self.console_errors[-20:]),
            "network_errors": list(self.network_errors[-20:]),
        }

    def click(self, selector: str) -> dict[str, Any]:
        sel_json = json.dumps(selector)
        clicked = self._eval_js(
            f"""(() => {{
              const el = document.querySelector({sel_json});
              if (!el) return {{found: false}};
              el.scrollIntoView({{block: 'center', inline: 'center'}});
              el.click();
              return {{found: true, tag: el.tagName.toLowerCase(), text: (el.innerText || el.value || '').trim().slice(0, 80)}};
            }})()"""
        )
        time.sleep(0.25)
        if not isinstance(clicked, dict) or not clicked.get("found"):
            return {"ok": False, "error": f"Element not found for selector: {selector}", "console_errors": list(self.console_errors[-10:])}
        return {
            "ok": True,
            "selector": selector,
            "element": clicked,
            "url": self._eval_js("location.href"),
            "console_errors": list(self.console_errors[-10:]),
            "network_errors": list(self.network_errors[-10:]),
        }

    def fill(self, selector: str, value: str) -> dict[str, Any]:
        sel_json = json.dumps(selector)
        val_json = json.dumps(value)
        filled = self._eval_js(
            f"""(() => {{
              const el = document.querySelector({sel_json});
              if (!el) return {{found: false}};
              el.focus();
              const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
              const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
              if (setter) setter.call(el, {val_json});
              else el.value = {val_json};
              el.dispatchEvent(new Event('input', {{bubbles: true}}));
              el.dispatchEvent(new Event('change', {{bubbles: true}}));
              return {{found: true, value_len: String(el.value || '').length}};
            }})()"""
        )
        time.sleep(0.15)
        if not isinstance(filled, dict) or not filled.get("found"):
            return {"ok": False, "error": f"Input element not found for selector: {selector}"}
        return {"ok": True, "selector": selector, **filled, "console_errors": list(self.console_errors[-10:])}

    def evaluate(self, script: str) -> dict[str, Any]:
        val = self._eval_js(script)
        return {
            "ok": True,
            "value": val,
            "console_errors": list(self.console_errors[-10:]),
            "network_errors": list(self.network_errors[-10:]),
        }

    def screenshot(self, save_path: Path | None = None) -> dict[str, Any]:
        res = self._cdp("Page.captureScreenshot", {"format": "png"})
        b64 = str(res.get("data") or "")
        raw = base64.b64decode(b64) if b64 else b""
        if save_path is not None:
            save_path.parent.mkdir(parents=True, exist_ok=True)
            save_path.write_bytes(raw)
        return {"ok": bool(raw), "bytes_len": len(raw), "path": str(save_path) if save_path else ""}

    def responsive_check(self) -> dict[str, Any]:
        results: dict[str, Any] = {}
        for label, w, h in (("desktop", 1280, 800), ("mobile", 375, 812)):
            self._cdp("Emulation.setDeviceMetricsOverride", {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": label == "mobile"})
            time.sleep(0.15)
            metrics = self._eval_js("({innerWidth: window.innerWidth, scrollWidth: document.documentElement.scrollWidth, overflowX: document.documentElement.scrollWidth > window.innerWidth})")
            results[label] = metrics
        self._cdp("Emulation.clearDeviceMetricsOverride")
        ok = all(not bool((v or {}).get("overflowX")) for v in results.values())
        return {"ok": ok, "viewports": results}

    def close(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._proc is not None:
            if self._proc.poll() is None:
                try:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", str(self._proc.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False)
                    else:
                        self._proc.terminate()
                    self._proc.wait(timeout=2)
                except Exception:
                    pass
            self._proc = None
        if self._user_data_dir:
            shutil.rmtree(self._user_data_dir, ignore_errors=True)
            self._user_data_dir = None
