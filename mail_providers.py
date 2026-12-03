"""GhostMail Tray - Modular Multi-Provider & Custom-Domain Email Backends.

Implements unified email provisioning and polling across:
1. Mail.tm (https://api.mail.tm) - private JWT accounts, custom usernames & active domains
2. GuerrillaMail (https://api.guerrillamail.com/ajax.php) - keyless multi-domain aliases & custom usernames
3. Maildrop.cc (https://api.maildrop.cc/graphql) - keyless GraphQL custom usernames @maildrop.cc
4. TempMail.lol (https://api.tempmail.lol/v2) - optional free API-key provider
5. Privacy Alias Relays (SimpleLogin, Addy.io, DuckDuckGo @duck.com) - unblocked forwarding aliases
6. IMAP Catch-All, Gmail Dot-Trick & +Aliases (stdlib imaplib + email) - custom domains via
   Cloudflare Email Routing / ImprovMX / ForwardEmail and clean Gmail dot variants
7. Cloudflare Email Worker (optional HTTP JSON inbox for serverless custom domain catch-all)
"""

import os
import re
import ssl
import time
import email
import imaplib
import itertools
import random
import string
import logging
import threading
from email import policy
from email.utils import getaddresses, parseaddr
from typing import Any, Dict, List, Optional, Set, Tuple
import requests

logger = logging.getLogger("GhostMail.Providers")

MAIL_TM_BASE = "https://api.mail.tm"
GUERRILLA_BASE = "https://api.guerrillamail.com/ajax.php"
MAILDROP_GQL = "https://api.maildrop.cc/graphql"
TEMPMAIL_LOL_BASE = "https://api.tempmail.lol/v2"
TEMPMAIL_IO_BASE = "https://api.internal.temp-mail.io/api/v3"
INBOXES_COM_BASE = "https://inboxes.com/api/v2"
TEMPMAIL_PLUS_BASE = "https://tempmail.plus/api"
HARAKIRIMAIL_BASE = "https://harakirimail.com/api/v1"
DUCKDUCKGO_EMAIL_URL = "https://quack.duckduckgo.com/api/email/addresses"
DUCKDUCKGO_AUTH_URL = "https://quack.duckduckgo.com/api/auth/login"
SIMPLELOGIN_BASE = "https://app.simplelogin.io"
ADDY_IO_BASE = "https://app.addy.io/api/v1"
DISPOSABLE_BLOCKLIST_URL = (
    "https://raw.githubusercontent.com/disposable-email-domains/"
    "disposable-email-domains/main/disposable_email_blocklist.conf"
)

GUERRILLAMAIL_DOMAINS: List[str] = [
    "guerrillamail.com",
    "sharklasers.com",
    "grr.la",
    "guerrillamailblock.com",
    "guerrillamail.net",
    "guerrillamail.org",
    "guerrillamail.de",
    "pokemail.net",
    "spam4.me",
]

# Live-MX verified domain fallbacks for Temp-Mail.io, Inboxes.com (GetNada), TempMail.Plus & Harakirimail
TEMPMAIL_IO_FALLBACK_DOMAINS: List[str] = [
    "bwmyga.com",
    "lnovic.com",
    "ruutukf.com",
    "gmeenramy.com",
    "olipii.com",
    "ooynib.com",
    "tanpony.com",
]

INBOXES_COM_FALLBACK_DOMAINS: List[str] = [
    "blondmail.com",
    "chapsmail.com",
    "clowmail.com",
    "dropjar.com",
    "fivermail.com",
    "getairmail.com",
    "getmule.com",
    "getnada.com",
    "gimpmail.com",
    "givmail.com",
    "guysmail.com",
    "inboxbear.com",
    "replyloop.com",
    "robot-mail.com",
    "tafmail.com",
    "temptami.com",
    "tupmail.com",
    "vomoto.com",
]

# Excludes intopwa.com and tofeat.com which lacked DNS MX records during live verification
TEMPMAIL_PLUS_DOMAINS: List[str] = [
    "mailto.plus",
    "fexpost.com",
    "fexbox.org",
    "fexbox.ru",
    "mailbox.in.ua",
    "rover.info",
    "chitthi.in",
    "fextemp.com",
    "any.pink",
    "merepost.com",
    "inpwa.com",
]

# Known public disposable domains (supplemented dynamically by cached GitHub blocklist)
SEED_DISPOSABLE_DOMAINS: Set[str] = {
    *GUERRILLAMAIL_DOMAINS,
    *TEMPMAIL_IO_FALLBACK_DOMAINS,
    *INBOXES_COM_FALLBACK_DOMAINS,
    *TEMPMAIL_PLUS_DOMAINS,
    "harakirimail.com",
    "maildrop.cc",
    "euploading.com",
    "fldubai.com",
    "tempmail.lol",
    "mailinator.com",
    "yopmail.com",
    "10minutemail.com",
    "temp-mail.org",
    "temp-mail.io",
    "trashmail.com",
}

CONSUMER_TRUSTED_DOMAINS: Set[str] = {
    "gmail.com",
    "googlemail.com",
    "outlook.com",
    "hotmail.com",
    "live.com",
    "msn.com",
    "yahoo.com",
    "ymail.com",
    "icloud.com",
    "me.com",
    "mac.com",
    "proton.me",
    "protonmail.com",
    "pm.me",
    "zoho.com",
    "gmx.com",
    "fastmail.com",
    "aol.com",
}

RELAY_TRUSTED_DOMAINS: Set[str] = {
    "duck.com",
    "mozmail.com",
    "simplelogin.com",
    "simplelogin.co",
    "aleeas.com",
    "slmail.me",
    "8alias.com",
    "dralias.com",
    "passinbox.com",
    "passmail.net",
    "passfwd.com",
    "anonaddy.me",
    "anonaddy.com",
    "addy.io",
}

_BLOCKLIST_LOCK = threading.Lock()
_CACHED_DISPOSABLE_DOMAINS: Optional[Set[str]] = None

IMAP_PRESETS: Dict[str, Dict[str, Any]] = {
    "Gmail (App Password)": {"host": "imap.gmail.com", "port": 993, "use_ssl": True},
    "Outlook / Hotmail": {"host": "outlook.office365.com", "port": 993, "use_ssl": True},
    "Yahoo Mail (App Password)": {"host": "imap.mail.yahoo.com", "port": 993, "use_ssl": True},
    "Zoho Mail": {"host": "imap.zoho.com", "port": 993, "use_ssl": True},
    "GMX Mail": {"host": "imap.gmx.com", "port": 993, "use_ssl": True},
    "Fastmail": {"host": "imap.fastmail.com", "port": 993, "use_ssl": True},
    "Custom IMAP Server": {"host": "", "port": 993, "use_ssl": True},
}

_FIRST_NAMES = [
    "alex", "jordan", "taylor", "morgan", "casey", "riley", "avery", "quinn",
    "cameron", "parker", "logan", "jamie", "blake", "hayden", "rowan", "skyler",
    "devon", "elliot", "harper", "kendall", "drew", "reese", "charlie", "sam",
]
_LAST_NAMES = [
    "reed", "miller", "bennett", "brooks", "hayes", "cooper", "foster", "ward",
    "price", "ellis", "kelly", "turner", "morgan", "scott", "park", "chen",
    "patel", "wright", "clark", "adams", "cole", "lane", "ross", "bell",
]
_WORK_TAGS = [
    "contact", "hello", "work", "dev", "ops", "admin", "team", "desk", "billing", "office",
]


def _default_blocklist_cache_path() -> str:
    return os.path.expanduser(os.path.join("~", ".ghostmail_tray", "disposable_blocklist.txt"))


def load_cached_disposable_domains(cache_path: Optional[str] = None) -> Set[str]:
    """Load seeded plus locally cached public disposable domains."""
    global _CACHED_DISPOSABLE_DOMAINS
    with _BLOCKLIST_LOCK:
        if _CACHED_DISPOSABLE_DOMAINS is not None and cache_path is None:
            return set(_CACHED_DISPOSABLE_DOMAINS)

    domains = set(SEED_DISPOSABLE_DOMAINS)
    path = cache_path or _default_blocklist_cache_path()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    item = line.strip().lower()
                    if item and not item.startswith("#") and "." in item:
                        domains.add(item)
        except Exception as ex:
            logger.debug("Could not read blocklist cache (%s): %s", path, ex)

    if cache_path is None:
        with _BLOCKLIST_LOCK:
            _CACHED_DISPOSABLE_DOMAINS = domains
    return set(domains)


