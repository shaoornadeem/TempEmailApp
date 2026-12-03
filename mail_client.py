"""GhostMail Tray - Unified Multi-Profile Email Manager & Adaptive Polling Engine.

Coordinates disposable & persistent email profiles across Mail.tm, GuerrillaMail, Maildrop.cc,
optional TempMail.lol, Privacy Relays (DuckDuckGo, SimpleLogin, Addy.io), IMAP (Gmail Dot-Trick,
+aliases & custom-domain catch-all), and Cloudflare Workers.
Preserves <150ms standby rotation while supporting Universal unblocked aliases on strict sites.
"""

import time
import uuid
import logging
import threading
import concurrent.futures
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config_manager import ConfigManager
import otp_extractor
from mail_providers import (
    AddyIoProvider,
    CloudflareWorkerProvider,
    DuckDuckGoProvider,
    GuerrillaMailProvider,
    HarakirimailProvider,
    ImapCatchAllProvider,
    InboxesComProvider,
    MailTmProvider,
    MaildropProvider,
    SimpleLoginProvider,
    TempMailIoProvider,
    TempMailLolProvider,
    TempMailPlusProvider,
    assess_email_acceptance,
    generate_gmail_dot_variant,
    generate_username,
    is_gmail_address,
    parse_rfc822_message,
    refresh_disposable_blocklist_cache,
    sanitize_domain,
    sanitize_username,
    validate_gmail_dot_local,
)
from relay_connector import extract_duckduckgo_otp_from_text

logger = logging.getLogger("GhostMail.MailClient")


