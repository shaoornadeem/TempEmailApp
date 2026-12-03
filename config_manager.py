"""GhostMail Tray - Configuration & State Manager.

Handles local persistence in ~/.ghostmail_tray/config.json and
Windows Startup Registry configuration (HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run).
Supports multi-inbox profiles (Personal, Work, Disposable), IMAP catch-all/+alias accounts,
Cloudflare Worker endpoints, and per-profile inbox history.
"""

import os
import sys
import copy
import json
import uuid
import time
import logging
import threading
import winreg
from typing import Any, Dict, List, Optional

logger = logging.getLogger("GhostMail.Config")

DEFAULT_CONFIG: Dict[str, Any] = {
    "hotkey_paste": "alt+e",
    "hotkey_burn_paste": "alt+shift+e",
    "screen_awareness_enabled": True,
    "auto_copy_otp": True,
    "poll_all_profiles": True,
    "rotation_mode": "auto",  # 'auto' (Universal Safe if configured), 'universal', or 'disposable'
    "start_with_windows": False,
    "hide_terminal_on_start": False,
    "active_account": None,   # Legacy v1 field kept in sync with active profile
    "active_profile_id": None,
    "profiles": [],           # Saved Personal / Work / Disposable inbox profiles
    "imap_accounts": [],      # IMAP accounts for dot/plus aliases & custom-domain catch-all
    "cloudflare_workers": [], # Cloudflare Email Worker JSON endpoints
    "provider_keys": {},      # API keys (tempmail_lol, duckduckgo, simplelogin, addy_io)
    "provider_accounts": {},  # Connected relay account metadata (email/handle, linked_via, linked_at)
    "used_aliases": [],       # Recently rotated aliases so Universal rotation stays unique
    "inbox_messages": [],     # Persistent inbox feed (up to 100 messages across profiles)
    "history": [],            # Last 10 received messages (legacy compatibility)
}

RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
REG_APP_NAME = "GhostMailTray"