def refresh_disposable_blocklist_cache(
    cache_path: Optional[str] = None,
    max_age_seconds: float = 86400.0,
) -> bool:
    """Download public disposable-email-domains list in background if stale."""
    global _CACHED_DISPOSABLE_DOMAINS
    path = cache_path or _default_blocklist_cache_path()
    try:
        if os.path.exists(path):
            age = time.time() - os.path.getmtime(path)
            if age < max_age_seconds:
                return False

        resp = requests.get(DISPOSABLE_BLOCKLIST_URL, timeout=10.0)
        if resp.status_code != 200 or len(resp.text) < 1000:
            return False

        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(resp.text)
        os.replace(tmp, path)

        if cache_path is None:
            with _BLOCKLIST_LOCK:
                _CACHED_DISPOSABLE_DOMAINS = None
        load_cached_disposable_domains(cache_path)
        logger.info("Refreshed disposable domain blocklist cache (%s)", path)
        return True
    except Exception as ex:
        logger.debug("Blocklist cache refresh skipped: %s", ex)
        return False


def is_known_disposable_domain(domain: str, cache_path: Optional[str] = None) -> bool:
    """Return True if domain (or a parent domain) appears on disposable blocklists."""
    dom = sanitize_domain(domain)
    if not dom:
        return False
    blocklist = load_cached_disposable_domains(cache_path)
    if dom in blocklist:
        return True
    parts = dom.split(".")
    for i in range(1, len(parts) - 1):
        parent = ".".join(parts[i:])
        if parent in blocklist:
            return True
    return False


def is_gmail_address(address: str, imap_host: str = "") -> bool:
    """Return True if address uses Gmail / Googlemail or a Gmail IMAP host."""
    dom = sanitize_domain(address)
    if dom in ("gmail.com", "googlemail.com"):
        return True
    return "imap.gmail.com" in (imap_host or "").lower() and dom == ""


def canonical_gmail_local(local_part: str) -> str:
    """Return Gmail canonical username (strips +tag and removes all dots)."""
    base = (local_part or "").strip().lower().split("@", 1)[0]
    base = base.split("+", 1)[0]
    return base.replace(".", "")


def _apply_dot_positions(canonical: str, dot_positions: Tuple[int, ...]) -> str:
    """Insert dots AFTER the 0-based character indices in dot_positions."""
    pos_set = set(dot_positions)
    chars: List[str] = []
    for idx, ch in enumerate(canonical):
        chars.append(ch)
        if idx in pos_set:
            chars.append(".")
    return "".join(chars)


