"""GhostMail Tray - Smart OTP & Verification Link Extractor.

Deterministic, multi-pass parser extracting OTP verification codes,
confirmation URLs, and metadata from incoming HTML/plain-text emails.
"""

import re
import html
from typing import Any, Dict, List, Optional, Union


def _strip_html_to_text(html_content: str) -> str:
    """Convert HTML string to clean, normalized plain text while preserving <a href> links."""
    if not html_content:
        return ""
    # Strip script and style blocks
    cleaned = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html_content)

    # Preserve <a href="https://...">Label</a> URLs inline so verification/action links stay clickable
    def _replace_anchor(match: re.Match) -> str:
        url = html.unescape(match.group(1).strip())
        inner_html = match.group(2) or ""
        inner_text = re.sub(r"<[^>]+>", " ", inner_html)
        inner_text = re.sub(r"\s+", " ", html.unescape(inner_text)).strip()
        if not re.match(r"^(?:https?://|mailto:)", url, re.IGNORECASE):
            return inner_text
        if not inner_text or url.lower() in inner_text.lower():
            return f" {url} "
        return f" {inner_text} ({url}) "

    cleaned = re.sub(
        r'(?is)<a\b[^>]*\bhref\s*=\s*[\'"]([^\'"]+)[\'"][^>]*>(.*?)</a>',
        _replace_anchor,
        cleaned,
    )

    # Replace block level elements with newlines
    cleaned = re.sub(r"(?i)<(?:br|p|div|tr|h[1-6]|li)[^>]*>", "\n", cleaned)
    # Strip remaining HTML tags
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    # Decode HTML entities (&nbsp;, &amp;, etc.)
    unescaped = html.unescape(cleaned)
    # Normalize multiple whitespaces while preserving paragraphs
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in unescaped.splitlines()]
    return "\n".join(line for line in lines if line)


def _extract_all_links(html_body: str, text_body: str, limit: int = 25) -> List[str]:
    """Extract all deduplicated clickable HTTP/HTTPS/mailto URLs from HTML and plain-text bodies."""
    raw_urls: List[str] = []
    if html_body:
        raw_urls.extend(re.findall(r'href=[\'"]((?:https?://|mailto:)[^\s\'"]+)[\'"]', html_body, re.IGNORECASE))
    if text_body:
        raw_urls.extend(re.findall(r"(?:https?://|mailto:)[^\s<>\"\'\)]+", text_body, re.IGNORECASE))

    seen = set()
    cleaned: List[str] = []
    for raw in raw_urls:
        url = html.unescape(raw.strip().rstrip(".,;)>]\"'!"))
        if not url or url in seen:
            continue
        if re.search(r"\.(?:png|jpg|jpeg|gif|svg|ico|css|js|woff2?)(?:\?|$)", url, re.IGNORECASE):
            continue
        seen.add(url)
        cleaned.append(url)
        if len(cleaned) >= limit:
            break
    return cleaned


def _is_false_positive(code: str, user_prefix: str, context_str: str) -> bool:
    """Determine if a candidate OTP code is a false positive."""
    # 1. Year filter: 1990 to 2035
    if code.isdigit() and len(code) == 4:
        val = int(code)
        if 1990 <= val <= 2035:
            return True

    # 2. Match with user email prefix (e.g. user part of disposable email)
    if user_prefix:
        clean_prefix = re.sub(r"[^a-zA-Z0-9]", "", user_prefix).lower()
        clean_code = re.sub(r"[^a-zA-Z0-9]", "", code).lower()
        if clean_code and clean_prefix and (clean_code in clean_prefix or clean_prefix in clean_code):
            return True

    # 3. CSS Hex code check: preceded by '#' in context
    if context_str:
        pos = context_str.find(code)
        if pos > 0 and context_str[pos - 1] == "#":
            return True

    return False


def _extract_otp_code(search_text: str, user_prefix: str = "") -> Optional[str]:
    """Multi-pass OTP extraction with keyword lookahead and standalone prominence."""
    if not search_text:
        return None

    # Pass 1: Keyword-Anchored Lookahead
    # Keywords: code, otp, pin, verification, verify, passcode, token, one-time, security code
    kw_regex = re.compile(
        r"(?i)(?:verification\s+code|security\s+code|one-time\s+code|one-time\s+pass(?:code|word)|auth(?:entication)?\s+code|login\s+code|confirm(?:ation)?\s+code|passcode|code|otp|pin|token|verify)"
    )

    for match in kw_regex.finditer(search_text):
        kw_end = match.end()
        # Look within the next 80 characters after keyword match
        window = search_text[kw_end : kw_end + 80]
        # Candidates: 4-8 digits OR 5-8 alphanumeric characters
        candidates = re.findall(r"\b([0-9]{4,8}|[A-Za-z0-9]{5,8})\b", window)
        for cand in candidates:
            # If purely digits (4 to 8 digits)
            if cand.isdigit():
                if not _is_false_positive(cand, user_prefix, window):
                    return cand
            # If alphanumeric (5 to 8 chars): require at least one digit and at least one letter
            elif any(c.isdigit() for c in cand) and any(c.isalpha() for c in cand):
                if not _is_false_positive(cand, user_prefix, window):
                    return cand.upper()

    # Pass 2: Standalone Prominent Code (isolated 6-digit number)
    # Search for a 6-digit number on its own line or bounded by punctuation/whitespace
    standalone_regex = re.compile(r"(?:^|[\r\n\s\t>:\(\[])(\d{6})(?:$|[\r\n\s\t<:\)\]\.])")
    for match in standalone_regex.finditer(search_text):
        cand = match.group(1)
        if not _is_false_positive(cand, user_prefix, search_text):
            return cand

    return None