class ConfigManager:
    """Thread-safe configuration and persistence manager for GhostMail Tray."""

    def __init__(self, config_dir: Optional[str] = None):
        if config_dir is None:
            self.config_dir = os.path.expanduser(os.path.join("~", ".ghostmail_tray"))
        else:
            self.config_dir = os.path.abspath(config_dir)

        os.makedirs(self.config_dir, exist_ok=True)
        self.config_path = os.path.join(self.config_dir, "config.json")
        self._lock = threading.RLock()
        self._data: Dict[str, Any] = {}
        self._load()

    def _load(self) -> None:
        """Load configuration from disk or initialize with default values."""
        with self._lock:
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                        if isinstance(loaded, dict):
                            self._data = {**copy.deepcopy(DEFAULT_CONFIG), **loaded}
                        else:
                            self._data = copy.deepcopy(DEFAULT_CONFIG)
                except Exception as ex:
                    logger.warning("Failed to parse config file (%s), resetting to defaults: %s", self.config_path, ex)
                    self._data = copy.deepcopy(DEFAULT_CONFIG)
            else:
                self._data = copy.deepcopy(DEFAULT_CONFIG)
                self._save_locked()

            self._migrate_v1_state_locked()

    def _migrate_v1_state_locked(self) -> None:
        """Migrate legacy single active_account and history into v2 profiles/inbox_messages."""
        changed = False
        profiles = self._data.get("profiles")
        if not isinstance(profiles, list):
            profiles = []
            self._data["profiles"] = profiles
            changed = True

        legacy_acc = self._data.get("active_account")
        if legacy_acc and isinstance(legacy_acc, dict) and not profiles:
            addr = legacy_acc.get("address", "")
            if "@" in addr:
                username, domain = addr.split("@", 1)
                pid = legacy_acc.get("id") or f"prof_{uuid.uuid4().hex[:10]}"
                profile = {
                    "id": pid,
                    "label": legacy_acc.get("label") or "Disposable",
                    "category": legacy_acc.get("category") or "disposable",
                    "address": addr,
                    "username": username,
                    "domain": domain,
                    "provider": legacy_acc.get("provider") or "mail_tm",
                    "persistent": bool(legacy_acc.get("persistent", False)),
                    "created_at": legacy_acc.get("created_at") or time.time(),
                    "credentials": {
                        "account_id": legacy_acc.get("account_id"),
                        "password": legacy_acc.get("password"),
                        "jwt_token": legacy_acc.get("jwt_token"),
                    },
                }
                profiles.append(profile)
                self._data["active_profile_id"] = pid
                changed = True

        inbox_msgs = self._data.get("inbox_messages")
        if not isinstance(inbox_msgs, list):
            inbox_msgs = []
            self._data["inbox_messages"] = inbox_msgs
            changed = True

        legacy_history = self._data.get("history") or []
        if legacy_history and not inbox_msgs:
            self._data["inbox_messages"] = copy.deepcopy(legacy_history[:100])
            changed = True

        if changed:
            self._save_locked()

    def _save_locked(self) -> None:
        """Internal save assuming lock is acquired."""
        temp_path = self.config_path + ".tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2, ensure_ascii=False)
            if os.path.exists(self.config_path):
                os.replace(temp_path, self.config_path)
            else:
                os.rename(temp_path, self.config_path)
        except Exception as ex:
            logger.error("Failed to write config file to %s: %s", self.config_path, ex)
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def get(self, key: str, default: Any = None) -> Any:
        """Retrieve a configuration value."""
        with self._lock:
            return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """Set and immediately persist a configuration value."""
        with self._lock:
            self._data[key] = value
            self._save_locked()

    def update(self, mapping: Dict[str, Any]) -> None:
        """Update multiple configuration keys at once."""
        with self._lock:
            self._data.update(mapping)
            self._save_locked()

    # --- Legacy Single-Account Helpers (kept synced) ---

    def get_active_account(self) -> Optional[Dict[str, Any]]:
        """Get the active disposable email session (legacy compatible)."""
        with self._lock:
            active_prof = self.get_active_profile()
            if active_prof:
                return self._profile_to_legacy_account(active_prof)
            return self._data.get("active_account")

    @staticmethod
    def _profile_to_legacy_account(profile: Dict[str, Any]) -> Dict[str, Any]:
        creds = profile.get("credentials") or {}
        return {
            "id": profile.get("id"),
            "label": profile.get("label"),
            "category": profile.get("category"),
            "provider": profile.get("provider"),
            "address": profile.get("address"),
            "password": creds.get("password"),
            "account_id": creds.get("account_id"),
            "jwt_token": creds.get("jwt_token"),
            "persistent": profile.get("persistent", False),
            "created_at": profile.get("created_at"),
        }

    def set_active_account(self, account: Dict[str, Any]) -> None:
        """Set the active email session and sync it into profiles."""
        with self._lock:
            self._data["active_account"] = copy.deepcopy(account)
            if account and "@" in str(account.get("address", "")):
                addr = account["address"]
                username, domain = addr.split("@", 1)
                pid = account.get("id") or self._data.get("active_profile_id") or f"prof_{uuid.uuid4().hex[:10]}"
                existing = self._find_profile_locked(pid)
                if existing is None:
                    existing = {
                        "id": pid,
                        "label": account.get("label") or "Disposable",
                        "category": account.get("category") or "disposable",
                        "address": addr,
                        "username": username,
                        "domain": domain,
                        "provider": account.get("provider") or "mail_tm",
                        "persistent": bool(account.get("persistent", False)),
                        "created_at": account.get("created_at") or time.time(),
                        "credentials": {},
                    }
                    self._data.setdefault("profiles", []).append(existing)
                else:
                    existing["address"] = addr
                    existing["username"] = username
                    existing["domain"] = domain
                creds = existing.setdefault("credentials", {})
                for key in ("account_id", "password", "jwt_token", "sid_token", "email_user", "mailbox"):
                    if key in account and account[key] is not None:
                        creds[key] = account[key]
                self._data["active_profile_id"] = existing["id"]
            self._save_locked()

    def clear_active_account(self) -> None:
        """Clear the active disposable email session."""
        with self._lock:
            self._data["active_account"] = None
            self._data["active_profile_id"] = None
            self._save_locked()

    # --- Multi-Inbox Profile Management ---

    def _find_profile_locked(self, profile_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not profile_id:
            return None
        for prof in self._data.get("profiles", []):
            if prof.get("id") == profile_id:
                return prof
        return None

    def get_profiles(self) -> List[Dict[str, Any]]:
        """Return copies of all saved inbox profiles."""
        with self._lock:
            return copy.deepcopy(self._data.get("profiles", []))

    def get_profile(self, profile_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """Return a copy of a specific profile by ID."""
        with self._lock:
            prof = self._find_profile_locked(profile_id)
            return copy.deepcopy(prof) if prof else None

    def get_active_profile_id(self) -> Optional[str]:
        with self._lock:
            return self._data.get("active_profile_id")

    def get_active_profile(self) -> Optional[Dict[str, Any]]:
        """Return a copy of the currently active profile."""
        with self._lock:
            pid = self._data.get("active_profile_id")
            prof = self._find_profile_locked(pid)
            if prof:
                return copy.deepcopy(prof)
            profiles = self._data.get("profiles", [])
            if profiles:
                self._data["active_profile_id"] = profiles[0].get("id")
                return copy.deepcopy(profiles[0])
            return None

    def set_active_profile_id(self, profile_id: str) -> Optional[Dict[str, Any]]:
        """Set active profile by ID and sync legacy active_account."""
        with self._lock:
            prof = self._find_profile_locked(profile_id)
            if not prof:
                return None
            self._data["active_profile_id"] = profile_id
            self._data["active_account"] = self._profile_to_legacy_account(prof)
            self._save_locked()
            return copy.deepcopy(prof)

    def upsert_profile(self, profile: Dict[str, Any], set_active: bool = False) -> Dict[str, Any]:
        """Insert or update an inbox profile."""
        with self._lock:
            prof_copy = copy.deepcopy(profile)
            if not prof_copy.get("id"):
                prof_copy["id"] = f"prof_{uuid.uuid4().hex[:10]}"
            if not prof_copy.get("created_at"):
                prof_copy["created_at"] = time.time()

            profiles = self._data.setdefault("profiles", [])
            replaced = False
            for idx, existing in enumerate(profiles):
                if existing.get("id") == prof_copy["id"]:
                    profiles[idx] = prof_copy
                    replaced = True
                    break
            if not replaced:
                profiles.insert(0, prof_copy)

            if set_active or not self._data.get("active_profile_id"):
                self._data["active_profile_id"] = prof_copy["id"]
                self._data["active_account"] = self._profile_to_legacy_account(prof_copy)
            elif self._data.get("active_profile_id") == prof_copy["id"]:
                self._data["active_account"] = self._profile_to_legacy_account(prof_copy)

            self._save_locked()
            return copy.deepcopy(prof_copy)

    def delete_profile(self, profile_id: str) -> Optional[Dict[str, Any]]:
        """Remove a profile by ID and return the removed dict."""
        with self._lock:
            profiles = self._data.get("profiles", [])
            removed = None
            kept = []
            for prof in profiles:
                if prof.get("id") == profile_id and removed is None:
                    removed = prof
                else:
                    kept.append(prof)
            self._data["profiles"] = kept

            if self._data.get("active_profile_id") == profile_id:
                if kept:
                    self._data["active_profile_id"] = kept[0].get("id")
                    self._data["active_account"] = self._profile_to_legacy_account(kept[0])
                else:
                    self._data["active_profile_id"] = None
                    self._data["active_account"] = None

            self._save_locked()
            return copy.deepcopy(removed) if removed else None

    # --- IMAP Account Management (Custom Domain Catch-All & +Aliases) ---

    def get_imap_accounts(self) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("imap_accounts", []))

    def get_imap_account(self, account_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for acc in self._data.get("imap_accounts", []):
                if acc.get("id") == account_id:
                    return copy.deepcopy(acc)
            return None

    def upsert_imap_account(self, account: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            acc_copy = copy.deepcopy(account)
            if not acc_copy.get("id"):
                acc_copy["id"] = f"imap_{uuid.uuid4().hex[:8]}"
            if not acc_copy.get("created_at"):
                acc_copy["created_at"] = time.time()
            acc_copy.setdefault("last_uid", 0)
            acc_copy.setdefault("custom_domains", [])

            accounts = self._data.setdefault("imap_accounts", [])
            for idx, existing in enumerate(accounts):
                if existing.get("id") == acc_copy["id"]:
                    accounts[idx] = acc_copy
                    self._save_locked()
                    return copy.deepcopy(acc_copy)
            accounts.append(acc_copy)
            self._save_locked()
            return copy.deepcopy(acc_copy)

    def delete_imap_account(self, account_id: str) -> None:
        with self._lock:
            self._data["imap_accounts"] = [
                a for a in self._data.get("imap_accounts", []) if a.get("id") != account_id
            ]
            self._save_locked()

    def update_imap_last_uid(self, account_id: str, last_uid: int) -> None:
        with self._lock:
            for acc in self._data.get("imap_accounts", []):
                if acc.get("id") == account_id:
                    if int(last_uid) > int(acc.get("last_uid", 0)):
                        acc["last_uid"] = int(last_uid)
                        self._save_locked()
                    return

    # --- Cloudflare Worker Catch-All Endpoints ---

    def get_cloudflare_workers(self) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("cloudflare_workers", []))

    def get_cloudflare_worker(self, worker_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for w in self._data.get("cloudflare_workers", []):
                if w.get("id") == worker_id:
                    return copy.deepcopy(w)
            return None

    def upsert_cloudflare_worker(self, worker: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            w_copy = copy.deepcopy(worker)
            if not w_copy.get("id"):
                w_copy["id"] = f"cfw_{uuid.uuid4().hex[:8]}"
            if not w_copy.get("created_at"):
                w_copy["created_at"] = time.time()
            w_copy.setdefault("domains", [])

            workers = self._data.setdefault("cloudflare_workers", [])
            for idx, existing in enumerate(workers):
                if existing.get("id") == w_copy["id"]:
                    workers[idx] = w_copy
                    self._save_locked()
                    return copy.deepcopy(w_copy)
            workers.append(w_copy)
            self._save_locked()
            return copy.deepcopy(w_copy)

    def delete_cloudflare_worker(self, worker_id: str) -> None:
        with self._lock:
            self._data["cloudflare_workers"] = [
                w for w in self._data.get("cloudflare_workers", []) if w.get("id") != worker_id
            ]
            self._save_locked()

    # --- Optional Provider API Keys ---

    def get_provider_key(self, provider: str) -> str:
        with self._lock:
            return str((self._data.get("provider_keys") or {}).get(provider, "") or "")

    def set_provider_key(self, provider: str, key: str) -> None:
        with self._lock:
            keys = self._data.setdefault("provider_keys", {})
            if key.strip():
                keys[provider] = key.strip()
            else:
                keys.pop(provider, None)
                (self._data.get("provider_accounts") or {}).pop(provider, None)
            self._save_locked()

    def get_provider_account(self, provider: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            acc = (self._data.get("provider_accounts") or {}).get(provider)
            return copy.deepcopy(acc) if isinstance(acc, dict) else None

    def set_provider_account(self, provider: str, info: Optional[Dict[str, Any]]) -> None:
        with self._lock:
            accounts = self._data.setdefault("provider_accounts", {})
            if info:
                accounts[provider] = copy.deepcopy(info)
            else:
                accounts.pop(provider, None)
            self._save_locked()

    def get_used_aliases(self) -> List[str]:
        with self._lock:
            return list(self._data.get("used_aliases", []) or [])

    def record_used_alias(self, address: str, max_items: int = 500) -> None:
        clean = (address or "").strip().lower()
        if not clean:
            return
        with self._lock:
            used = [a for a in (self._data.get("used_aliases") or []) if a != clean]
            used.insert(0, clean)
            self._data["used_aliases"] = used[:max_items]
            self._save_locked()

    # --- Inbox Messages & Legacy History ---

    def add_inbox_message(self, message: Dict[str, Any], max_items: int = 100) -> None:
        """Add a received message to persistent inbox storage and sync legacy history (10)."""
        with self._lock:
            msg_copy = copy.deepcopy(message)
            msg_id = msg_copy.get("id")
            profile_id = msg_copy.get("profile_id")

            inbox: List[Dict[str, Any]] = self._data.setdefault("inbox_messages", [])
            if msg_id:
                inbox = [
                    m for m in inbox
                    if not (m.get("id") == msg_id and m.get("profile_id") == profile_id)
                ]
            inbox.insert(0, msg_copy)
            self._data["inbox_messages"] = inbox[:max_items]

            # Keep legacy history (10 items) updated too
            history: List[Dict[str, Any]] = self._data.get("history", [])
            if msg_id:
                history = [m for m in history if m.get("id") != msg_id]
            history.insert(0, msg_copy)
            self._data["history"] = history[:10]

            self._save_locked()

    def get_inbox_messages(self, profile_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return saved inbox messages, optionally filtered by profile_id."""
        with self._lock:
            msgs = self._data.get("inbox_messages", [])
            if profile_id:
                return copy.deepcopy([m for m in msgs if m.get("profile_id") == profile_id])
            return copy.deepcopy(msgs)

    def clear_inbox_messages(self, profile_id: Optional[str] = None) -> None:
        """Clear messages for a specific profile or all profiles."""
        with self._lock:
            if profile_id:
                self._data["inbox_messages"] = [
                    m for m in self._data.get("inbox_messages", []) if m.get("profile_id") != profile_id
                ]
                self._data["history"] = [
                    m for m in self._data.get("history", []) if m.get("profile_id") != profile_id
                ]
            else:
                self._data["inbox_messages"] = []
                self._data["history"] = []
            self._save_locked()

    def add_to_history(self, message: Dict[str, Any]) -> None:
        """Add a received message to local history (also updates inbox_messages)."""
        self.add_inbox_message(message, max_items=100)

    def get_history(self) -> List[Dict[str, Any]]:
        """Return the list of up to 10 last received messages."""
        with self._lock:
            return list(self._data.get("history", []))

    # --- Windows Startup Registry Helper ---

    @staticmethod
    def _get_startup_command() -> str:
        """Build the executable command line for Windows Startup."""
        if getattr(sys, "frozen", False):
            return f'"{sys.executable}"'

        app_dir = os.path.dirname(os.path.abspath(__file__))
        dist_exe = os.path.join(app_dir, "distribution", "GhostMailTray.exe")
        if os.path.exists(dist_exe):
            return f'"{dist_exe}"'

        dist_fallback = os.path.join(app_dir, "dist", "GhostMailTray.exe")
        if os.path.exists(dist_fallback):
            return f'"{dist_fallback}"'

        py_exe = sys.executable
        pythonw = os.path.join(os.path.dirname(py_exe), "pythonw.exe")
        if os.path.exists(pythonw):
            py_exe = pythonw
        script_path = os.path.abspath(sys.argv[0])
        return f'"{py_exe}" "{script_path}"'

    @classmethod
    def is_start_with_windows_enabled(cls) -> bool:
        """Check if GhostMail Tray is registered in HKCU Startup Run key."""
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, REG_APP_NAME)
                return bool(val)
        except (FileNotFoundError, OSError):
            return False

    @classmethod
    def set_start_with_windows(cls, enable: bool) -> bool:
        """Enable or disable GhostMail Tray startup in Windows Registry."""
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                if enable:
                    cmd = cls._get_startup_command()
                    winreg.SetValueEx(key, REG_APP_NAME, 0, winreg.REG_SZ, cmd)
                    logger.info("Registered startup command in Windows Registry: %s", cmd)
                else:
                    try:
                        winreg.DeleteValue(key, REG_APP_NAME)
                        logger.info("Unregistered startup command from Windows Registry")
                    except FileNotFoundError:
                        pass
            return True
        except Exception as ex:
            logger.error("Failed to update Windows startup registry: %s", ex)
            return False

    @classmethod
    def sync_startup_registration(cls) -> None:
        """Ensure startup command points to current executable if startup is enabled."""
        if cls.is_start_with_windows_enabled():
            cls.set_start_with_windows(True)
