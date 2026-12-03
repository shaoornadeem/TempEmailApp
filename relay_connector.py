"""GhostMail Tray - Interactive Browser Session & CDP Relay Account Connector.

Launches an isolated Chromium/Edge browser window owned strictly by GhostMail
(`--user-data-dir=~/.ghostmail_tray/relay_browser_profile`), lets the user interactively
sign up, solve CAPTCHAs/verifications, and log into SimpleLogin, Addy.io, or DuckDuckGo,
and automatically captures the resulting API token/key over localhost CDP once authenticated.
Uses only Python stdlib (`socket`, `hashlib`, `base64`, `struct`, `subprocess`, `json`).
"""

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple
import requests

logger = logging.getLogger("GhostMail.RelayConnector")

RELAY_SIGNUP_URLS: Dict[str, str] = {
    "duckduckgo": "https://duckduckgo.com/email/choose-address",
    "simplelogin": "https://app.simplelogin.io/auth/login",
    "addy_io": "https://app.addy.io/register",
}


def find_chromium_browser() -> Optional[str]:
    """Locate Microsoft Edge or Google Chrome executable on Windows."""
    if sys.platform != "win32":
        for name in ("google-chrome", "chromium", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                return found
        return None

    candidates = [
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path

    for exe in ("msedge.exe", "chrome.exe"):
        found = shutil.which(exe)
        if found:
            return found
    return None


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class CDPWebSocket:
    """Minimal stdlib RFC 6455 WebSocket client for localhost Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, timeout: float = 5.0):
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._recv_buf = bytearray()
        self._cmd_id = 0
        self._lock = threading.Lock()
        self._events: List[Dict[str, Any]] = []

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(handshake)

        raw_hdr = bytearray()
        while b"\r\n\r\n" not in raw_hdr:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket closed during handshake.")
            raw_hdr.extend(chunk)
        sep = raw_hdr.index(b"\r\n\r\n") + 4
        hdr_text = raw_hdr[:sep].decode("latin-1", errors="replace")
        if " 101 " not in hdr_text.splitlines()[0]:
            raise ConnectionError(f"CDP WebSocket handshake rejected: {hdr_text.splitlines()[0]}")
        if sep < len(raw_hdr):
            self._recv_buf.extend(raw_hdr[sep:])

    def _read_exact(self, n: int) -> bytes:
        while len(self._recv_buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._recv_buf)))
            if not chunk:
                raise ConnectionError("CDP WebSocket closed unexpectedly.")
            self._recv_buf.extend(chunk)
        out = bytes(self._recv_buf[:n])
        del self._recv_buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self, timeout: Optional[float] = None) -> Optional[str]:
        if timeout is not None:
            self._sock.settimeout(timeout)
        fragments: List[bytes] = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length > 0 else b""
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                raise ConnectionError("CDP WebSocket closed by browser.")
            if opcode == 0x9:  # Ping -> Pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 5.0) -> Dict[str, Any]:
        with self._lock:
            self._cmd_id += 1
            cid = self._cmd_id
            req = json.dumps({"id": cid, "method": method, "params": params or {}})
            self._send_frame(0x1, req.encode("utf-8"))

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                rem = max(0.1, deadline - time.monotonic())
                raw = self._recv_message(timeout=rem)
                if raw is None:
                    continue
                msg = json.loads(raw)
                if msg.get("id") == cid:
                    if "error" in msg:
                        raise RuntimeError(f"CDP {method} error: {msg['error']}")
                    return msg.get("result") or {}
                self._events.append(msg)
            raise TimeoutError(f"Timed out waiting for CDP {method}")

    def drain_events(self, wait_s: float = 0.05) -> List[Dict[str, Any]]:
        with self._lock:
            prev_timeout = self._sock.gettimeout()
            self._sock.settimeout(wait_s)
            try:
                while True:
                    raw = self._recv_message(timeout=wait_s)
                    if raw is None:
                        break
                    self._events.append(json.loads(raw))
            except (socket.timeout, TimeoutError):
                pass
            except Exception:
                pass
            finally:
                try:
                    self._sock.settimeout(prev_timeout)
                except Exception:
                    pass
            events = list(self._events)
            self._events.clear()
            return events

    def eval_js(self, expression: str, await_promise: bool = True, timeout: float = 5.0) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            return None
        return (res.get("result") or {}).get("value")

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass


def extract_duckduckgo_otp_from_text(text: str) -> Optional[str]:
    """Extract DuckDuckGo's 4-word lowercase login passphrase from an email body."""
    if not text:
        return None
    # Match after explicit phrase or standalone 4-word lowercase passphrase
    m = re.search(
        r"(?:one-?time\s+passphrase|passphrase\s+is|login\s+code)[:\s\r\n]+([a-z]{3,14}(?:\s+[a-z]{3,14}){3})",
        text,
        re.IGNORECASE,
    )
    if m:
        return re.sub(r"\s+", " ", m.group(1).strip().lower())
    for line in text.splitlines():
        s = re.sub(r"\s+", " ", line.strip())
        if re.fullmatch(r"[a-z]{3,14}(?: [a-z]{3,14}){3}", s):
            return s
    return None


class RelayBrowserSession:
    """Interactive isolated browser window that detects post-login relay tokens/API keys."""

    def __init__(
        self,
        provider_id: str,
        start_url: str,
        validator_fn: Callable[[str, str], Tuple[bool, str]],
        on_status: Callable[[str], None],
        on_captured: Callable[[str, Dict[str, Any]], None],
        on_error: Callable[[str], None],
        on_hint: Optional[Callable[[Dict[str, Any]], None]] = None,
        profile_dir: Optional[str] = None,
    ):
        self.provider_id = provider_id
        self.start_url = start_url
        self.validator_fn = validator_fn
        self.on_status = on_status
        self.on_captured = on_captured
        self.on_error = on_error
        self.on_hint = on_hint
        self.profile_dir = profile_dir or os.path.expanduser(
            os.path.join("~", ".ghostmail_tray", "relay_browser_profile")
        )

        self._proc: Optional[subprocess.Popen] = None
        self._port: int = 0
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ws_by_target: Dict[str, CDPWebSocket] = {}
        self._seen_candidates: set = set()
        self._did_nav_addy_settings = False
        self._did_nav_sl_apikey = False
        self._did_try_sl_api_post = False
        self._did_try_addy_api_post = False
        self._detected_ddg_handle: Optional[str] = None

    def start(self) -> None:
        browser_exe = find_chromium_browser()
        if not browser_exe:
            raise RuntimeError("Microsoft Edge or Google Chrome was not found on this PC.")

        os.makedirs(self.profile_dir, exist_ok=True)
        self._port = _find_free_port()
        args = [
            browser_exe,
            f"--user-data-dir={self.profile_dir}",
            f"--remote-debugging-port={self._port}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1040,780",
            self.start_url,
        ]
        self._proc = subprocess.Popen(args)
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._watch_loop,
            name=f"GhostMail-BrowserWatch-{self.provider_id}",
            daemon=True,
        )
        self._thread.start()
        logger.info("Started RelayBrowserSession for %s on CDP port %s", self.provider_id, self._port)

    def stop(self, terminate_browser: bool = True) -> None:
        self._stop_event.set()
        for ws in list(self._ws_by_target.values()):
            ws.close()
        self._ws_by_target.clear()
        if terminate_browser and self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except Exception:
                pass

    def _finish_success(self, token: str, meta: Dict[str, Any]) -> None:
        self._stop_event.set()
        self.on_captured(token, meta)

    def _validate_and_accept(self, candidate: str, via: str, extra_meta: Optional[Dict[str, Any]] = None) -> bool:
        clean = (candidate or "").strip()
        if not clean or clean in self._seen_candidates:
            return False
        self._seen_candidates.add(clean)
        ok, msg = self.validator_fn(self.provider_id, clean)
        if ok:
            meta = {"linked_via": via, "status_msg": msg}
            if extra_meta:
                meta.update(extra_meta)
            self._finish_success(clean, meta)
            return True
        return False

    def _watch_loop(self) -> None:
        # Wait up to 8s for browser CDP HTTP endpoint to come up
        ready = False
        for _ in range(32):
            if self._stop_event.is_set():
                return
            try:
                r = requests.get(f"http://127.0.0.1:{self._port}/json/version", timeout=1.0)
                if r.status_code == 200:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.25)

        if not ready:
            self.on_error("Browser launched, but DevTools session did not respond. Close conflicting windows or paste token manually.")
            return

        self.on_status("Browser open — complete Sign Up / Log In in that window; GhostMail will capture the key automatically.")

        while not self._stop_event.is_set():
            if self._proc and self._proc.poll() is not None:
                if not self._stop_event.is_set():
                    self.on_error("Browser window was closed before account linking finished.")
                return

            try:
                resp = requests.get(f"http://127.0.0.1:{self._port}/json/list", timeout=1.5)
                targets = resp.json() if resp.status_code == 200 else []
            except Exception:
                time.sleep(0.6)
                continue

            page_targets = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
            for target in page_targets:
                tid = target["id"]
                url = str(target.get("url") or "")
                ws = self._ws_by_target.get(tid)
                if ws is None:
                    try:
                        ws = CDPWebSocket(target["webSocketDebuggerUrl"], timeout=4.0)
                        ws.call("Network.enable", {}, timeout=3.0)
                        ws.call("Runtime.enable", {}, timeout=3.0)
                        self._ws_by_target[tid] = ws
                    except Exception:
                        continue

                try:
                    if self._inspect_target(ws, url):
                        return
                except Exception as ex:
                    logger.debug("CDP inspect warning (%s): %s", url, ex)
                    ws.close()
                    self._ws_by_target.pop(tid, None)

            time.sleep(0.8)

    def _inspect_target(self, ws: CDPWebSocket, url: str) -> bool:
        events = ws.drain_events(wait_s=0.05)

        if self.provider_id == "simplelogin":
            return self._handle_simplelogin(ws, url, events)
        if self.provider_id == "addy_io":
            return self._handle_addy(ws, url, events)
        if self.provider_id == "duckduckgo":
            return self._handle_duckduckgo(ws, url, events)
        return False

    def _handle_simplelogin(self, ws: CDPWebSocket, url: str, events: List[Dict[str, Any]]) -> bool:
        # 1. Inspect network responses for api_key
        for ev in events:
            if ev.get("method") == "Network.responseReceived":
                r_url = ((ev.get("params") or {}).get("response") or {}).get("url", "")
                if "simplelogin.io/api/" in r_url:
                    req_id = (ev.get("params") or {}).get("requestId")
                    if req_id:
                        try:
                            body = ws.call("Network.getResponseBody", {"requestId": req_id}, timeout=2.0).get("body", "")
                            data = json.loads(body)
                            cand = data.get("api_key") or data.get("code")
                            if cand and self._validate_and_accept(str(cand), "browser_cdp", {"email": data.get("email", "")}):
                                return True
                        except Exception:
                            pass

        if not url.startswith("https://app.simplelogin.io"):
            return False

        # Once logged out of /auth/ pages into dashboard, try creating or capturing API key
        if "/auth/" not in url and "/onboarding" not in url:
            if not self._did_try_sl_api_post:
                self._did_try_sl_api_post = True
                self.on_status("Logged into SimpleLogin! Generating GhostMail API key automatically...")
                res = ws.eval_js(
                    """(async () => {
                        try {
                            const r = await fetch('/api/api_key', {
                                method: 'POST',
                                credentials: 'include',
                                headers: {'Content-Type': 'application/json'},
                                body: JSON.stringify({device: 'GhostMail Tray'})
                            });
                            return {status: r.status, text: await r.text()};
                        } catch (e) { return {error: String(e)}; }
                    })()"""
                )
                if isinstance(res, dict) and res.get("text"):
                    try:
                        parsed = json.loads(res["text"])
                        cand = parsed.get("api_key") or parsed.get("code")
                        if cand and self._validate_and_accept(str(cand), "browser_auto_api"):
                            return True
                    except Exception:
                        pass

            if "/dashboard/api_key" not in url and not self._did_nav_sl_apikey:
                self._did_nav_sl_apikey = True
                self.on_status("Navigating to SimpleLogin API Keys page — enter any name and click Create...")
                ws.call("Page.navigate", {"url": "https://app.simplelogin.io/dashboard/api_key"}, timeout=4.0)
                return False

            if "/dashboard/api_key" in url:
                dom_candidates = ws.eval_js(
                    """(() => {
                        const out = [];
                        document.querySelectorAll('code, pre, input, [data-clipboard-text]').forEach(el => {
                            const v = (el.getAttribute('data-clipboard-text') || el.value || el.innerText || '').trim();
                            if (/^[a-z0-9]{40,80}$/.test(v)) out.push(v);
                        });
                        return out;
                    })()""",
                    await_promise=False,
                )
                for cand in dom_candidates or []:
                    if self._validate_and_accept(str(cand), "browser_dom"):
                        return True
        return False

    def _handle_addy(self, ws: CDPWebSocket, url: str, events: List[Dict[str, Any]]) -> bool:
        for ev in events:
            if ev.get("method") == "Network.responseReceived":
                r_url = ((ev.get("params") or {}).get("response") or {}).get("url", "")
                if "app.addy.io/" in r_url and ("token" in r_url or "settings/api" in r_url or "api-tokens" in r_url):
                    req_id = (ev.get("params") or {}).get("requestId")
                    if req_id:
                        try:
                            body = ws.call("Network.getResponseBody", {"requestId": req_id}, timeout=2.0).get("body", "")
                            for m in re.findall(r'"(?:api_token|accessToken|plainTextToken|token)"\s*:\s*"([^"]{24,})"', body):
                                if self._validate_and_accept(m, "browser_cdp"):
                                    return True
                        except Exception:
                            pass

        if not url.startswith("https://app.addy.io"):
            return False

        auth_pages = ("/login", "/register", "/password", "/email/verify", "/two-factor")
        if any(p in url for p in auth_pages):
            return False

        # User is logged into app.addy.io! Navigate to /settings/api if not there yet
        if "/settings/api" not in url and not self._did_nav_addy_settings:
            self._did_nav_addy_settings = True
            self.on_status("Logged into Addy.io! Opening API settings to create & link token...")
            ws.call("Page.navigate", {"url": "https://app.addy.io/settings/api"}, timeout=4.0)
            return False

        if "/settings/api" in url:
            if not self._did_try_addy_api_post:
                self._did_try_addy_api_post = True
                # Attempt clean in-session POST using browser's XSRF-TOKEN cookie
                res = ws.eval_js(
                    """(async () => {
                        try {
                            const xsrfMatch = document.cookie.match(/XSRF-TOKEN=([^;]+)/);
                            const xsrf = xsrfMatch ? decodeURIComponent(xsrfMatch[1]) : '';
                            const csrfMeta = document.querySelector('meta[name="csrf-token"]');
                            const headers = {
                                'Content-Type': 'application/json',
                                'Accept': 'application/json',
                                'X-Requested-With': 'XMLHttpRequest'
                            };
                            if (xsrf) headers['X-XSRF-TOKEN'] = xsrf;
                            if (csrfMeta) headers['X-CSRF-TOKEN'] = csrfMeta.content;
                            for (const ep of ['/settings/api', '/api/v1/api-tokens']) {
                                const r = await fetch(ep, {
                                    method: 'POST',
                                    credentials: 'include',
                                    headers,
                                    body: JSON.stringify({name: 'GhostMail Tray', expiration: 'never'})
                                });
                                const txt = await r.text();
                                if (r.ok && txt.length > 20) return {ep, status: r.status, text: txt};
                            }
                            return null;
                        } catch (e) { return {error: String(e)}; }
                    })()"""
                )
                if isinstance(res, dict) and res.get("text"):
                    txt = str(res["text"])
                    for m in re.findall(r'"(?:api_token|accessToken|plainTextToken|token)"\s*:\s*"([^"]{24,})"', txt):
                        if self._validate_and_accept(m, "browser_auto_api"):
                            return True
                    # Sanctum tokens may also be returned directly or inside HTML modal
                    for m in re.findall(r"\b(\d+\|[A-Za-z0-9]{30,}|\beyJ[A-Za-z0-9_-]{30,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\b", txt):
                        if self._validate_and_accept(m, "browser_auto_api"):
                            return True

            # Watch DOM on /settings/api when user clicks Create New API Key
            dom_cands = ws.eval_js(
                """(() => {
                    const out = [];
                    document.querySelectorAll('code, pre, textarea, input[readonly], .swal2-html-container, [role="dialog"]').forEach(el => {
                        const v = (el.value || el.innerText || '').trim();
                        if (v.length >= 30 && v.length <= 1500) out.push(v);
                    });
                    return out;
                })()""",
                await_promise=False,
            )
            for block in dom_cands or []:
                for m in re.findall(r"\b(\d+\|[A-Za-z0-9]{30,}|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,})\b", str(block)):
                    if self._validate_and_accept(m, "browser_dom"):
                        return True
        return False

    def _handle_duckduckgo(self, ws: CDPWebSocket, url: str, events: List[Dict[str, Any]]) -> bool:
        # 1. Watch quack.duckduckgo.com network traffic (request Bearer headers or login token JSON)
        for ev in events:
            method = ev.get("method")
            params = ev.get("params") or {}
            if method == "Network.requestWillBeSent":
                req = params.get("request") or {}
                if "quack.duckduckgo.com" in str(req.get("url", "")):
                    hdrs = req.get("headers") or {}
                    auth = hdrs.get("Authorization") or hdrs.get("authorization") or ""
                    if auth.lower().startswith("bearer "):
                        tok = auth.split(" ", 1)[1].strip()
                        if self._validate_and_accept(tok, "browser_cdp_header"):
                            return True
            elif method == "Network.responseReceived":
                r_url = (params.get("response") or {}).get("url", "")
                if "quack.duckduckgo.com/api/auth/" in r_url:
                    req_id = params.get("requestId")
                    if req_id:
                        try:
                            body = ws.call("Network.getResponseBody", {"requestId": req_id}, timeout=2.0).get("body", "")
                            data = json.loads(body)
                            tok = data.get("token") or data.get("access_token")
                            if tok and self._validate_and_accept(str(tok), "browser_cdp"):
                                return True
                        except Exception:
                            pass

        # 2. Check page storage / visible @duck.com handle
        if "duckduckgo.com" in url:
            info = ws.eval_js(
                """(() => {
                    const out = {token: '', handle: ''};
                    try {
                        for (let i = 0; i < localStorage.length; i++) {
                            const k = localStorage.key(i);
                            const v = String(localStorage.getItem(k) || '');
                            if (v.includes('token') || k.includes('token') || k.includes('email')) {
                                out.ls = (out.ls || '') + ' ' + v;
                            }
                        }
                    } catch (e) {}
                    const txt = document.body ? document.body.innerText : '';
                    const m = txt.match(/\\b([a-z0-9._-]+@duck\\.com)\\b/i);
                    if (m) out.handle = m[1].toLowerCase();
                    return out;
                })()""",
                await_promise=False,
            )
            if isinstance(info, dict):
                ls_blob = str(info.get("ls") or "")
                for tok in re.findall(r'"token"\s*:\s*"([A-Za-z0-9._-]{20,})"', ls_blob):
                    if self._validate_and_accept(tok, "browser_storage"):
                        return True
                handle = str(info.get("handle") or "").strip().lower()
                if handle and handle != self._detected_ddg_handle:
                    self._detected_ddg_handle = handle
                    if self.on_hint:
                        try:
                            self.on_hint({"duck_handle": handle})
                        except Exception:
                            pass
                    self.on_status(
                        f"Detected @duck.com handle '{handle}'! Finish linking via the 4-word OTP panel in GhostMail."
                    )
        return False