def validate_gmail_dot_local(base_email: str, candidate_local: str) -> Tuple[bool, str, str]:
    """Validate that candidate_local is a deliverable Gmail dot-trick local part for base_email.

    Returns (ok, normalized_local, error_message).
    """
    if "@" not in (base_email or ""):
        return False, "", "Base Gmail address is invalid."
    base_local = base_email.split("@", 1)[0].strip().lower()
    canon_base = canonical_gmail_local(base_local)

    cleaned = (candidate_local or "").strip().lower()
    if "@" in cleaned:
        cleaned = cleaned.split("@", 1)[0]
    if "+" in cleaned:
        return False, "", "Do not include '+' in Gmail Dot-Trick mode (strict sites like Medium reject '+')."
    if cleaned.startswith(".") or cleaned.endswith(".") or ".." in cleaned:
        return False, "", "Dots cannot appear at the start, end, or consecutively ('..')."
    if not re.fullmatch(r"[a-z0-9.]+", cleaned):
        return False, "", "Only letters, digits, and dots are allowed in Gmail Dot-Trick usernames."
    if cleaned.replace(".", "") != canon_base:
        example = _apply_dot_positions(canon_base, (len(canon_base) // 2 - 1,)) if len(canon_base) >= 2 else canon_base
        return False, "", (
            f"Gmail Dot-Trick must keep exact letters '{canon_base}' with dots added "
            f"(e.g. '{example}')."
        )
    return True, cleaned, ""


def generate_gmail_dot_variant(
    base_email: str,
    existing_addresses: Optional[Set[str]] = None,
    domain_override: Optional[str] = None,
) -> str:
    """Generate a natural-looking, unused Gmail Dot-Trick local-part for base_email.

    Prioritizes realistic 1-dot and 2-dot splits before higher dot counts so the address
    passes both disposable blocklists and strict regex/anti-spam heuristics.
    """
    if "@" not in (base_email or ""):
        raise ValueError("A valid base Gmail address is required.")
    base_local, base_dom = base_email.strip().lower().split("@", 1)
    target_dom = sanitize_domain(domain_override or base_dom) or "gmail.com"
    canon = canonical_gmail_local(base_local)
    if len(canon) < 2:
        raise ValueError("Gmail username needs at least 2 characters to generate dot variants.")

    used = {str(a).strip().lower() for a in (existing_addresses or set()) if a}
    # Never regenerate the exact raw unmodified address as the first choice if others exist
    used.add(f"{canon}@{target_dom}")
    used.add(base_email.strip().lower())

    gaps = list(range(len(canon) - 1))
    mid = len(canon) // 2 - 1

    # Prioritize 1-dot splits sorted by naturalness (middle first), then 2-dot and 3-dot splits
    for dot_count in (1, 2, 3):
        if dot_count > len(gaps):
            continue
        if dot_count == 1:
            candidates = [(g,) for g in sorted(gaps, key=lambda idx: abs(idx - mid))]
        else:
            candidates = []
            # Cap deterministic enumeration to keep latency < 2ms for very long usernames
            for combo in itertools.islice(itertools.combinations(gaps, dot_count), 350):
                candidates.append(combo)
            random.shuffle(candidates)

        for combo in candidates:
            local = _apply_dot_positions(canon, combo)
            addr = f"{local}@{target_dom}"
            if addr not in used:
                return local

    # Random bitmask fallback for long usernames after deterministic pool exhaustion
    for _ in range(80):
        mask = random.randint(1, (1 << len(gaps)) - 1)
        combo = tuple(idx for idx in gaps if mask & (1 << idx))
        if not combo:
            continue
        local = _apply_dot_positions(canon, combo)
        addr = f"{local}@{target_dom}"
        if addr not in used:
            return local

    # Exhausted all unique variants on this base -> pick any valid random split
    fallback_pos = (random.choice(gaps),)
    return _apply_dot_positions(canon, fallback_pos)


def assess_email_acceptance(
    address: str,
    provider: str = "",
    mode: str = "",
    cache_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Classify an email address's likelihood of passing strict website validators."""
    addr = (address or "").strip().lower()
    if "@" not in addr:
        return {
            "tier": "low",
            "badge": "No Active Email",
            "reason": "Select or create an email profile.",
            "is_blocklisted": False,
            "has_plus": False,
        }

    local, dom = addr.split("@", 1)
    dom = sanitize_domain(dom)
    has_plus = "+" in local
    disposable_hit = (
        provider in (
            "mail_tm",
            "guerrillamail",
            "maildrop",
            "tempmail_lol",
            "temp_mail_io",
            "inboxes_com",
            "tempmail_plus",
            "harakirimail",
        )
        or is_known_disposable_domain(dom, cache_path)
    )

    if disposable_hit:
        return {
            "tier": "low",
            "badge": "Disposable Blocklist Risk",
            "reason": (
                f"'{dom}' is on public disposable-email blocklists. Strict websites "
                "(e.g. Medium) often show 'Invalid email supplied'. Use Gmail Dot-Trick, "
                "a Privacy Relay, or your Custom Domain."
            ),
            "is_blocklisted": True,
            "has_plus": has_plus,
        }

    if has_plus or mode == "plus_alias":
        return {
            "tier": "medium",
            "badge": "Strict-Form Warning (+Alias)",
            "reason": (
                "Domain is trusted, but '+' subaddresses are rejected by websites with strict "
                "email filters (like Medium). Switch to Gmail Dot-Trick or a Custom Domain."
            ),
            "is_blocklisted": False,
            "has_plus": True,
        }

    if dom in RELAY_TRUSTED_DOMAINS or provider in ("duckduckgo", "simplelogin", "addy_io"):
        return {
            "tier": "high",
            "badge": "High Acceptance (Unblocked Privacy Relay)",
            "reason": f"'{dom}' is not on disposable blocklists, hides your real email, and contains no '+'.",
            "is_blocklisted": False,
            "has_plus": False,
        }

    if dom in CONSUMER_TRUSTED_DOMAINS or mode in ("dot_alias", "googlemail_dot"):
        return {
            "tier": "high",
            "badge": "High Acceptance (Clean Real Domain)",
            "reason": (
                f"Real @{dom} address with no '+' sign. Passes disposable blocklists and strict "
                "regex checks."
            ),
            "is_blocklisted": False,
            "has_plus": False,
        }

    # Private/custom domain not present on disposable blocklist
    return {
        "tier": "high",
        "badge": "High Acceptance (Custom Domain)",
        "reason": f"Private domain '{dom}' is clean and passes disposable blocklists universally.",
        "is_blocklisted": False,
        "has_plus": False,
    }


def generate_random_string(length: int, chars: str = string.ascii_lowercase + string.digits) -> str:
    """Generate a random alphanumeric string."""
    return "".join(random.choices(chars, k=length))


def generate_username(style: str = "random") -> str:
    """Generate a username matching the requested style ('random', 'personal', 'work')."""
    style = (style or "random").lower()
    if style == "personal":
        first = random.choice(_FIRST_NAMES)
        last = random.choice(_LAST_NAMES)
        suffix = random.randint(10, 999)
        return f"{first}.{last}{suffix}"
    if style == "work":
        first = random.choice(_FIRST_NAMES)
        tag = random.choice(_WORK_TAGS)
        suffix = random.randint(10, 99)
        return f"{first}.{tag}{suffix}"
    return generate_random_string(8)


def sanitize_username(raw: str) -> str:
    """Normalize a user-provided local-part to valid safe email characters."""
    cleaned = raw.strip().lower()
    if "@" in cleaned:
        cleaned = cleaned.split("@", 1)[0]
    cleaned = re.sub(r"\s+", ".", cleaned)
    cleaned = re.sub(r"[^a-z0-9._+-]", "", cleaned)
    cleaned = cleaned.strip(".-")
    return cleaned


def sanitize_domain(raw: str) -> str:
    """Normalize a domain string."""
    cleaned = raw.strip().lower()
    if "@" in cleaned:
        cleaned = cleaned.split("@", 1)[1]
    cleaned = cleaned.strip("./ ")
    return cleaned


def extract_email_addresses_from_header(header_val: str) -> List[str]:
    """Extract normalized lowercase email addresses from an RFC822 header string."""
    if not header_val:
        return []
    pairs = getaddresses([header_val])
    return [addr.strip().lower() for _, addr in pairs if addr and "@" in addr]


def parse_rfc822_message(raw_bytes_or_str: Any) -> Dict[str, Any]:
    """Parse raw RFC822 MIME email into subject, sender, recipients, text, html, date."""
    if isinstance(raw_bytes_or_str, bytes):
        msg = email.message_from_bytes(raw_bytes_or_str, policy=policy.default)
    else:
        msg = email.message_from_string(str(raw_bytes_or_str), policy=policy.default)

    subject = str(msg.get("Subject", "") or "")
    from_raw = str(msg.get("From", "") or "")
    disp_name, from_addr = parseaddr(from_raw)
    sender: Any = {"name": disp_name, "address": from_addr} if from_addr else from_raw

    # Collect alias/original routing headers BEFORE Delivered-To so Gmail dot-tricks and forwarded
    # custom domains match the dialed alias before falling back to the base mailbox address.
    recipient_addrs: List[str] = []
    for hdr in (
        "X-Original-To",
        "X-AnonAddy-Original-To",
        "Envelope-To",
        "X-Forwarded-To",
        "To",
        "Cc",
        "X-AnonAddy-Original-Cc",
        "Delivered-To",
    ):
        for val in msg.get_all(hdr, []):
            recipient_addrs.extend(extract_email_addresses_from_header(str(val)))

    # Inspect Received 'for <addr>' clauses as fallback
    for rec in msg.get_all("Received", []):
        for m in re.findall(r"\bfor\s+<([^<>@\s]+@[^<>@\s]+)>", str(rec), re.IGNORECASE):
            recipient_addrs.append(m.strip().lower())

    seen_rcpt: Set[str] = set()
    unique_rcpts: List[str] = []
    for r in recipient_addrs:
        if r not in seen_rcpt:
            seen_rcpt.add(r)
            unique_rcpts.append(r)

    reply_hints: List[str] = []
    for hdr in ("Reply-To", "From", "X-SimpleLogin-Original-From"):
        for val in msg.get_all(hdr, []):
            reply_hints.extend(extract_email_addresses_from_header(str(val)))

    text_parts: List[str] = []
    html_parts: List[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            disp = str(part.get_content_disposition() or "").lower()
            if disp == "attachment":
                continue
            ctype = part.get_content_type()
            try:
                content = part.get_content()
            except Exception:
                payload = part.get_payload(decode=True)
                content = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload or "")
            if ctype == "text/plain":
                text_parts.append(str(content))
            elif ctype == "text/html":
                html_parts.append(str(content))
    else:
        ctype = msg.get_content_type()
        try:
            content = msg.get_content()
        except Exception:
            payload = msg.get_payload(decode=True)
            content = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload or "")
        if ctype == "text/html":
            html_parts.append(str(content))
        else:
            text_parts.append(str(content))

    return {
        "subject": subject,
        "sender": sender,
        "recipients": unique_rcpts,
        "reply_hints": reply_hints,
        "text": "\n".join(text_parts).strip(),
        "html": "\n".join(html_parts).strip(),
        "date": str(msg.get("Date", "") or ""),
    }


class MailTmProvider:
    """Mail.tm REST API backend with domain caching and HTTP 429 retry backoff."""

    PROVIDER_ID = "mail_tm"

    def __init__(self, session: requests.Session):
        self.session = session
        self._cached_domains: List[str] = []
        self._domains_cached_at: float = 0.0

    def list_domains(self, force_refresh: bool = False) -> List[str]:
        now = time.time()
        if not force_refresh and self._cached_domains and (now - self._domains_cached_at) < 300:
            return list(self._cached_domains)

        last_err: Optional[Exception] = None
        for attempt in range(3):
            try:
                resp = self.session.get(f"{MAIL_TM_BASE}/domains?page=1", timeout=8.0)
                if resp.status_code == 429:
                    time.sleep(1.2 * (attempt + 1))
                    continue
                resp.raise_for_status()
                members = resp.json().get("hydra:member", [])
                domains = [m.get("domain") for m in members if m.get("domain") and m.get("isActive", True)]
                if not domains:
                    domains = [m.get("domain") for m in members if m.get("domain")]
                if domains:
                    self._cached_domains = domains
                    self._domains_cached_at = time.time()
                    return list(domains)
            except Exception as ex:
                last_err = ex
                time.sleep(0.5)

        if self._cached_domains:
            return list(self._cached_domains)
        if last_err:
            raise last_err
        raise RuntimeError("No active domains returned by Mail.tm")

    def create_inbox(
        self,
        username: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> Dict[str, Any]:
        domains = self.list_domains()
        chosen_domain = sanitize_domain(domain) if domain else domains[0]
        if chosen_domain not in domains:
            chosen_domain = domains[0]

        custom_requested = bool(username and sanitize_username(username))
        max_attempts = 2 if custom_requested else 4

        for attempt in range(max_attempts):
            uname = sanitize_username(username) if custom_requested else generate_random_string(8)
            if not uname:
                uname = generate_random_string(8)
            password = generate_random_string(12, string.ascii_letters + string.digits + "!@#$%")
            address = f"{uname}@{chosen_domain}"

            create_resp = self.session.post(
                f"{MAIL_TM_BASE}/accounts",
                json={"address": address, "password": password},
                timeout=10.0,
            )

            if create_resp.status_code == 422:
                if custom_requested:
                    raise ValueError(f"Address '{address}' is already taken on Mail.tm. Choose another username.")
                time.sleep(0.2)
                continue

            if create_resp.status_code == 429:
                wait_time = 1.5 * (attempt + 1)
                logger.warning("Mail.tm rate limit (HTTP 429). Backing off %.1fs...", wait_time)
                time.sleep(wait_time)
                continue

            create_resp.raise_for_status()
            account_id = create_resp.json().get("id")

            token_resp = self.session.post(
                f"{MAIL_TM_BASE}/token",
                json={"address": address, "password": password},
                timeout=10.0,
            )
            token_resp.raise_for_status()
            jwt_token = token_resp.json().get("token")

            return {
                "provider": self.PROVIDER_ID,
                "address": address,
                "username": uname,
                "domain": chosen_domain,
                "credentials": {
                    "account_id": account_id,
                    "password": password,
                    "jwt_token": jwt_token,
                },
            }

        raise RuntimeError("Failed to provision account on Mail.tm after multiple attempts.")

    def verify_account(self, profile: Dict[str, Any]) -> bool:
        creds = profile.get("credentials") or {}
        token = creds.get("jwt_token")
        address = profile.get("address")
        password = creds.get("password")
        if not token or not address:
            return False
        try:
            resp = self.session.get(
                f"{MAIL_TM_BASE}/me",
                headers={"Authorization": f"Bearer {token}"},
                timeout=6.0,
            )
            if resp.status_code == 200:
                return True
            if resp.status_code == 401 and password:
                tok_resp = self.session.post(
                    f"{MAIL_TM_BASE}/token",
                    json={"address": address, "password": password},
                    timeout=6.0,
                )
                if tok_resp.status_code == 200:
                    creds["jwt_token"] = tok_resp.json()["token"]
                    return True
            return False
        except Exception:
            return False

    def fetch_messages(self, profile: Dict[str, Any], seen_ids: Set[str]) -> List[Dict[str, Any]]:
        creds = profile.get("credentials") or {}
        token = creds.get("jwt_token")
        if not token:
            return []

        headers = {"Authorization": f"Bearer {token}"}
        resp = self.session.get(f"{MAIL_TM_BASE}/messages?page=1", headers=headers, timeout=8.0)

        if resp.status_code == 401 and creds.get("password"):
            tok_resp = self.session.post(
                f"{MAIL_TM_BASE}/token",
                json={"address": profile["address"], "password": creds["password"]},
                timeout=8.0,
            )
            if tok_resp.status_code == 200:
                new_token = tok_resp.json()["token"]
                creds["jwt_token"] = new_token
                headers["Authorization"] = f"Bearer {new_token}"
                resp = self.session.get(f"{MAIL_TM_BASE}/messages?page=1", headers=headers, timeout=8.0)
            else:
                return []

        if resp.status_code != 200:
            return []

        members = resp.json().get("hydra:member", [])
        results: List[Dict[str, Any]] = []
        for summary in reversed(members):
            msg_id = summary.get("id")
            dedupe_id = f"mail_tm:{profile.get('id')}:{msg_id}"
            if not msg_id or dedupe_id in seen_ids:
                continue
            seen_ids.add(dedupe_id)

            try:
                full_resp = self.session.get(f"{MAIL_TM_BASE}/messages/{msg_id}", headers=headers, timeout=10.0)
                if full_resp.status_code != 200:
                    continue
                full_data = full_resp.json()
                html_raw = full_data.get("html", "")
                if isinstance(html_raw, list):
                    html_body = "\n".join(html_raw)
                elif isinstance(html_raw, str):
                    html_body = html_raw
                else:
                    html_body = ""

                results.append({
                    "raw_id": dedupe_id,
                    "subject": full_data.get("subject", "") or "",
                    "sender": full_data.get("from", {}),
                    "text": full_data.get("text", "") or "",
                    "html": html_body,
                    "received_at": full_data.get("createdAt") or time.strftime("%Y-%m-%d %H:%M:%S"),
                    "recipient": profile.get("address", ""),
                })
            except Exception as ex:
                logger.warning("Mail.tm message fetch failed (%s): %s", msg_id, ex)

        return results

    def delete_account(self, profile: Dict[str, Any]) -> None:
        creds = profile.get("credentials") or {}
        account_id = creds.get("account_id")
        jwt_token = creds.get("jwt_token")
        if not account_id or not jwt_token:
            return
        try:
            resp = self.session.delete(
                f"{MAIL_TM_BASE}/accounts/{account_id}",
                headers={"Authorization": f"Bearer {jwt_token}"},
                timeout=8.0,
            )
            logger.info("Burned Mail.tm inbox (%s) -> HTTP %s", account_id, resp.status_code)
        except Exception as ex:
            logger.warning("Failed to delete Mail.tm inbox (%s): %s", account_id, ex)


class GuerrillaMailProvider:
    """GuerrillaMail JSON API backend supporting custom usernames & 9 alias domains."""

    PROVIDER_ID = "guerrillamail"

    def __init__(self, session: requests.Session):
        self.session = session

    def list_domains(self) -> List[str]:
        return list(GUERRILLAMAIL_DOMAINS)

    def create_inbox(
        self,
        username: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> Dict[str, Any]:
        chosen_domain = sanitize_domain(domain) if domain else GUERRILLAMAIL_DOMAINS[0]
        if chosen_domain not in GUERRILLAMAIL_DOMAINS:
            chosen_domain = GUERRILLAMAIL_DOMAINS[0]

        uname = sanitize_username(username) if username else generate_random_string(9)
        if not uname:
            uname = generate_random_string(9)

        init_resp = self.session.get(
            GUERRILLA_BASE,
            params={"f": "get_email_address", "lang": "en"},
            headers={"User-Agent": "GhostMailTray/2.0"},
            timeout=10.0,
        )
        init_resp.raise_for_status()
        sid_token = init_resp.json().get("sid_token")

        set_resp = self.session.get(
            GUERRILLA_BASE,
            params={"f": "set_email_user", "email_user": uname, "lang": "en", "sid_token": sid_token},
            headers={"User-Agent": "GhostMailTray/2.0"},
            timeout=10.0,
        )
        set_resp.raise_for_status()
        set_data = set_resp.json()
        sid_token = set_data.get("sid_token") or sid_token
        actual_addr = set_data.get("email_addr") or f"{uname}@guerrillamailblock.com"
        actual_user = actual_addr.split("@", 1)[0]

        return {
            "provider": self.PROVIDER_ID,
            "address": f"{actual_user}@{chosen_domain}",
            "username": actual_user,
            "domain": chosen_domain,
            "credentials": {
                "sid_token": sid_token,
                "email_user": actual_user,
                "alias": set_data.get("alias", ""),
            },
        }

    def _refresh_session(self, creds: Dict[str, Any]) -> Optional[str]:
        email_user = creds.get("email_user")
        if not email_user:
            return None
        init_resp = self.session.get(
            GUERRILLA_BASE,
            params={"f": "get_email_address", "lang": "en"},
            headers={"User-Agent": "GhostMailTray/2.0"},
            timeout=8.0,
        )
        if init_resp.status_code != 200:
            return None
        sid = init_resp.json().get("sid_token")
        set_resp = self.session.get(
            GUERRILLA_BASE,
            params={"f": "set_email_user", "email_user": email_user, "lang": "en", "sid_token": sid},
            headers={"User-Agent": "GhostMailTray/2.0"},
            timeout=8.0,
        )
        if set_resp.status_code == 200:
            new_sid = set_resp.json().get("sid_token") or sid
            creds["sid_token"] = new_sid
            return new_sid
        return None

    def fetch_messages(self, profile: Dict[str, Any], seen_ids: Set[str]) -> List[Dict[str, Any]]:
        creds = profile.get("credentials") or {}
        sid_token = creds.get("sid_token")
        if not sid_token:
            sid_token = self._refresh_session(creds)
        if not sid_token:
            return []

        resp = self.session.get(
            GUERRILLA_BASE,
            params={"f": "check_email", "seq": "0", "sid_token": sid_token},
            headers={"User-Agent": "GhostMailTray/2.0"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        if "list" not in data:
            new_sid = self._refresh_session(creds)
            if not new_sid:
                return []
            sid_token = new_sid
            resp = self.session.get(
                GUERRILLA_BASE,
                params={"f": "check_email", "seq": "0", "sid_token": sid_token},
                headers={"User-Agent": "GhostMailTray/2.0"},
                timeout=8.0,
            )
            if resp.status_code != 200:
                return []
            data = resp.json()

        msg_list = data.get("list", [])
        results: List[Dict[str, Any]] = []
        for summary in reversed(msg_list):
            mail_id = str(summary.get("mail_id", ""))
            if not mail_id:
                continue
            # Ignore GuerrillaMail's default synthetic welcome notice
            if (
                summary.get("mail_from") == "no-reply@guerrillamail.com"
                and int(summary.get("mail_timestamp") or 0) == 0
            ):
                continue

            dedupe_id = f"guerrillamail:{profile.get('id')}:{mail_id}"
            if dedupe_id in seen_ids:
                continue
            seen_ids.add(dedupe_id)

            try:
                f_resp = self.session.get(
                    GUERRILLA_BASE,
                    params={"f": "fetch_email", "email_id": mail_id, "sid_token": sid_token},
                    headers={"User-Agent": "GhostMailTray/2.0"},
                    timeout=10.0,
                )
                if f_resp.status_code != 200:
                    continue
                full = f_resp.json()
                body = full.get("mail_body", "") or ""
                is_html = "<" in body and ">" in body
                results.append({
                    "raw_id": dedupe_id,
                    "subject": full.get("mail_subject", "") or "",
                    "sender": full.get("mail_from", "") or "",
                    "text": "" if is_html else body,
                    "html": body if is_html else "",
                    "received_at": full.get("mail_date") or time.strftime("%Y-%m-%d %H:%M:%S"),
                    "recipient": profile.get("address", ""),
                })
            except Exception as ex:
                logger.warning("GuerrillaMail fetch_email failed (%s): %s", mail_id, ex)

        return results


class MaildropProvider:
    """Maildrop.cc GraphQL backend supporting any custom username @maildrop.cc."""

    PROVIDER_ID = "maildrop"

    def __init__(self, session: requests.Session):
        self.session = session

    def list_domains(self) -> List[str]:
        return ["maildrop.cc"]

    def create_inbox(
        self,
        username: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> Dict[str, Any]:
        uname = sanitize_username(username) if username else generate_random_string(10)
        if not uname:
            uname = generate_random_string(10)
        return {
            "provider": self.PROVIDER_ID,
            "address": f"{uname}@maildrop.cc",
            "username": uname,
            "domain": "maildrop.cc",
            "credentials": {"mailbox": uname},
        }

    def fetch_messages(self, profile: Dict[str, Any], seen_ids: Set[str]) -> List[Dict[str, Any]]:
        creds = profile.get("credentials") or {}
        mailbox = creds.get("mailbox") or profile.get("username")
        if not mailbox:
            return []

        inbox_q = """
        query ($mailbox: String!) {
            inbox(mailbox: $mailbox) {
                id
                headerfrom
                subject
                date
            }
        }
        """
        resp = self.session.post(
            MAILDROP_GQL,
            json={"query": inbox_q, "variables": {"mailbox": mailbox}},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        payload = resp.json()
        items = ((payload.get("data") or {}).get("inbox")) or []

        msg_q = """
        query ($mailbox: String!, $id: String!) {
            message(mailbox: $mailbox, id: $id) {
                id
                headerfrom
                mailfrom
                subject
                date
                data
                html
            }
        }
        """
        results: List[Dict[str, Any]] = []
        for summary in reversed(items):
            mid = summary.get("id")
            dedupe_id = f"maildrop:{profile.get('id')}:{mid}"
            if not mid or dedupe_id in seen_ids:
                continue
            seen_ids.add(dedupe_id)

            try:
                m_resp = self.session.post(
                    MAILDROP_GQL,
                    json={"query": msg_q, "variables": {"mailbox": mailbox, "id": mid}},
                    timeout=10.0,
                )
                if m_resp.status_code != 200:
                    continue
                msg_data = ((m_resp.json().get("data") or {}).get("message")) or {}
                raw_data = msg_data.get("data", "") or ""
                html_body = msg_data.get("html", "") or ""
                text_body = ""
                if raw_data and ("Content-Type:" in raw_data or "MIME-Version:" in raw_data):
                    parsed_mime = parse_rfc822_message(raw_data)
                    text_body = parsed_mime["text"]
                    if not html_body:
                        html_body = parsed_mime["html"]
                else:
                    text_body = raw_data

                results.append({
                    "raw_id": dedupe_id,
                    "subject": msg_data.get("subject") or summary.get("subject") or "",
                    "sender": msg_data.get("headerfrom") or msg_data.get("mailfrom") or "",
                    "text": text_body,
                    "html": html_body,
                    "received_at": msg_data.get("date") or time.strftime("%Y-%m-%d %H:%M:%S"),
                    "recipient": profile.get("address", ""),
                })
            except Exception as ex:
                logger.warning("Maildrop message fetch failed (%s): %s", mid, ex)

        return results


class TempMailLolProvider:
    """Optional TempMail.lol v2 REST backend (requires user's free tempmail.lol API key)."""

    PROVIDER_ID = "tempmail_lol"

    def __init__(self, session: requests.Session):
        self.session = session

    def create_inbox(self, api_key: str, domain: Optional[str] = None) -> Dict[str, Any]:
        if not api_key:
            raise ValueError("TempMail.lol requires a free API key in Custom Domains & Settings.")
        payload: Dict[str, Any] = {}
        if domain:
            payload["domain"] = sanitize_domain(domain)
        resp = self.session.post(
            f"{TEMPMAIL_LOL_BASE}/inbox/create",
            json=payload,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        addr = data.get("address", "")
        token = data.get("token", "")
        uname, dom = addr.split("@", 1)
        return {
            "provider": self.PROVIDER_ID,
            "address": addr,
            "username": uname,
            "domain": dom,
            "credentials": {"token": token},
        }

    def fetch_messages(self, profile: Dict[str, Any], api_key: str, seen_ids: Set[str]) -> List[Dict[str, Any]]:
        creds = profile.get("credentials") or {}
        token = creds.get("token")
        if not token or not api_key:
            return []
        resp = self.session.get(
            f"{TEMPMAIL_LOL_BASE}/inbox",
            params={"token": token},
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        emails = resp.json().get("emails", []) or []
        results: List[Dict[str, Any]] = []
        for idx, em in enumerate(emails):
            raw_key = em.get("_id") or f"{em.get('date')}_{em.get('from')}_{em.get('subject')}_{idx}"
            dedupe_id = f"tempmail_lol:{profile.get('id')}:{raw_key}"
            if dedupe_id in seen_ids:
                continue
            seen_ids.add(dedupe_id)
            results.append({
                "raw_id": dedupe_id,
                "subject": em.get("subject", "") or "",
                "sender": em.get("from", "") or "",
                "text": em.get("body", "") or "",
                "html": em.get("html", "") or "",
                "received_at": em.get("date") or time.strftime("%Y-%m-%d %H:%M:%S"),
                "recipient": profile.get("address", ""),
            })
        return results


class ImapCatchAllProvider:
    """IMAP polling backend for Gmail/Outlook +aliases and Custom Domain Catch-All forwarding."""

    PROVIDER_ID = "imap"

    @staticmethod
    def _open_imap(imap_cfg: Dict[str, Any]) -> imaplib.IMAP4:
        host = str(imap_cfg.get("host", "")).strip()
        port = int(imap_cfg.get("port", 993) or 993)
        use_ssl = bool(imap_cfg.get("use_ssl", True))
        username = str(imap_cfg.get("username") or imap_cfg.get("email") or "").strip()
        password = str(imap_cfg.get("password") or "")

        if not host or not username or not password:
            raise ValueError("IMAP host, username, and password are required.")

        if use_ssl:
            ctx = ssl.create_default_context()
            client: imaplib.IMAP4 = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=12)
        else:
            client = imaplib.IMAP4(host, port, timeout=12)
        client.login(username, password)
        return client

    @classmethod
    def test_connection(cls, imap_cfg: Dict[str, Any]) -> Tuple[bool, str, int]:
        """Verify IMAP credentials and return (ok, status_message, current_max_uid)."""
        client: Optional[imaplib.IMAP4] = None
        try:
            client = cls._open_imap(imap_cfg)
            typ, _ = client.select("INBOX", readonly=True)
            if typ != "OK":
                return False, "Connected, but could not open INBOX folder.", 0
            typ, uid_data = client.uid("SEARCH", None, "ALL")
            max_uid = 0
            if typ == "OK" and uid_data and uid_data[0]:
                uids = [int(x) for x in uid_data[0].split() if x.isdigit()]
                max_uid = max(uids) if uids else 0
            return True, f"Connected successfully! (INBOX max UID: {max_uid})", max_uid
        except Exception as ex:
            return False, f"IMAP error: {ex}", 0
        finally:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass

    @staticmethod
    def match_profile_for_recipients(
        recipients: List[str],
        profiles: List[Dict[str, Any]],
        imap_cfg: Dict[str, Any],
        reply_hints: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Match RFC822 recipient headers against GhostMail IMAP & linked relay profiles."""
        if not profiles:
            return None
        addr_map = {str(p.get("address", "")).strip().lower(): p for p in profiles if p.get("address")}

        # 1. Exact address match (handles custom domains, Gmail dot-trick, relays & +aliases)
        for rcpt in recipients:
            if rcpt in addr_map:
                return addr_map[rcpt]

        # 2. Gmail dot-insensitivity fallback on same domain when +alias matches
        for rcpt in recipients:
            if "@" not in rcpt:
                continue
            r_local, r_dom = rcpt.split("@", 1)
            for p_addr, prof in addr_map.items():
                if "@" not in p_addr:
                    continue
                p_local, p_dom = p_addr.split("@", 1)
                if r_dom == p_dom and r_dom in ("gmail.com", "googlemail.com"):
                    if "+" in r_local and "+" in p_local:
                        r_base, r_tag = r_local.split("+", 1)
                        p_base, p_tag = p_local.split("+", 1)
                        if r_base.replace(".", "") == p_base.replace(".", "") and r_tag == p_tag:
                            return prof

        # 3. DuckDuckGo forwarded Reply-To/From encoded address fallback (<sender>_at_<dom>_<alias>@duck.com)
        if reply_hints:
            for p_addr, prof in addr_map.items():
                if p_addr.endswith("@duck.com"):
                    duck_local = p_addr.split("@", 1)[0]
                    for hint in reply_hints:
                        if hint.endswith("@duck.com") and (
                            hint == p_addr or hint.endswith(f"_{duck_local}@duck.com")
                        ):
                            return prof

        # 4. Explicit catch-all fallback profile if configured for a matching domain
        rcpt_domains = {r.split("@", 1)[1] for r in recipients if "@" in r}
        for prof in profiles:
            if (prof.get("credentials") or {}).get("is_catch_all"):
                prof_dom = sanitize_domain(prof.get("domain", ""))
                if prof_dom and prof_dom in rcpt_domains:
                    return prof

        return None

    @classmethod
    def fetch_messages(
        cls,
        imap_cfg: Dict[str, Any],
        profiles: List[Dict[str, Any]],
        seen_ids: Set[str],
        scan_recent: int = 0,
    ) -> Tuple[List[Tuple[Dict[str, Any], Dict[str, Any]]], int]:
        """Poll IMAP INBOX once and return list of (matched_profile, raw_msg_dict) + new last_uid."""
        if not profiles:
            return [], int(imap_cfg.get("last_uid", 0) or 0)

        client: Optional[imaplib.IMAP4] = None
        last_uid = int(imap_cfg.get("last_uid", 0) or 0)
        new_max_uid = last_uid
        matched_items: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []

        try:
            client = cls._open_imap(imap_cfg)
            typ, _ = client.select("INBOX", readonly=True)
            if typ != "OK":
                return [], last_uid

            typ, uid_data = client.uid("SEARCH", None, "ALL")
            if typ != "OK" or not uid_data or not uid_data[0]:
                return [], last_uid

            all_uids = [int(x) for x in uid_data[0].split() if x.isdigit()]
            if not all_uids:
                return [], last_uid

            highest_uid = max(all_uids)

            # First poll sets baseline UID so old historical emails aren't flooded as new alerts
            if last_uid == 0 and scan_recent <= 0:
                return [], highest_uid

            if scan_recent > 0:
                target_uids = all_uids[-scan_recent:]
            else:
                target_uids = [u for u in all_uids if u > last_uid][-25:]

            for uid in target_uids:
                if uid > new_max_uid:
                    new_max_uid = uid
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
                prof = cls.match_profile_for_recipients(
                    parsed["recipients"],
                    profiles,
                    imap_cfg,
                    reply_hints=parsed.get("reply_hints"),
                )
                if not prof:
                    continue

                dedupe_id = f"imap:{imap_cfg.get('id')}:{prof.get('id')}:{uid}"
                if dedupe_id in seen_ids:
                    continue
                seen_ids.add(dedupe_id)

                matched_items.append((
                    prof,
                    {
                        "raw_id": dedupe_id,
                        "subject": parsed["subject"],
                        "sender": parsed["sender"],
                        "text": parsed["text"],
                        "html": parsed["html"],
                        "received_at": parsed["date"] or time.strftime("%Y-%m-%d %H:%M:%S"),
                        "recipient": prof.get("address", ""),
                    },
                ))

            return matched_items, max(new_max_uid, highest_uid)
        finally:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass


class CloudflareWorkerProvider:
    """HTTP JSON inbox backend backed by a user-deployed Cloudflare Email Worker."""

    PROVIDER_ID = "cloudflare_worker"

    def __init__(self, session: requests.Session):
        self.session = session

    def test_connection(self, worker_cfg: Dict[str, Any]) -> Tuple[bool, str]:
        url = str(worker_cfg.get("worker_url", "")).strip().rstrip("/")
        token = str(worker_cfg.get("auth_token", "")).strip()
        if not url:
            return False, "Worker URL is required."
        try:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            resp = self.session.get(f"{url}/messages", headers=headers, timeout=8.0)
            if resp.status_code == 200:
                data = resp.json()
                count = len(data.get("messages", [])) if isinstance(data, dict) else 0
                return True, f"Connected! Worker returned {count} stored message(s)."
            return False, f"Worker returned HTTP {resp.status_code}: {resp.text[:120]}"
        except Exception as ex:
            return False, f"Connection error: {ex}"

    def fetch_messages(
        self,
        worker_cfg: Dict[str, Any],
        profiles: List[Dict[str, Any]],
        seen_ids: Set[str],
    ) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
        url = str(worker_cfg.get("worker_url", "")).strip().rstrip("/")
        token = str(worker_cfg.get("auth_token", "")).strip()
        if not url or not profiles:
            return []

        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = self.session.get(f"{url}/messages", headers=headers, timeout=8.0)
        if resp.status_code != 200:
            return []
        data = resp.json()
        messages = data.get("messages", []) if isinstance(data, dict) else data
        if not isinstance(messages, list):
            return []

        addr_map = {str(p.get("address", "")).strip().lower(): p for p in profiles if p.get("address")}
        results: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        for msg in reversed(messages):
            mid = str(msg.get("id") or "")
            to_addr = str(msg.get("to") or "").strip().lower()
            prof = addr_map.get(to_addr)
            if not prof or not mid:
                continue
            dedupe_id = f"cfw:{worker_cfg.get('id')}:{prof.get('id')}:{mid}"
            if dedupe_id in seen_ids:
                continue
            seen_ids.add(dedupe_id)

            raw_mime = msg.get("raw")
            if raw_mime:
                parsed = parse_rfc822_message(raw_mime)
                subject = parsed["subject"] or msg.get("subject", "")
                sender = parsed["sender"] or msg.get("from", "")
                text = parsed["text"]
                html_body = parsed["html"]
            else:
                subject = msg.get("subject", "") or ""
                sender = msg.get("from", "") or ""
                text = msg.get("text", "") or ""
                html_body = msg.get("html", "") or ""

            results.append((
                prof,
                {
                    "raw_id": dedupe_id,
                    "subject": subject,
                    "sender": sender,
                    "text": text,
                    "html": html_body,
                    "received_at": msg.get("received_at") or time.strftime("%Y-%m-%d %H:%M:%S"),
                    "recipient": prof.get("address", ""),
                },
            ))
        return results


class TempMailIoProvider:
    """Temp-Mail.io v3 public multi-domain backend (7+ dynamic parallel domains, custom names)."""

    PROVIDER_ID = "temp_mail_io"

    def __init__(self, session: requests.Session):
        self.session = session
        self._cached_domains: List[str] = []
        self._domains_cached_at: float = 0.0

    def list_domains(self, force_refresh: bool = False) -> List[str]:
        now = time.time()
        if not force_refresh and self._cached_domains and (now - self._domains_cached_at) < 300:
            return list(self._cached_domains)
        try:
            resp = self.session.get(
                f"{TEMPMAIL_IO_BASE}/domains",
                headers={"User-Agent": "GhostMailTray/2.0"},
                timeout=8.0,
            )
            if resp.status_code == 200:
                raw_doms = resp.json().get("domains") or []
                domains = [
                    sanitize_domain(d.get("name", "") if isinstance(d, dict) else str(d))
                    for d in raw_doms
                ]
                domains = [d for d in domains if d]
                if domains:
                    self._cached_domains = domains
                    self._domains_cached_at = time.time()
                    return list(domains)
        except Exception as ex:
            logger.debug("Temp-Mail.io domain refresh failed: %s", ex)
        if self._cached_domains:
            return list(self._cached_domains)
        return list(TEMPMAIL_IO_FALLBACK_DOMAINS)

    def create_inbox(
        self,
        username: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> Dict[str, Any]:
        domains = self.list_domains()
        chosen_domain = sanitize_domain(domain) if domain else random.choice(domains)
        if chosen_domain not in domains:
            chosen_domain = domains[0]

        custom_uname = sanitize_username(username) if username else ""
        payload: Dict[str, Any] = {"domain": chosen_domain}
        if custom_uname:
            payload["name"] = custom_uname
        else:
            payload["name"] = generate_random_string(9)

        resp = self.session.post(
            f"{TEMPMAIL_IO_BASE}/email/new",
            json=payload,
            headers={"User-Agent": "GhostMailTray/2.0"},
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        addr = str(data.get("email") or "").strip().lower()
        if "@" not in addr:
            raise RuntimeError("Temp-Mail.io did not return a valid email address.")
        uname, dom = addr.split("@", 1)
        return {
            "provider": self.PROVIDER_ID,
            "address": addr,
            "username": uname,
            "domain": dom,
            "credentials": {"token": data.get("token", "")},
        }

    def fetch_messages(self, profile: Dict[str, Any], seen_ids: Set[str]) -> List[Dict[str, Any]]:
        addr = str(profile.get("address") or "").strip().lower()
        if "@" not in addr:
            return []
        resp = self.session.get(
            f"{TEMPMAIL_IO_BASE}/email/{addr}/messages",
            headers={"User-Agent": "GhostMailTray/2.0"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        items = resp.json()
        if not isinstance(items, list):
            return []

        results: List[Dict[str, Any]] = []
        for idx, msg in enumerate(reversed(items)):
            mid = str(msg.get("id") or f"{msg.get('created_at')}_{idx}")
            dedupe_id = f"temp_mail_io:{profile.get('id')}:{mid}"
            if dedupe_id in seen_ids:
                continue
            seen_ids.add(dedupe_id)
            results.append({
                "raw_id": dedupe_id,
                "subject": msg.get("subject", "") or "",
                "sender": msg.get("from", "") or "",
                "text": msg.get("body_text", "") or "",
                "html": msg.get("body_html", "") or "",
                "received_at": msg.get("created_at") or time.strftime("%Y-%m-%d %H:%M:%S"),
                "recipient": addr,
            })
        return results


class InboxesComProvider:
    """Inboxes.com / GetNada v2 REST backend (18+ live-MX domains running in parallel)."""

    PROVIDER_ID = "inboxes_com"

    def __init__(self, session: requests.Session):
        self.session = session
        self._cached_domains: List[str] = []
        self._domains_cached_at: float = 0.0

    def list_domains(self, force_refresh: bool = False) -> List[str]:
        now = time.time()
        if not force_refresh and self._cached_domains and (now - self._domains_cached_at) < 300:
            return list(self._cached_domains)
        try:
            resp = self.session.get(
                f"{INBOXES_COM_BASE}/domain",
                headers={"User-Agent": "GhostMailTray/2.0"},
                timeout=8.0,
            )
            if resp.status_code == 200:
                raw_doms = resp.json().get("domains") or []
                domains = [
                    sanitize_domain(d.get("qdn", "") if isinstance(d, dict) else str(d))
                    for d in raw_doms
                ]
                domains = [d for d in domains if d]
                if domains:
                    self._cached_domains = domains
                    self._domains_cached_at = time.time()
                    return list(domains)
        except Exception as ex:
            logger.debug("Inboxes.com domain refresh failed: %s", ex)
        if self._cached_domains:
            return list(self._cached_domains)
        return list(INBOXES_COM_FALLBACK_DOMAINS)

    def create_inbox(
        self,
        username: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> Dict[str, Any]:
        domains = self.list_domains()
        chosen_domain = sanitize_domain(domain) if domain else random.choice(domains)
        if chosen_domain not in domains:
            chosen_domain = domains[0]
        uname = sanitize_username(username) if username else generate_random_string(10)
        if not uname:
            uname = generate_random_string(10)
        addr = f"{uname}@{chosen_domain}"
        return {
            "provider": self.PROVIDER_ID,
            "address": addr,
            "username": uname,
            "domain": chosen_domain,
            "credentials": {},
        }

    def fetch_messages(self, profile: Dict[str, Any], seen_ids: Set[str]) -> List[Dict[str, Any]]:
        addr = str(profile.get("address") or "").strip().lower()
        if "@" not in addr:
            return []
        resp = self.session.get(
            f"{INBOXES_COM_BASE}/inbox/{addr}",
            headers={"User-Agent": "GhostMailTray/2.0"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        msgs = (resp.json() or {}).get("msgs") or []
        results: List[Dict[str, Any]] = []
        for summary in reversed(msgs):
            uid = str(summary.get("uid") or "")
            dedupe_id = f"inboxes_com:{profile.get('id')}:{uid}"
            if not uid or dedupe_id in seen_ids:
                continue
            seen_ids.add(dedupe_id)
            try:
                m_resp = self.session.get(
                    f"{INBOXES_COM_BASE}/message/{uid}",
                    headers={"User-Agent": "GhostMailTray/2.0"},
                    timeout=10.0,
                )
                if m_resp.status_code != 200:
                    continue
                full = m_resp.json() or {}
                results.append({
                    "raw_id": dedupe_id,
                    "subject": full.get("s") or summary.get("s") or "",
                    "sender": full.get("f") or summary.get("f") or "",
                    "text": full.get("text", "") or "",
                    "html": full.get("html", "") or full.get("short_html", "") or "",
                    "received_at": full.get("cr") or summary.get("cr") or time.strftime("%Y-%m-%d %H:%M:%S"),
                    "recipient": addr,
                })
            except Exception as ex:
                logger.warning("Inboxes.com message fetch failed (%s): %s", uid, ex)
        return results


class TempMailPlusProvider:
    """TempMail.Plus REST backend covering 11 live-MX verified domains."""

    PROVIDER_ID = "tempmail_plus"

    def __init__(self, session: requests.Session):
        self.session = session

    def list_domains(self) -> List[str]:
        return list(TEMPMAIL_PLUS_DOMAINS)

    def create_inbox(
        self,
        username: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> Dict[str, Any]:
        chosen_domain = sanitize_domain(domain) if domain else random.choice(TEMPMAIL_PLUS_DOMAINS)
        if chosen_domain not in TEMPMAIL_PLUS_DOMAINS:
            chosen_domain = TEMPMAIL_PLUS_DOMAINS[0]
        uname = sanitize_username(username) if username else generate_random_string(10)
        if not uname:
            uname = generate_random_string(10)
        addr = f"{uname}@{chosen_domain}"
        return {
            "provider": self.PROVIDER_ID,
            "address": addr,
            "username": uname,
            "domain": chosen_domain,
            "credentials": {},
        }

    def fetch_messages(self, profile: Dict[str, Any], seen_ids: Set[str]) -> List[Dict[str, Any]]:
        addr = str(profile.get("address") or "").strip().lower()
        if "@" not in addr:
            return []
        resp = self.session.get(
            f"{TEMPMAIL_PLUS_BASE}/mails",
            params={"email": addr, "limit": "20"},
            headers={"User-Agent": "GhostMailTray/2.0"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        items = (resp.json() or {}).get("mail_list") or []
        results: List[Dict[str, Any]] = []
        for summary in reversed(items):
            mid = str(summary.get("mail_id") or "")
            dedupe_id = f"tempmail_plus:{profile.get('id')}:{mid}"
            if not mid or dedupe_id in seen_ids:
                continue
            seen_ids.add(dedupe_id)
            try:
                m_resp = self.session.get(
                    f"{TEMPMAIL_PLUS_BASE}/mails/{mid}",
                    params={"email": addr},
                    headers={"User-Agent": "GhostMailTray/2.0"},
                    timeout=10.0,
                )
                if m_resp.status_code != 200:
                    continue
                full = m_resp.json() or {}
                results.append({
                    "raw_id": dedupe_id,
                    "subject": full.get("subject") or summary.get("subject") or "",
                    "sender": full.get("from") or full.get("from_mail") or "",
                    "text": full.get("text", "") or "",
                    "html": full.get("html", "") or "",
                    "received_at": full.get("date") or summary.get("time") or time.strftime("%Y-%m-%d %H:%M:%S"),
                    "recipient": addr,
                })
            except Exception as ex:
                logger.warning("TempMail.Plus message fetch failed (%s): %s", mid, ex)
        return results


class HarakirimailProvider:
    """Harakirimail.com keyless REST backend."""

    PROVIDER_ID = "harakirimail"

    def __init__(self, session: requests.Session):
        self.session = session

    def list_domains(self) -> List[str]:
        return ["harakirimail.com"]

    def create_inbox(
        self,
        username: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> Dict[str, Any]:
        uname = sanitize_username(username) if username else generate_random_string(10)
        if not uname:
            uname = generate_random_string(10)
        return {
            "provider": self.PROVIDER_ID,
            "address": f"{uname}@harakirimail.com",
            "username": uname,
            "domain": "harakirimail.com",
            "credentials": {"inbox": uname},
        }

    def fetch_messages(self, profile: Dict[str, Any], seen_ids: Set[str]) -> List[Dict[str, Any]]:
        inbox = (profile.get("credentials") or {}).get("inbox") or profile.get("username")
        if not inbox:
            return []
        resp = self.session.get(
            f"{HARAKIRIMAIL_BASE}/inbox/{inbox}",
            headers={"User-Agent": "GhostMailTray/2.0"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        items = (resp.json() or {}).get("emails") or []
        results: List[Dict[str, Any]] = []
        for summary in reversed(items):
            eid = str(summary.get("_id") or "")
            dedupe_id = f"harakirimail:{profile.get('id')}:{eid}"
            if not eid or dedupe_id in seen_ids:
                continue
            seen_ids.add(dedupe_id)
            try:
                m_resp = self.session.get(
                    f"{HARAKIRIMAIL_BASE}/email/{eid}",
                    headers={"User-Agent": "GhostMailTray/2.0"},
                    timeout=10.0,
                )
                if m_resp.status_code != 200:
                    continue
                full = m_resp.json() or {}
                results.append({
                    "raw_id": dedupe_id,
                    "subject": full.get("subject") or summary.get("subject") or "",
                    "sender": full.get("from") or summary.get("from") or "",
                    "text": full.get("bodytext", "") or full.get("bodyhtmltext", "") or "",
                    "html": full.get("bodyhtml", "") or "",
                    "received_at": full.get("received") or summary.get("received") or time.strftime("%Y-%m-%d %H:%M:%S"),
                    "recipient": profile.get("address", ""),
                })
            except Exception as ex:
                logger.warning("Harakirimail message fetch failed (%s): %s", eid, ex)
        return results


class DuckDuckGoProvider:
    """DuckDuckGo Email Protection (@duck.com) alias generator forwarding to your IMAP mailbox."""

    PROVIDER_ID = "duckduckgo"

    def __init__(self, session: requests.Session):
        self.session = session

    def test_connection(self, bearer_token: str) -> Tuple[bool, str]:
        token = (bearer_token or "").strip()
        if not token or len(token) < 12:
            return False, "Token looks too short. Connect via OTP or paste Bearer token."
        return True, "Token saved (ready to generate @duck.com aliases forwarding to your IMAP)."

    def request_login_otp(self, duck_username: str) -> Tuple[bool, str]:
        """Request DuckDuckGo to send a 4-word one-time passphrase to the handle's forwarding inbox."""
        user = sanitize_username(duck_username).replace(".", "")
        if "@" in (duck_username or ""):
            user = duck_username.strip().lower().split("@", 1)[0]
        if not user:
            return False, "Enter your DuckDuckGo @duck.com username (before @duck.com)."
        try:
            resp = self.session.get(
                DUCKDUCKGO_AUTH_URL,
                params={"user": user},
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GhostMailTray/2.0"},
                timeout=10.0,
            )
            if resp.status_code == 200:
                return True, f"4-word login passphrase sent to the forwarding email for {user}@duck.com!"
            if resp.status_code in (401, 404):
                return False, f"Username '{user}@duck.com' was not found. Sign up in Browser first."
            return False, f"DuckDuckGo OTP request failed (HTTP {resp.status_code})."
        except Exception as ex:
            return False, f"Connection error: {ex}"

    def exchange_otp_for_token(self, duck_username: str, otp_words: str) -> Dict[str, Any]:
        """Exchange the 4-word DuckDuckGo email OTP for a permanent Bearer access token."""
        user = duck_username.strip().lower().split("@", 1)[0]
        otp_clean = re.sub(r"\s+", " ", (otp_words or "").strip().lower())
        if not user or not otp_clean:
            raise ValueError("Both DuckDuckGo username and 4-word OTP are required.")
        resp = self.session.get(
            DUCKDUCKGO_AUTH_URL,
            params={"user": user, "otp": otp_clean},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GhostMailTray/2.0"},
            timeout=10.0,
        )
        if resp.status_code in (401, 403):
            raise ValueError("Invalid or expired DuckDuckGo 4-word OTP. Request a fresh one and retry.")
        resp.raise_for_status()
        data = resp.json() or {}
        token = str(data.get("token") or "").strip()
        if not token:
            raise RuntimeError("DuckDuckGo auth response did not include a token.")
        return {
            "token": token,
            "handle": f"{user}@duck.com",
            "username": user,
        }

    def create_inbox(self, bearer_token: str) -> Dict[str, Any]:
        token = (bearer_token or "").strip()
        if not token:
            raise ValueError("DuckDuckGo Email Protection Bearer token is required.")
        resp = self.session.post(
            DUCKDUCKGO_EMAIL_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GhostMailTray/2.0",
            },
            timeout=10.0,
        )
        if resp.status_code in (401, 403):
            raise ValueError("DuckDuckGo token was rejected or expired. Paste a fresh Bearer token in Tab 2.")
        resp.raise_for_status()
        data = resp.json()
        raw_addr = str(data.get("address", "")).strip().lower()
        if not raw_addr:
            raise RuntimeError("DuckDuckGo API did not return an alias address.")
        full_addr = raw_addr if "@" in raw_addr else f"{raw_addr}@duck.com"
        uname, dom = full_addr.split("@", 1)
        return {
            "provider": self.PROVIDER_ID,
            "address": full_addr,
            "username": uname,
            "domain": dom,
            "credentials": {},
        }


class SimpleLoginProvider:
    """SimpleLogin REST API alias backend (creates unblocked forwarding aliases via API key)."""

    PROVIDER_ID = "simplelogin"

    def __init__(self, session: requests.Session):
        self.session = session

    def list_domains(self) -> List[str]:
        return ["aleeas.com", "simplelogin.com", "slmail.me"]

    def test_connection(self, api_key: str) -> Tuple[bool, str]:
        key = (api_key or "").strip()
        if not key:
            return False, "SimpleLogin API key is required."
        try:
            resp = self.session.get(
                f"{SIMPLELOGIN_BASE}/api/user_info",
                headers={"Authentication": key},
                timeout=8.0,
            )
            if resp.status_code == 200:
                info = resp.json() or {}
                email = info.get("email") or ""
                return True, f"Connected to SimpleLogin ({email})!" if email else "Connected to SimpleLogin!"
            if resp.status_code in (401, 403):
                return False, "Invalid SimpleLogin API key (HTTP 401/403)."
            return False, f"SimpleLogin HTTP {resp.status_code}"
        except Exception as ex:
            return False, f"Connection error: {ex}"

    def login_with_password(
        self,
        email: str,
        password: str,
        device: str = "GhostMail Tray",
        mfa_token: str = "",
        mfa_key: str = "",
    ) -> Dict[str, Any]:
        """Authenticate against SimpleLogin API and obtain a persistent API key."""
        if mfa_key and mfa_token:
            resp = self.session.post(
                f"{SIMPLELOGIN_BASE}/api/auth/mfa",
                json={"mfa_token": mfa_token.strip(), "mfa_key": mfa_key.strip(), "device": device},
                timeout=10.0,
            )
        else:
            resp = self.session.post(
                f"{SIMPLELOGIN_BASE}/api/auth/login",
                json={"email": (email or "").strip(), "password": password or "", "device": device},
                timeout=10.0,
            )
        if resp.status_code == 401:
            raise ValueError("Incorrect SimpleLogin email, password, or MFA code.")
        if resp.status_code == 403:
            raise ValueError("WebAuthn/hardware-key login is enabled; sign in using the Browser button instead.")
        if resp.status_code >= 400:
            raise RuntimeError(f"SimpleLogin login HTTP {resp.status_code}: {resp.text[:160]}")
        data = resp.json() or {}
        if data.get("mfa_enabled") and not data.get("api_key"):
            return {
                "mfa_required": True,
                "mfa_key": data.get("mfa_key", ""),
                "email": data.get("email") or email.strip(),
            }
        api_key = str(data.get("api_key") or "").strip()
        if not api_key:
            raise RuntimeError("SimpleLogin did not return an API key.")
        return {
            "mfa_required": False,
            "api_key": api_key,
            "email": data.get("email") or email.strip(),
            "name": data.get("name") or "",
        }

    def create_inbox(
        self,
        api_key: str,
        mode: str = "word",
        note: str = "Created via GhostMail Tray",
    ) -> Dict[str, Any]:
        key = (api_key or "").strip()
        if not key:
            raise ValueError("SimpleLogin API key is required.")
        sl_mode = "uuid" if mode == "uuid" else "word"
        resp = self.session.post(
            f"{SIMPLELOGIN_BASE}/api/alias/random/new",
            params={"mode": sl_mode},
            json={"note": note},
            headers={"Authentication": key},
            timeout=10.0,
        )
        if resp.status_code in (401, 403):
            raise ValueError("SimpleLogin API key is invalid or unauthorized.")
        if resp.status_code >= 400:
            raise RuntimeError(f"SimpleLogin API HTTP {resp.status_code}: {resp.text[:160]}")
        data = resp.json()
        addr = str(data.get("email") or data.get("alias") or "").strip().lower()
        if "@" not in addr:
            raise RuntimeError("SimpleLogin did not return an email address.")
        uname, dom = addr.split("@", 1)
        return {
            "provider": self.PROVIDER_ID,
            "address": addr,
            "username": uname,
            "domain": dom,
            "credentials": {"alias_id": data.get("id")},
        }


class AddyIoProvider:
    """Addy.io (AnonAddy) REST API alias backend creating unblocked aliases forwarding to IMAP."""

    PROVIDER_ID = "addy_io"

    def __init__(self, session: requests.Session):
        self.session = session

    def list_domains(self) -> List[str]:
        return ["anonaddy.me", "addy.io"]

    def test_connection(self, api_key: str) -> Tuple[bool, str]:
        key = (api_key or "").strip()
        if not key:
            return False, "Addy.io API token is required."
        try:
            resp = self.session.get(
                f"{ADDY_IO_BASE}/account-details",
                headers={
                    "Authorization": f"Bearer {key}",
                    "Accept": "application/json",
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=8.0,
            )
            if resp.status_code == 200:
                data = (resp.json() or {}).get("data") or {}
                uname = data.get("username") or ""
                return True, f"Connected to Addy.io ({uname})!" if uname else "Connected to Addy.io!"
            if resp.status_code in (401, 403):
                return False, "Invalid Addy.io API token (HTTP 401/403)."
            return False, f"Addy.io HTTP {resp.status_code}"
        except Exception as ex:
            return False, f"Connection error: {ex}"

    def create_inbox(
        self,
        api_key: str,
        domain: str = "anonaddy.me",
        username: Optional[str] = None,
        description: str = "GhostMail Tray",
    ) -> Dict[str, Any]:
        key = (api_key or "").strip()
        if not key:
            raise ValueError("Addy.io API key is required.")
        chosen_dom = sanitize_domain(domain) or "anonaddy.me"
        payload: Dict[str, Any] = {
            "domain": chosen_dom,
            "description": description,
        }
        clean_local = sanitize_username(username or "")
        if clean_local:
            payload["format"] = "custom"
            payload["local_part"] = clean_local
        else:
            payload["format"] = "random_characters"

        resp = self.session.post(
            f"{ADDY_IO_BASE}/aliases",
            json=payload,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=10.0,
        )
        if resp.status_code in (401, 403):
            raise ValueError("Addy.io API key is invalid or unauthorized.")
        if resp.status_code >= 400:
            raise RuntimeError(f"Addy.io API HTTP {resp.status_code}: {resp.text[:160]}")
        data = (resp.json().get("data") or {})
        addr = str(data.get("email") or "").strip().lower()
        if "@" not in addr:
            raise RuntimeError("Addy.io did not return an alias address.")
        uname, dom = addr.split("@", 1)
        return {
            "provider": self.PROVIDER_ID,
            "address": addr,
            "username": uname,
            "domain": dom,
            "credentials": {"alias_id": data.get("id")},
        }