class TempMailManager:
    """Thread-safe multi-profile email manager, standby pool, and adaptive poller."""

    def __init__(self, config_manager: ConfigManager, auto_init: bool = True):
        self.config = config_manager
        self._session = requests.Session()

        retry_strategy = Retry(
            total=2,
            backoff_factor=0.4,
            status_forcelist=[500, 502, 503, 504],
            raise_on_status=False,
            allowed_methods=["GET", "POST", "DELETE"],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

        self.mail_tm = MailTmProvider(self._session)
        self.temp_mail_io = TempMailIoProvider(self._session)
        self.inboxes_com = InboxesComProvider(self._session)
        self.tempmail_plus = TempMailPlusProvider(self._session)
        self.harakirimail = HarakirimailProvider(self._session)
        self.guerrillamail = GuerrillaMailProvider(self._session)
        self.maildrop = MaildropProvider(self._session)
        self.tempmail_lol = TempMailLolProvider(self._session)
        self.cloudflare = CloudflareWorkerProvider(self._session)
        self.duckduckgo = DuckDuckGoProvider(self._session)
        self.simplelogin = SimpleLoginProvider(self._session)
        self.addy_io = AddyIoProvider(self._session)

        self._lock = threading.RLock()
        self._active_profile: Optional[Dict[str, Any]] = None
        self._standby_profile: Optional[Dict[str, Any]] = None
        self._standby_replenishing = False
        self._disposable_rr_idx = 0

        # Polling state
        self._polling_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._high_alert_until: float = 0.0
        self._last_background_poll_at: float = 0.0
        self._seen_ids: Set[str] = set()
        self._on_new_message_callbacks: List[Callable[[Dict[str, Any], bool], None]] = []
        self._on_profile_change_callbacks: List[Callable[[], None]] = []

        for msg in self.config.get_inbox_messages():
            if msg.get("id"):
                self._seen_ids.add(str(msg["id"]))

        if auto_init:
            self._initialize_inbox()
            threading.Thread(
                target=refresh_disposable_blocklist_cache,
                name="GhostMail-BlocklistSync",
                daemon=True,
            ).start()

    # --- Initialization & Standby Pool ---

    def _initialize_inbox(self) -> None:
        """Restore saved active profile or provision a fresh disposable inbox on startup."""
        saved_prof = self.config.get_active_profile()
        if saved_prof:
            provider = saved_prof.get("provider", "mail_tm")
            # Persistent/IMAP/relay profiles restore directly without re-verifying Mail.tm JWTs
            if saved_prof.get("persistent") or provider in (
                "guerrillamail",
                "maildrop",
                "temp_mail_io",
                "inboxes_com",
                "tempmail_plus",
                "harakirimail",
                "imap",
                "cloudflare_worker",
                "tempmail_lol",
                "duckduckgo",
                "simplelogin",
                "addy_io",
            ):
                with self._lock:
                    self._active_profile = saved_prof
                logger.info("Restored active profile: %s (%s)", saved_prof.get("label"), saved_prof.get("address"))
                self._trigger_standby_replenishment()
                return

            # Disposable Mail.tm session: verify token still valid
            if provider == "mail_tm" and self.mail_tm.verify_account(saved_prof):
                self.config.upsert_profile(saved_prof, set_active=True)
                with self._lock:
                    self._active_profile = saved_prof
                logger.info("Restored Mail.tm session: %s", saved_prof.get("address"))
                self._trigger_standby_replenishment()
                return

        logger.info("Provisioning fresh initial disposable inbox...")
        try:
            new_prof = self._provision_disposable_profile()
            self.config.upsert_profile(new_prof, set_active=True)
            with self._lock:
                self._active_profile = new_prof
            logger.info("Provisioned initial inbox: %s", new_prof.get("address"))
        except Exception as ex:
            logger.error("Failed to provision initial inbox: %s", ex)

        self._trigger_standby_replenishment()

    def _provision_disposable_profile(self, label: str = "Disposable", category: str = "disposable") -> Dict[str, Any]:
        """Provision a fresh disposable inbox across our 7 keyless multi-domain providers."""
        providers = [
            ("Mail.tm", self.mail_tm.create_inbox),
            ("Temp-Mail.io", self.temp_mail_io.create_inbox),
            ("Inboxes.com", self.inboxes_com.create_inbox),
            ("TempMail.Plus", self.tempmail_plus.create_inbox),
            ("GuerrillaMail", self.guerrillamail.create_inbox),
            ("Harakirimail", self.harakirimail.create_inbox),
            ("Maildrop.cc", self.maildrop.create_inbox),
        ]
        with self._lock:
            start_idx = self._disposable_rr_idx % len(providers)
            self._disposable_rr_idx += 1

        ordered = providers[start_idx:] + providers[:start_idx]
        raw: Optional[Dict[str, Any]] = None
        last_err: Optional[Exception] = None
        for pname, creator in ordered:
            try:
                raw = creator()
                if raw and "@" in str(raw.get("address", "")):
                    break
            except Exception as ex:
                last_err = ex
                logger.warning("%s provisioning failed (%s); trying next disposable provider.", pname, ex)

        if not raw:
            raise RuntimeError(f"All disposable providers failed: {last_err}")

        return {
            "id": f"prof_{uuid.uuid4().hex[:10]}",
            "label": label,
            "category": category,
            "address": raw["address"],
            "username": raw["username"],
            "domain": raw["domain"],
            "provider": raw["provider"],
            "persistent": category in ("personal", "work"),
            "created_at": time.time(),
            "credentials": raw.get("credentials", {}),
        }

    def _trigger_standby_replenishment(self) -> None:
        """Replenish the standby disposable inbox in a background worker thread."""
        with self._lock:
            if self._standby_profile is not None or self._standby_replenishing:
                return
            self._standby_replenishing = True

        def worker():
            try:
                logger.info("Pre-warming standby inbox in background...")
                new_prof = self._provision_disposable_profile()
                with self._lock:
                    self._standby_profile = new_prof
                logger.info("Pre-warmed standby inbox ready: %s", new_prof.get("address"))
            except Exception as ex:
                logger.warning("Standby inbox pre-warm attempt failed: %s", ex)
            finally:
                with self._lock:
                    self._standby_replenishing = False

        threading.Thread(target=worker, name="GhostMail-StandbyPrewarm", daemon=True).start()

    # --- Public Profile & Domain API ---

    def register_profile_change_listener(self, callback: Callable[[], None]) -> None:
        if callback not in self._on_profile_change_callbacks:
            self._on_profile_change_callbacks.append(callback)

    def _notify_profile_changed(self) -> None:
        for cb in list(self._on_profile_change_callbacks):
            try:
                cb()
            except Exception as ex:
                logger.debug("Profile change listener error: %s", ex)

    def get_active_profile(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if self._active_profile:
                return dict(self._active_profile)
        return self.config.get_active_profile()

    def get_all_profiles(self) -> List[Dict[str, Any]]:
        return self.config.get_profiles()

    def get_current_email(self) -> str:
        """Return the active profile's email address, provisioning one if needed."""
        with self._lock:
            if self._active_profile:
                return self._active_profile.get("address", "")
        saved = self.config.get_active_profile()
        if saved:
            with self._lock:
                self._active_profile = saved
            return saved.get("address", "")

        try:
            new_prof = self._provision_disposable_profile()
            self.config.upsert_profile(new_prof, set_active=True)
            with self._lock:
                self._active_profile = new_prof
            self._trigger_standby_replenishment()
            self._notify_profile_changed()
            return new_prof.get("address", "")
        except Exception as ex:
            logger.error("Failed to obtain current email: %s", ex)
            return ""

    def get_standby_email(self) -> Optional[str]:
        with self._lock:
            return self._standby_profile.get("address") if self._standby_profile else None

    def _existing_known_addresses(self) -> Set[str]:
        """Collect lowercase addresses from saved profiles and previously rotated aliases."""
        addrs: Set[str] = {str(a).strip().lower() for a in self.config.get_used_aliases() if a}
        for prof in self.config.get_profiles():
            addr = str(prof.get("address", "")).strip().lower()
            if addr:
                addrs.add(addr)
        return addrs

    def has_universal_backend(self) -> bool:
        """Return True if at least one non-blocklisted email backend is configured."""
        for imap_cfg in self.config.get_imap_accounts():
            if imap_cfg.get("custom_domains"):
                return True
            email = (imap_cfg.get("email") or imap_cfg.get("username") or "").strip().lower()
            if is_gmail_address(email, imap_cfg.get("host", "")):
                return True
        if self.config.get_cloudflare_workers():
            return True
        for key_name in ("duckduckgo", "simplelogin", "addy_io"):
            if self.config.get_provider_key(key_name):
                return True
        return False

    def generate_gmail_dot_local(
        self,
        imap_account_id: str,
        domain_override: Optional[str] = None,
    ) -> str:
        """Generate a clean unused Gmail Dot-Trick local-part for a connected Gmail IMAP account."""
        imap_cfg = self.config.get_imap_account(imap_account_id)
        if not imap_cfg:
            raise ValueError("Selected IMAP account was not found.")
        base_email = (imap_cfg.get("email") or imap_cfg.get("username") or "").strip().lower()
        return generate_gmail_dot_variant(
            base_email,
            existing_addresses=self._existing_known_addresses(),
            domain_override=domain_override,
        )

    def _provision_universal_profile(
        self,
        label: str = "Universal",
        category: str = "disposable",
    ) -> Optional[Dict[str, Any]]:
        """Provision a clean, non-blocklisted address from Custom Domain, Privacy Relay, or Gmail Dot-Trick."""
        existing = self._existing_known_addresses()

        # 1. Custom Domains on IMAP Catch-All (highest priority: completely private, never blocked)
        for imap_cfg in self.config.get_imap_accounts():
            for raw_dom in imap_cfg.get("custom_domains", []) or []:
                dom = sanitize_domain(raw_dom)
                if not dom:
                    continue
                for _ in range(6):
                    uname = generate_username("personal")
                    addr = f"{uname}@{dom}"
                    if addr not in existing:
                        return {
                            "id": f"prof_{uuid.uuid4().hex[:10]}",
                            "label": label,
                            "category": category,
                            "address": addr,
                            "username": uname,
                            "domain": dom,
                            "provider": "imap",
                            "persistent": False,
                            "created_at": time.time(),
                            "credentials": {
                                "imap_account_id": imap_cfg["id"],
                                "mode": "custom_domain",
                                "is_catch_all": False,
                            },
                        }

        # 2. Cloudflare Worker Custom Domains
        for w_cfg in self.config.get_cloudflare_workers():
            for raw_dom in w_cfg.get("domains", []) or []:
                dom = sanitize_domain(raw_dom)
                if not dom:
                    continue
                uname = generate_username("personal")
                return {
                    "id": f"prof_{uuid.uuid4().hex[:10]}",
                    "label": label,
                    "category": category,
                    "address": f"{uname}@{dom}",
                    "username": uname,
                    "domain": dom,
                    "provider": "cloudflare_worker",
                    "persistent": False,
                    "created_at": time.time(),
                    "credentials": {"worker_id": w_cfg["id"]},
                }

        default_imap_id = None
        imaps = self.config.get_imap_accounts()
        if imaps:
            default_imap_id = imaps[0].get("id")

        # 3. Configured Privacy Alias Relays (DuckDuckGo, SimpleLogin, Addy.io)
        relay_attempts = [
            ("duckduckgo", lambda k: self.duckduckgo.create_inbox(k)),
            ("simplelogin", lambda k: self.simplelogin.create_inbox(k)),
            ("addy_io", lambda k: self.addy_io.create_inbox(k)),
        ]
        for prov_key, creator in relay_attempts:
            api_key = self.config.get_provider_key(prov_key)
            if not api_key:
                continue
            try:
                raw = creator(api_key)
                creds = dict(raw.get("credentials") or {})
                if default_imap_id:
                    creds["imap_account_id"] = default_imap_id
                return {
                    "id": f"prof_{uuid.uuid4().hex[:10]}",
                    "label": label,
                    "category": category,
                    "address": raw["address"],
                    "username": raw["username"],
                    "domain": raw["domain"],
                    "provider": raw["provider"],
                    "persistent": False,
                    "created_at": time.time(),
                    "credentials": creds,
                }
            except Exception as ex:
                logger.warning("Universal relay (%s) alias creation failed: %s", prov_key, ex)

        # 4. Connected Gmail IMAP -> natural Gmail Dot-Trick (@gmail.com, then @googlemail.com)
        for imap_cfg in imaps:
            base_email = (imap_cfg.get("email") or imap_cfg.get("username") or "").strip().lower()
            if not is_gmail_address(base_email, imap_cfg.get("host", "")):
                continue
            for dom_choice in ("gmail.com", "googlemail.com"):
                try:
                    local_dot = generate_gmail_dot_variant(
                        base_email,
                        existing_addresses=existing,
                        domain_override=dom_choice,
                    )
                    addr = f"{local_dot}@{dom_choice}"
                    if addr in existing and dom_choice == "gmail.com":
                        continue
                    return {
                        "id": f"prof_{uuid.uuid4().hex[:10]}",
                        "label": "Gmail Dot",
                        "category": category,
                        "address": addr,
                        "username": local_dot,
                        "domain": dom_choice,
                        "provider": "imap",
                        "persistent": False,
                        "created_at": time.time(),
                        "credentials": {
                            "imap_account_id": imap_cfg["id"],
                            "mode": "googlemail_dot" if dom_choice == "googlemail.com" else "dot_alias",
                            "is_catch_all": False,
                        },
                    }
                except Exception as ex:
                    logger.warning("Gmail Dot-Trick generation failed (%s): %s", dom_choice, ex)

        return None

    def get_available_domain_options(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Return domain/provider choices ordered from highest website acceptance to disposable."""
        options: List[Dict[str, Any]] = []
        imaps = self.config.get_imap_accounts()
        default_imap_id = imaps[0].get("id") if imaps else None

        # 1. User-configured IMAP Custom Domains & Gmail Dot-Trick (Highest Acceptance)
        for imap_cfg in imaps:
            base_email = (imap_cfg.get("email") or imap_cfg.get("username") or "").strip().lower()
            acc_id = imap_cfg.get("id")
            for custom_dom in imap_cfg.get("custom_domains", []) or []:
                dom = sanitize_domain(custom_dom)
                if dom:
                    options.append({
                        "display": f"@{dom}  (Custom Domain via {imap_cfg.get('name', base_email)})",
                        "domain": dom,
                        "provider": "imap",
                        "imap_account_id": acc_id,
                        "mode": "custom_domain",
                        "acceptance": "high",
                        "supports_custom_username": True,
                    })

            if is_gmail_address(base_email, imap_cfg.get("host", "")):
                options.append({
                    "display": f"@gmail.com  (Gmail Dot-Trick on {base_email} — Clean Real Domain)",
                    "domain": "gmail.com",
                    "provider": "imap",
                    "imap_account_id": acc_id,
                    "base_email": base_email,
                    "mode": "dot_alias",
                    "acceptance": "high",
                    "supports_custom_username": True,
                })
                options.append({
                    "display": f"@googlemail.com  (Googlemail Dot Variant on {base_email})",
                    "domain": "googlemail.com",
                    "provider": "imap",
                    "imap_account_id": acc_id,
                    "base_email": base_email,
                    "mode": "googlemail_dot",
                    "acceptance": "high",
                    "supports_custom_username": True,
                })

        # 2. User-configured Cloudflare Email Worker Custom Domains
        for w_cfg in self.config.get_cloudflare_workers():
            w_id = w_cfg.get("id")
            for dom in w_cfg.get("domains", []) or []:
                clean_dom = sanitize_domain(dom)
                if clean_dom:
                    options.append({
                        "display": f"@{clean_dom}  (Cloudflare Worker: {w_cfg.get('name', 'Catch-All')})",
                        "domain": clean_dom,
                        "provider": "cloudflare_worker",
                        "worker_id": w_id,
                        "mode": "custom_domain",
                        "acceptance": "high",
                        "supports_custom_username": True,
                    })

        # 3. Configured Unblocked Privacy Relays (DuckDuckGo, SimpleLogin, Addy.io)
        if self.config.get_provider_key("duckduckgo"):
            options.append({
                "display": "@duck.com  (DuckDuckGo Privacy Alias — Unblocked)",
                "domain": "duck.com",
                "provider": "duckduckgo",
                "imap_account_id": default_imap_id,
                "mode": "relay",
                "acceptance": "high",
                "supports_custom_username": False,
            })

        if self.config.get_provider_key("simplelogin"):
            options.append({
                "display": "@aleeas.com / SimpleLogin  (Privacy Alias — Unblocked)",
                "domain": "aleeas.com",
                "provider": "simplelogin",
                "imap_account_id": default_imap_id,
                "mode": "relay",
                "acceptance": "high",
                "supports_custom_username": False,
            })

        if self.config.get_provider_key("addy_io"):
            for dom in self.addy_io.list_domains():
                options.append({
                    "display": f"@{dom}  (Addy.io Privacy Alias — Unblocked)",
                    "domain": dom,
                    "provider": "addy_io",
                    "imap_account_id": default_imap_id,
                    "mode": "relay",
                    "acceptance": "high",
                    "supports_custom_username": True,
                })

        # 4. IMAP +Aliases (Medium acceptance — strict forms like Medium may reject '+')
        for imap_cfg in imaps:
            base_email = (imap_cfg.get("email") or imap_cfg.get("username") or "").strip().lower()
            acc_id = imap_cfg.get("id")
            if "@" in base_email:
                base_dom = base_email.split("@", 1)[1]
                options.append({
                    "display": f"+@{base_dom}  (+Alias on {base_email} — No '+' sites may reject)",
                    "domain": base_dom,
                    "provider": "imap",
                    "imap_account_id": acc_id,
                    "base_email": base_email,
                    "mode": "plus_alias",
                    "acceptance": "medium",
                    "supports_custom_username": True,
                })

        # 5. Free Built-in Disposable Providers (parallel fetch across 48+ live-MX domains)
        tm_domains: List[str] = []
        tmi_domains: List[str] = []
        inb_domains: List[str] = []

        def _safe_fetch(fn):
            try:
                return fn()
            except Exception as ex:
                logger.debug("Domain list fetch warning: %s", ex)
                return []

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            f_tm = pool.submit(_safe_fetch, lambda: self.mail_tm.list_domains(force_refresh=force_refresh))
            f_tmi = pool.submit(_safe_fetch, lambda: self.temp_mail_io.list_domains(force_refresh=force_refresh))
            f_inb = pool.submit(_safe_fetch, lambda: self.inboxes_com.list_domains(force_refresh=force_refresh))
            tm_domains = f_tm.result() or []
            tmi_domains = f_tmi.result() or []
            inb_domains = f_inb.result() or []

        for dom in tm_domains:
            options.append({
                "display": f"@{dom}  (Mail.tm — Private Inbox)",
                "domain": dom,
                "provider": "mail_tm",
                "mode": "disposable",
                "acceptance": "low",
                "supports_custom_username": True,
            })

        for dom in tmi_domains:
            options.append({
                "display": f"@{dom}  (Temp-Mail.io — Parallel Live Domain)",
                "domain": dom,
                "provider": "temp_mail_io",
                "mode": "disposable",
                "acceptance": "low",
                "supports_custom_username": True,
            })

        for dom in inb_domains:
            options.append({
                "display": f"@{dom}  (Inboxes / GetNada — Parallel Live Domain)",
                "domain": dom,
                "provider": "inboxes_com",
                "mode": "disposable",
                "acceptance": "low",
                "supports_custom_username": True,
            })

        for dom in self.tempmail_plus.list_domains():
            options.append({
                "display": f"@{dom}  (TempMail.Plus — Verified Live Domain)",
                "domain": dom,
                "provider": "tempmail_plus",
                "mode": "disposable",
                "acceptance": "low",
                "supports_custom_username": True,
            })

        for dom in self.guerrillamail.list_domains():
            options.append({
                "display": f"@{dom}  (GuerrillaMail — Public Disposable)",
                "domain": dom,
                "provider": "guerrillamail",
                "mode": "disposable",
                "acceptance": "low",
                "supports_custom_username": True,
            })

        for dom in self.maildrop.list_domains():
            options.append({
                "display": f"@{dom}  (Maildrop.cc — Public Disposable)",
                "domain": dom,
                "provider": "maildrop",
                "mode": "disposable",
                "acceptance": "low",
                "supports_custom_username": True,
            })

        for dom in self.harakirimail.list_domains():
            options.append({
                "display": f"@{dom}  (Harakirimail — Public Disposable)",
                "domain": dom,
                "provider": "harakirimail",
                "mode": "disposable",
                "acceptance": "low",
                "supports_custom_username": True,
            })

        if self.config.get_provider_key("tempmail_lol"):
            options.append({
                "display": "Auto Domain  (TempMail.lol — API Key)",
                "domain": "",
                "provider": "tempmail_lol",
                "mode": "disposable",
                "acceptance": "low",
                "supports_custom_username": False,
            })

        return options

    def create_profile(
        self,
        label: str,
        category: str,
        username: str,
        domain: str,
        provider: str,
        persistent: Optional[bool] = None,
        imap_account_id: Optional[str] = None,
        worker_id: Optional[str] = None,
        mode: str = "disposable",
        is_catch_all: bool = False,
        activate: bool = True,
    ) -> Dict[str, Any]:
        """Provision and save a new Personal, Work, or Disposable inbox profile."""
        category = (category or "disposable").strip().lower()
        if category not in ("personal", "work", "disposable"):
            category = "disposable"
        if persistent is None:
            persistent = category in ("personal", "work") or provider in (
                "imap",
                "cloudflare_worker",
                "duckduckgo",
                "simplelogin",
                "addy_io",
            )

        clean_label = (label or category.title()).strip()
        clean_dom = sanitize_domain(domain)
        raw_uname = (username or "").strip()
        existing_addrs = self._existing_known_addresses()

        if provider == "mail_tm":
            provisioned = self.mail_tm.create_inbox(username=raw_uname or None, domain=clean_dom or None)
        elif provider == "temp_mail_io":
            provisioned = self.temp_mail_io.create_inbox(username=raw_uname or None, domain=clean_dom or None)
        elif provider == "inboxes_com":
            provisioned = self.inboxes_com.create_inbox(username=raw_uname or None, domain=clean_dom or None)
        elif provider == "tempmail_plus":
            provisioned = self.tempmail_plus.create_inbox(username=raw_uname or None, domain=clean_dom or None)
        elif provider == "harakirimail":
            provisioned = self.harakirimail.create_inbox(username=raw_uname or None, domain=clean_dom or None)
        elif provider == "guerrillamail":
            provisioned = self.guerrillamail.create_inbox(username=raw_uname or None, domain=clean_dom or None)
        elif provider == "maildrop":
            provisioned = self.maildrop.create_inbox(username=raw_uname or None, domain=clean_dom or "maildrop.cc")
        elif provider == "tempmail_lol":
            api_key = self.config.get_provider_key("tempmail_lol")
            provisioned = self.tempmail_lol.create_inbox(api_key=api_key, domain=clean_dom or None)
        elif provider in ("duckduckgo", "simplelogin", "addy_io"):
            api_key = self.config.get_provider_key(provider)
            if provider == "duckduckgo":
                provisioned = self.duckduckgo.create_inbox(api_key)
            elif provider == "simplelogin":
                provisioned = self.simplelogin.create_inbox(api_key, note=f"GhostMail ({clean_label})")
            else:
                provisioned = self.addy_io.create_inbox(
                    api_key,
                    domain=clean_dom or "anonaddy.me",
                    username=raw_uname or None,
                    description=f"GhostMail ({clean_label})",
                )
            linked_imap = imap_account_id
            if not linked_imap:
                imaps = self.config.get_imap_accounts()
                if imaps:
                    linked_imap = imaps[0].get("id")
            if linked_imap:
                provisioned.setdefault("credentials", {})["imap_account_id"] = linked_imap
        elif provider == "imap":
            imap_cfg = self.config.get_imap_account(imap_account_id or "")
            if not imap_cfg:
                raise ValueError("Selected IMAP account was not found.")
            base_email = (imap_cfg.get("email") or imap_cfg.get("username") or "").strip().lower()
            if mode in ("dot_alias", "googlemail_dot") and "@" in base_email:
                target_dom = "googlemail.com" if mode == "googlemail_dot" else "gmail.com"
                if raw_uname:
                    ok, norm_local, err_msg = validate_gmail_dot_local(base_email, raw_uname)
                    if not ok:
                        raise ValueError(err_msg)
                    full_local = norm_local
                else:
                    full_local = generate_gmail_dot_variant(
                        base_email,
                        existing_addresses=existing_addrs,
                        domain_override=target_dom,
                    )
                clean_dom = target_dom
                address = f"{full_local}@{clean_dom}"
            elif mode == "plus_alias" and "@" in base_email:
                base_local, base_dom = base_email.split("@", 1)
                tag = sanitize_username(raw_uname) or generate_username(category)
                if tag.startswith(f"{base_local}+") or "+" in tag:
                    full_local = tag
                else:
                    full_local = f"{base_local}+{tag}"
                clean_dom = base_dom
                address = f"{full_local}@{clean_dom}"
            else:
                if not clean_dom:
                    raise ValueError("Custom domain is required for IMAP custom-domain alias.")
                full_local = sanitize_username(raw_uname) or generate_username(category)
                address = f"{full_local}@{clean_dom}"

            provisioned = {
                "provider": "imap",
                "address": address,
                "username": full_local,
                "domain": clean_dom,
                "credentials": {
                    "imap_account_id": imap_cfg["id"],
                    "mode": mode,
                    "is_catch_all": bool(is_catch_all),
                },
            }
        elif provider == "cloudflare_worker":
            w_cfg = self.config.get_cloudflare_worker(worker_id or "")
            if not w_cfg:
                raise ValueError("Selected Cloudflare Worker endpoint was not found.")
            if not clean_dom:
                domains = w_cfg.get("domains") or []
                if not domains:
                    raise ValueError("No domain configured on this Cloudflare Worker.")
                clean_dom = sanitize_domain(domains[0])
            uname = sanitize_username(raw_uname) or generate_username(category)
            provisioned = {
                "provider": "cloudflare_worker",
                "address": f"{uname}@{clean_dom}",
                "username": uname,
                "domain": clean_dom,
                "credentials": {
                    "worker_id": w_cfg["id"],
                },
            }
        else:
            raise ValueError(f"Unsupported email provider: {provider}")

        profile = {
            "id": f"prof_{uuid.uuid4().hex[:10]}",
            "label": clean_label,
            "category": category,
            "address": provisioned["address"],
            "username": provisioned["username"],
            "domain": provisioned["domain"],
            "provider": provisioned["provider"],
            "persistent": bool(persistent),
            "created_at": time.time(),
            "credentials": provisioned.get("credentials", {}),
        }

        saved = self.config.upsert_profile(profile, set_active=activate)
        self.config.record_used_alias(saved["address"])
        if activate:
            with self._lock:
                self._active_profile = saved
        self._notify_profile_changed()
        logger.info("Created %s profile [%s]: %s (%s)", category, clean_label, saved["address"], saved["provider"])
        return saved

    def switch_profile(self, profile_id: str) -> Optional[Dict[str, Any]]:
        """Switch the active inbox profile without burning any saved profiles."""
        prof = self.config.set_active_profile_id(profile_id)
        if not prof:
            return None
        with self._lock:
            self._active_profile = prof
        self._notify_profile_changed()
        logger.info("Switched active profile to [%s] %s", prof.get("label"), prof.get("address"))
        return prof

    def delete_profile(self, profile_id: str) -> bool:
        """Delete a profile (and remotely delete if Mail.tm)."""
        removed = self.config.delete_profile(profile_id)
        if not removed:
            return False

        if removed.get("provider") == "mail_tm":
            threading.Thread(
                target=self.mail_tm.delete_account,
                args=(removed,),
                name="GhostMail-DeleteProfile",
                daemon=True,
            ).start()

        current_active = self.config.get_active_profile()
        with self._lock:
            self._active_profile = current_active
        self._notify_profile_changed()
        return True

    def get_active_acceptance(self) -> Dict[str, Any]:
        """Return deliverability/blocklist risk assessment for the current active profile."""
        prof = self.get_active_profile()
        if not prof:
            return assess_email_acceptance("")
        mode = (prof.get("credentials") or {}).get("mode", "")
        return assess_email_acceptance(
            prof.get("address", ""),
            provider=prof.get("provider", ""),
            mode=mode,
        )

    def burn_and_rotate_inbox(self, mode: Optional[str] = None) -> str:
        """Rotate to a fresh active email while protecting all persistent Personal/Work profiles.

        Rotation modes:
        - 'auto' (default): Provisions an unblocked Universal alias (Custom Domain -> Privacy Relay ->
          Gmail Dot-Trick) if configured, otherwise swaps to a standby Disposable inbox (<150ms).
        - 'universal': Explicitly generates an unblocked Universal alias (raises if none configured).
        - 'disposable': Forces Mail.tm -> GuerrillaMail -> Maildrop standby swap.
        """
        old_prof: Optional[Dict[str, Any]] = None
        new_prof: Optional[Dict[str, Any]] = None
        effective_mode = (mode or self.config.get("rotation_mode", "auto") or "auto").strip().lower()

        with self._lock:
            old_prof = self._active_profile or self.config.get_active_profile()

        if effective_mode in ("universal", "auto"):
            new_prof = self._provision_universal_profile()
            if new_prof is not None:
                with self._lock:
                    self._active_profile = new_prof
            elif effective_mode == "universal":
                raise RuntimeError(
                    "No Universal alias backend configured yet. Connect Gmail IMAP, a Privacy Relay, "
                    "or a Custom Domain in the 'Custom Domains & IMAP' tab."
                )

        if new_prof is None:
            with self._lock:
                if self._standby_profile is not None:
                    new_prof = self._standby_profile
                    self._standby_profile = None
                    self._active_profile = new_prof

        if new_prof is None:
            logger.info("Standby inbox not ready during rotate; provisioning synchronously...")
            new_prof = self._provision_disposable_profile()
            with self._lock:
                self._active_profile = new_prof

        # Preserve Personal/Work/persistent profiles; replace only non-persistent rotated active profile
        if old_prof and not old_prof.get("persistent", False):
            self.config.delete_profile(old_prof["id"])
            if old_prof.get("provider") == "mail_tm":
                threading.Thread(
                    target=self.mail_tm.delete_account,
                    args=(old_prof,),
                    name="GhostMail-BurnOldInbox",
                    daemon=True,
                ).start()

        saved_new = self.config.upsert_profile(new_prof, set_active=True)
        self.config.record_used_alias(saved_new.get("address", ""))
        with self._lock:
            self._active_profile = saved_new

        if saved_new.get("provider") in (
            "mail_tm",
            "temp_mail_io",
            "inboxes_com",
            "tempmail_plus",
            "harakirimail",
            "guerrillamail",
            "maildrop",
        ):
            self._trigger_standby_replenishment()
        self._notify_profile_changed()
        logger.info("Rotated active inbox (%s): %s", effective_mode, saved_new.get("address"))
        return saved_new.get("address", "")

    # --- Diagnostics & Manual Actions ---

    def test_imap_connection(self, imap_cfg: Dict[str, Any]) -> Tuple[bool, str, int]:
        return ImapCatchAllProvider.test_connection(imap_cfg)

    def test_cloudflare_worker(self, worker_cfg: Dict[str, Any]) -> Tuple[bool, str]:
        return self.cloudflare.test_connection(worker_cfg)

    def test_relay_key(self, provider_id: str, token: str) -> Tuple[bool, str]:
        if provider_id == "duckduckgo":
            return self.duckduckgo.test_connection(token)
        if provider_id == "simplelogin":
            return self.simplelogin.test_connection(token)
        if provider_id == "addy_io":
            return self.addy_io.test_connection(token)
        return False, f"Unknown relay provider: {provider_id}"

    def link_relay_account(
        self,
        provider_id: str,
        token: str,
        account_meta: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Verify a relay token/API key, persist it with account metadata, and link IMAP."""
        clean_tok = (token or "").strip()
        if not clean_tok:
            return False, "API token is empty.", None
        ok, msg = self.test_relay_key(provider_id, clean_tok)
        if not ok:
            return False, msg, None

        imaps = self.config.get_imap_accounts()
        meta: Dict[str, Any] = dict(account_meta or {})
        meta.setdefault("linked_at", time.time())
        meta.setdefault("linked_via", "token")
        if imaps and not meta.get("linked_imap_email"):
            meta["linked_imap_email"] = imaps[0].get("email", "")
            meta["linked_imap_id"] = imaps[0].get("id", "")

        # Extract friendly identity from test message if caller did not supply one
        if not meta.get("email") and "(" in msg and ")" in msg:
            inner = msg.rsplit("(", 1)[-1].split(")", 1)[0].strip()
            if inner and not inner.startswith("HTTP"):
                meta["email"] = inner

        self.config.set_provider_key(provider_id, clean_tok)
        self.config.set_provider_account(provider_id, meta)
        self._notify_profile_changed()
        logger.info("Linked relay account %s (%s)", provider_id, meta.get("email") or meta.get("linked_via"))
        return True, msg, meta

    def disconnect_relay_account(self, provider_id: str) -> None:
        """Clear saved API token and account metadata for a relay provider."""
        self.config.set_provider_key(provider_id, "")
        self.config.set_provider_account(provider_id, None)
        self._notify_profile_changed()
        logger.info("Disconnected relay account: %s", provider_id)

    def login_simplelogin(
        self,
        email: str,
        password: str,
        mfa_token: str = "",
        mfa_key: str = "",
    ) -> Dict[str, Any]:
        """Authenticate directly with SimpleLogin API and save the returned API key."""
        res = self.simplelogin.login_with_password(
            email=email,
            password=password,
            mfa_token=mfa_token,
            mfa_key=mfa_key,
        )
        if res.get("mfa_required"):
            return res
        api_key = res["api_key"]
        ok, msg, meta = self.link_relay_account(
            "simplelogin",
            api_key,
            {"email": res.get("email") or email.strip(), "linked_via": "direct_login"},
        )
        if not ok:
            raise RuntimeError(msg)
        res["linked_meta"] = meta
        res["status_msg"] = msg
        return res

    def request_duckduckgo_otp(self, duck_username: str) -> Tuple[bool, str]:
        return self.duckduckgo.request_login_otp(duck_username)

    def complete_duckduckgo_otp(self, duck_username: str, otp_words: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        ex_res = self.duckduckgo.exchange_otp_for_token(duck_username, otp_words)
        return self.link_relay_account(
            "duckduckgo",
            ex_res["token"],
            {"email": ex_res["handle"], "username": ex_res["username"], "linked_via": "otp_login"},
        )

    def fetch_duckduckgo_otp_from_imap(self, limit: int = 8) -> Optional[str]:
        """Inspect latest IMAP emails for DuckDuckGo's 4-word login passphrase."""
        imaps = self.config.get_imap_accounts()
        if not imaps:
            return None
        for imap_cfg in imaps:
            client = None
            try:
                client = ImapCatchAllProvider._open_imap(imap_cfg)
                typ, _ = client.select("INBOX", readonly=True)
                if typ != "OK":
                    continue
                typ, uid_data = client.uid("SEARCH", None, "ALL")
                if typ != "OK" or not uid_data or not uid_data[0]:
                    continue
                uids = [int(x) for x in uid_data[0].split() if x.isdigit()]
                for uid in reversed(uids[-limit:]):
                    f_typ, msg_data = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
                    if f_typ != "OK" or not msg_data:
                        continue
                    raw_bytes = None
                    for part in msg_data:
                        if isinstance(part, tuple) and len(part) >= 2:
                            raw_bytes = part[1]
                            break
                    if not raw_bytes:
                        continue
                    parsed = parse_rfc822_message(raw_bytes)
                    sender_blob = str(parsed.get("sender") or "").lower()
                    subj_blob = str(parsed.get("subject") or "").lower()
                    if "duck" not in sender_blob and "duck" not in subj_blob and "passphrase" not in subj_blob:
                        continue
                    body = (parsed.get("text") or "") + "\n" + otp_extractor._strip_html_to_text(parsed.get("html") or "")
                    otp = extract_duckduckgo_otp_from_text(body)
                    if otp:
                        return otp
            except Exception as ex:
                logger.debug("DuckDuckGo IMAP OTP scan warning: %s", ex)
            finally:
                if client is not None:
                    try:
                        client.logout()
                    except Exception:
                        pass
        return None

    def scan_imap_recent(self, imap_account_id: str, limit: int = 5) -> int:
        """Scan the latest `limit` IMAP messages immediately for matching profiles."""
        imap_cfg = self.config.get_imap_account(imap_account_id)
        if not imap_cfg:
            return 0
        matching = [
            p for p in self.config.get_profiles()
            if (p.get("credentials") or {}).get("imap_account_id") == imap_account_id
            and p.get("provider") in ("imap", "duckduckgo", "simplelogin", "addy_io")
        ]
        if not matching:
            return 0
        items, new_uid = ImapCatchAllProvider.fetch_messages(imap_cfg, matching, self._seen_ids, scan_recent=limit)
        if new_uid > int(imap_cfg.get("last_uid", 0) or 0):
            self.config.update_imap_last_uid(imap_account_id, new_uid)
        for prof, raw_msg in items:
            self._ingest_raw_message(prof, raw_msg)
        return len(items)

    def check_now(self, profile_id: Optional[str] = None) -> None:
        """Trigger an immediate asynchronous poll of the specified or active/all profiles."""
        def worker():
            try:
                if profile_id:
                    prof = self.config.get_profile(profile_id)
                    if prof:
                        self._poll_profiles([prof])
                else:
                    self._poll_all_once()
            except Exception as ex:
                logger.warning("Manual poll error: %s", ex)

        threading.Thread(target=worker, name="GhostMail-CheckNow", daemon=True).start()

    # --- Adaptive Polling & Notifications ---

    def register_message_listener(self, callback: Callable[[Dict[str, Any], bool], None]) -> None:
        if callback not in self._on_new_message_callbacks:
            self._on_new_message_callbacks.append(callback)

    def trigger_high_alert(self, duration: float = 120.0) -> None:
        target = time.time() + duration
        if target > self._high_alert_until:
            self._high_alert_until = target
            logger.info("High-alert mode active for %.1f seconds", duration)

    def is_high_alert_active(self) -> bool:
        return time.time() < self._high_alert_until

    def start_polling(self) -> None:
        if self._polling_thread and self._polling_thread.is_alive():
            return
        self._stop_event.clear()
        self._polling_thread = threading.Thread(
            target=self._poll_loop,
            name="GhostMail-Poller",
            daemon=True,
        )
        self._polling_thread.start()
        logger.info("Started background multi-profile mail polling thread.")

    def stop_polling(self) -> None:
        self._stop_event.set()
        if self._polling_thread and self._polling_thread.is_alive():
            self._polling_thread.join(timeout=2.0)
        logger.info("Stopped background mail polling thread.")

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                active = self.get_active_profile()
                now = time.time()
                poll_all = bool(self.config.get("poll_all_profiles", True))
                bg_interval = 5.0 if self.is_high_alert_active() else 15.0

                if poll_all and (now - self._last_background_poll_at) >= bg_interval:
                    self._last_background_poll_at = now
                    self._poll_all_once()
                elif active:
                    self._poll_profiles([active])
            except Exception as ex:
                logger.warning("Polling loop error: %s", ex)

            sleep_interval = 1.5 if self.is_high_alert_active() else 5.0
            steps = int(sleep_interval / 0.25)
            for _ in range(steps):
                if self._stop_event.is_set():
                    break
                time.sleep(0.25)

    def _poll_all_once(self) -> None:
        profiles = self.config.get_profiles()
        if not profiles:
            active = self.get_active_profile()
            if active:
                profiles = [active]
        self._poll_profiles(profiles)

    def _poll_profiles(self, profiles: List[Dict[str, Any]]) -> None:
        """Poll a list of profiles efficiently, batching IMAP and Cloudflare Worker queries."""
        imap_groups: Dict[str, List[Dict[str, Any]]] = {}
        cfw_groups: Dict[str, List[Dict[str, Any]]] = {}

        for prof in profiles:
            provider = prof.get("provider", "mail_tm")
            try:
                if provider == "mail_tm":
                    msgs = self.mail_tm.fetch_messages(prof, self._seen_ids)
                    for raw_msg in msgs:
                        self._ingest_raw_message(prof, raw_msg)
                elif provider == "temp_mail_io":
                    msgs = self.temp_mail_io.fetch_messages(prof, self._seen_ids)
                    for raw_msg in msgs:
                        self._ingest_raw_message(prof, raw_msg)
                elif provider == "inboxes_com":
                    msgs = self.inboxes_com.fetch_messages(prof, self._seen_ids)
                    for raw_msg in msgs:
                        self._ingest_raw_message(prof, raw_msg)
                elif provider == "tempmail_plus":
                    msgs = self.tempmail_plus.fetch_messages(prof, self._seen_ids)
                    for raw_msg in msgs:
                        self._ingest_raw_message(prof, raw_msg)
                elif provider == "harakirimail":
                    msgs = self.harakirimail.fetch_messages(prof, self._seen_ids)
                    for raw_msg in msgs:
                        self._ingest_raw_message(prof, raw_msg)
                elif provider == "guerrillamail":
                    msgs = self.guerrillamail.fetch_messages(prof, self._seen_ids)
                    for raw_msg in msgs:
                        self._ingest_raw_message(prof, raw_msg)
                elif provider == "maildrop":
                    msgs = self.maildrop.fetch_messages(prof, self._seen_ids)
                    for raw_msg in msgs:
                        self._ingest_raw_message(prof, raw_msg)
                elif provider == "tempmail_lol":
                    api_key = self.config.get_provider_key("tempmail_lol")
                    if api_key:
                        msgs = self.tempmail_lol.fetch_messages(prof, api_key, self._seen_ids)
                        for raw_msg in msgs:
                            self._ingest_raw_message(prof, raw_msg)
                elif provider in ("imap", "duckduckgo", "simplelogin", "addy_io"):
                    imap_id = (prof.get("credentials") or {}).get("imap_account_id")
                    if imap_id:
                        imap_groups.setdefault(imap_id, []).append(prof)
                elif provider == "cloudflare_worker":
                    w_id = (prof.get("credentials") or {}).get("worker_id")
                    if w_id:
                        cfw_groups.setdefault(w_id, []).append(prof)
            except Exception as ex:
                logger.warning("Error polling profile %s (%s): %s", prof.get("address"), provider, ex)

        for imap_id, prof_list in imap_groups.items():
            imap_cfg = self.config.get_imap_account(imap_id)
            if not imap_cfg:
                continue
            try:
                items, new_uid = ImapCatchAllProvider.fetch_messages(imap_cfg, prof_list, self._seen_ids)
                if new_uid > int(imap_cfg.get("last_uid", 0) or 0):
                    self.config.update_imap_last_uid(imap_id, new_uid)
                for prof, raw_msg in items:
                    self._ingest_raw_message(prof, raw_msg)
            except Exception as ex:
                logger.warning("IMAP poll error (%s): %s", imap_cfg.get("email"), ex)

        for w_id, prof_list in cfw_groups.items():
            w_cfg = self.config.get_cloudflare_worker(w_id)
            if not w_cfg:
                continue
            try:
                items = self.cloudflare.fetch_messages(w_cfg, prof_list, self._seen_ids)
                for prof, raw_msg in items:
                    self._ingest_raw_message(prof, raw_msg)
            except Exception as ex:
                logger.warning("Cloudflare Worker poll error (%s): %s", w_cfg.get("name"), ex)

    def _ingest_raw_message(self, profile: Dict[str, Any], raw_msg: Dict[str, Any]) -> None:
        """Extract OTP/links, persist to inbox, and dispatch listener notifications."""
        user_prefix = (profile.get("address") or "").split("@")[0]
        parsed = otp_extractor.extract_verification_data(
            subject=raw_msg.get("subject", ""),
            text_body=raw_msg.get("text", ""),
            html_body=raw_msg.get("html", ""),
            sender=raw_msg.get("sender", ""),
            user_email_prefix=user_prefix,
        )

        msg_record = {
            "id": raw_msg.get("raw_id") or f"msg_{uuid.uuid4().hex[:10]}",
            "profile_id": profile.get("id"),
            "profile_label": profile.get("label") or "Inbox",
            "category": profile.get("category") or "disposable",
            "recipient": raw_msg.get("recipient") or profile.get("address", ""),
            "sender": parsed["sender"],
            "subject": parsed["subject"],
            "otp": parsed["otp"],
            "verify_url": parsed["verify_url"],
            "links": parsed.get("links", []),
            "snippet": parsed["snippet"],
            "full_text": parsed["full_text"],
            "received_at": raw_msg.get("received_at") or time.strftime("%Y-%m-%d %H:%M:%S"),
        }

        self.config.add_inbox_message(msg_record)
        is_otp = bool(parsed["otp"])
        for listener in list(self._on_new_message_callbacks):
            try:
                listener(msg_record, is_otp)
            except Exception as ex:
                logger.error("Error in message callback listener: %s", ex)