def _extract_verification_link(html_body: str, text_body: str) -> Optional[str]:
    """Parse, filter, and score candidate verification and confirmation URLs."""
    raw_candidates: List[str] = []

    # 1. Collect from HTML href attributes
    if html_body:
        href_matches = re.findall(r'href=[\'"](https?://[^\s\'"]+)[\'"]', html_body, re.IGNORECASE)
        raw_candidates.extend(href_matches)

    # 2. Collect from text body URLs
    if text_body:
        text_matches = re.findall(r"https?://[^\s<>\"\'\)]+", text_body, re.IGNORECASE)
        raw_candidates.extend(text_matches)

    # Clean and filter candidate URLs
    valid_candidates: List[str] = []
    for raw in raw_candidates:
        clean_url = html.unescape(raw.strip().rstrip(".,;)>]"))
        # Exclude static assets
        if re.search(r"\.(?:png|jpg|jpeg|gif|svg|ico|css|js|woff2?)(?:\?|$)", clean_url, re.IGNORECASE):
            continue
        # Exclude unsubscribe, privacy, terms, preferences
        if re.search(r"(?:unsubscribe|opt-?out|privacy|terms|preferences|notifications)", clean_url, re.IGNORECASE):
            continue
        valid_candidates.append(clean_url)

    # Score candidates
    def score_candidate(url: str) -> int:
        score = 0
        u_lower = url.lower()
        # High confidence keywords in path or query
        if re.search(r"(?:verify|confirm|activate|validation|magic-link|auth)", u_lower):
            score += 10
        # High confidence parameters
        if re.search(r"(?:token=|code=|key=|secret=|ticket=|hash=)", u_lower):
            score += 8
        # Contextual keywords
        if re.search(r"(?:email|sign-?up|registration|account)", u_lower):
            score += 3
        # Penalize excessive query parameter tracking if identical
        if "utm_" in u_lower:
            score -= 1
        return score

    scored = [(score_candidate(u), u) for u in valid_candidates]
    scored = [item for item in scored if item[0] > 0]
    if not scored:
        return None

    # Sort descending by score; if tied, favor the first found
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[0][1]


def extract_verification_data(
    subject: str = "",
    text_body: str = "",
    html_body: str = "",
    sender: Union[str, Dict[str, Any]] = "",
    user_email_prefix: str = ""
) -> Dict[str, Any]:
    """Deterministic, multi-pass parser extracting OTP, verification URL, and metadata.

    Args:
        subject: Email subject line.
        text_body: Plain text content of the email.
        html_body: Raw HTML content of the email.
        sender: Sender address or dict containing 'address' and 'name'.
        user_email_prefix: Local-part of current disposable email to avoid self-match.

    Returns:
        dict with keys:
            otp: Extracted verification code or None.
            verify_url: Extracted verification/confirmation URL or None.
            sender: Formatted sender string.
            subject: Email subject.
            snippet: Short preview of message text.
            full_text: Full cleaned plain text.
    """
    subject = (subject or "").strip()
    html_body = html_body or ""
    text_body = text_body or ""

    # Derive clean plain text representation
    cleaned_html_text = _strip_html_to_text(html_body) if html_body else ""
    full_text = text_body.strip() if text_body.strip() else cleaned_html_text
    all_links = _extract_all_links(html_body, text_body)

    # If plain text omitted HTML <a href> links, append a clean links section so all URLs remain clickable
    missing_links = [u for u in all_links if u not in full_text]
    if missing_links and text_body.strip():
        links_footer = "\n\n--- Links in Email ---\n" + "\n".join(f"• {u}" for u in missing_links[:10])
        full_text = f"{full_text}{links_footer}"

    # Search text combines subject and body for OTP extraction
    search_text = f"{subject}\n\n{full_text}"

    # 1. Extract OTP Code
    otp = _extract_otp_code(search_text, user_email_prefix)

    # 2. Extract Verification Link
    verify_url = _extract_verification_link(html_body, text_body)
    if not verify_url and all_links:
        for u in all_links:
            if not re.search(r"(?:unsubscribe|opt-?out|privacy|terms)", u, re.IGNORECASE):
                verify_url = u
                break

    # 3. Format sender display string
    sender_str = ""
    if isinstance(sender, dict):
        name = sender.get("name", "").strip()
        addr = sender.get("address", "").strip()
        if name and addr and name != addr:
            sender_str = f"{name} <{addr}>"
        else:
            sender_str = addr or name or "Unknown Sender"
    elif isinstance(sender, str):
        sender_str = sender.strip() or "Unknown Sender"
    else:
        sender_str = "Unknown Sender"

    # 4. Generate clean 120-character snippet
    snippet_lines = [line.strip() for line in full_text.splitlines() if line.strip()]
    raw_snippet = " ".join(snippet_lines)
    raw_snippet = re.sub(r"\s+", " ", raw_snippet)
    if len(raw_snippet) > 120:
        snippet = raw_snippet[:117] + "..."
    else:
        snippet = raw_snippet or (subject if subject else "No text preview available.")

    return {
        "otp": otp,
        "verify_url": verify_url,
        "links": all_links,
        "sender": sender_str,
        "subject": subject or "(No Subject)",
        "snippet": snippet,
        "full_text": full_text or subject
    }

