"""GhostMail Tray - GUI Overlays, Toast Notifications, Email Reader, Profile Creator & Settings Hub.

Modern dark-mode UI implemented using tkinter and customtkinter:
- Bottom-right Toast Overlay for incoming OTP/emails with profile badge, auto-copy & pause-on-hover.
- EmailViewerModal for clean dark-mode full-text inspection with recipient/profile header.
- MiniStatusBadge for 1.5s visual confirmation upon paste, switch, or rotation.
- CreateEmailDialog for creating custom-username Personal, Work, or Disposable emails across
  built-in free domains, IMAP custom-domain catch-alls, +aliases, and Cloudflare Workers.
- SettingsWindow (GhostMail Hub) with 3 tabs:
  1) Inbox & Profiles (active email, profile switcher, live multi-profile inbox)
  2) Custom Domains & IMAP (Gmail/Outlook +aliases, Cloudflare Email Routing, Worker endpoints)
  3) Hotkeys & Settings (shortcut recorder, automation toggles, optional API keys)
"""

import os
import re
import sys
import time
import ctypes
from ctypes import wintypes
import logging
import threading
import webbrowser
import winsound
import tkinter as tk
from tkinter import messagebox
from typing import Any, Callable, Dict, List, Optional, Tuple
import keyboard
import pyperclip
import customtkinter as ctk

from config_manager import ConfigManager
from hotkey_manager import normalize_hotkey_string
from mail_client import TempMailManager
from mail_providers import (
    CONSUMER_TRUSTED_DOMAINS,
    IMAP_PRESETS,
    assess_email_acceptance,
    generate_username,
    sanitize_domain,
    sanitize_username,
)
from relay_connector import RELAY_SIGNUP_URLS, RelayBrowserSession

logger = logging.getLogger("GhostMail.UIViews")

# Modern Dark Palette
BG_COLOR = "#121212"
CARD_BG = "#1E1E2E"
CARD_BG_HOVER = "#252538"
INPUT_BG = "#181825"
BORDER_COLOR = "#313244"
ACCENT_GREEN = "#00E676"
ACCENT_BLUE = "#89B4FA"
ACCENT_PURPLE = "#CBA6F7"
WARN_YELLOW = "#F9E2AF"
TEXT_PRIMARY = "#CDD6F4"
TEXT_SECONDARY = "#A6ADC8"
TEXT_MUTED = "#6C7086"
DANGER_RED = "#F38BA8"

CATEGORY_COLORS = {
    "personal": ACCENT_PURPLE,
    "work": ACCENT_BLUE,
    "disposable": ACCENT_GREEN,
}


def _safe_ui_call(widget: tk.Misc, fn: Callable[[], Any]) -> None:
    """Safely schedule a UI callback on the Tk main thread without touching Tk from worker threads."""
    try:
        widget.after(0, lambda: widget.winfo_exists() and fn())
    except (tk.TclError, RuntimeError):
        pass


def safe_copy_to_clipboard(widget: Optional[tk.Misc], text: str) -> bool:
    """Copy text reliably on Windows with retries and Tk clipboard fallback."""
    if not text:
        return False
    for _ in range(3):
        try:
            pyperclip.copy(text)
            return True
        except Exception:
            time.sleep(0.025)
    if widget is not None:
        try:
            widget.clipboard_clear()
            widget.clipboard_append(text)
            widget.update()
            return True
        except Exception:
            pass
    return False


def _copy_with_feedback(
    owner: tk.Misc,
    btn: Any,
    text: str,
    original_text: str,
    copied_text: str = "✓ Copied",
) -> bool:
    """Copy text and temporarily update button label with safe Tk lifetime guards."""
    ok = safe_copy_to_clipboard(owner, text)
    if ok:
        try:
            btn.configure(text=copied_text)
            owner.after(1500, lambda: owner.winfo_exists() and btn.winfo_exists() and btn.configure(text=original_text))
        except Exception:
            pass
    return ok


def get_desktop_work_area():
    """Retrieve Windows work area dimensions excluding the taskbar."""
    try:
        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", wintypes.LONG),
                ("top", wintypes.LONG),
                ("right", wintypes.LONG),
                ("bottom", wintypes.LONG),
            ]

        rect = RECT()
        ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)
        return rect.left, rect.top, rect.right, rect.bottom
    except Exception:
        u32 = ctypes.windll.user32
        w = u32.GetSystemMetrics(0)
        h = u32.GetSystemMetrics(1)
        return 0, 0, w, h - 40


# ============================================================================
# 1. Mini Status Badge (Top-Center 1.5s Feedback Toast)
# ============================================================================

class MiniStatusBadge:
    """Subtle floating badge confirming paste, profile switch, or rotation for 1.5s."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.window = tk.Toplevel(self.root)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.configure(bg=CARD_BG)
        self._hwnd: Optional[int] = None

        self.frame = tk.Frame(
            self.window,
            bg=CARD_BG,
            highlightbackground=ACCENT_GREEN,
            highlightthickness=1.5,
        )
        self.frame.pack(fill="both", expand=True)

        self.label = tk.Label(
            self.frame,
            text="",
            font=("Segoe UI", 9, "bold"),
            bg=CARD_BG,
            fg=TEXT_PRIMARY,
            padx=14,
            pady=6,
        )
        self.label.pack()

        self._hide_timer: Optional[str] = None
        self.window.update_idletasks()
        self._apply_badge_styles()

    def _apply_badge_styles(self) -> None:
        if sys.platform != "win32":
            return
        try:
            u32 = ctypes.windll.user32
            w_id = self.window.winfo_id()
            self._hwnd = u32.GetParent(w_id) or w_id
            if self._hwnd:
                cur = u32.GetWindowLongW(self._hwnd, -20)
                u32.SetWindowLongW(self._hwnd, -20, cur | 0x08000000 | 0x00000080 | 0x00000008)
        except Exception:
            pass

    def show(self, text: str, duration_ms: int = 1500) -> None:
        if self._hide_timer:
            self.root.after_cancel(self._hide_timer)
            self._hide_timer = None

        self.label.configure(text=f"✓ {text}")
        self.window.update_idletasks()

        req_w = self.window.winfo_reqwidth()
        req_h = self.window.winfo_reqheight()

        left, top, right, _ = get_desktop_work_area()
        screen_w = right - left
        x = left + (screen_w - req_w) // 2
        y = top + 36

        self.window.geometry(f"{req_w}x{req_h}+{x}+{y}")
        self.window.deiconify()
        self.window.lift()
        if sys.platform == "win32" and self._hwnd:
            try:
                ctypes.windll.user32.SetWindowPos(
                    self._hwnd, -1, x, y, req_w, req_h, 0x0010 | 0x0040
                )
            except Exception:
                pass

        self._hide_timer = self.root.after(duration_ms, self.hide)

    def hide(self) -> None:
        self._hide_timer = None
        self.window.withdraw()


# ============================================================================
# 2. Email Viewer Modal (Full Text / Reader)
# ============================================================================

class EmailViewerModal(ctk.CTkToplevel):
    """Full-featured dark modal window for reading received email content."""

    def __init__(self, parent, msg_data: Dict[str, Any]):
        super().__init__(parent)
        self.msg_data = msg_data
        self._link_urls: List[str] = []

        self.title("GhostMail — Email Reader")
        self.geometry("660x560")
        self.minsize(500, 420)
        self.configure(fg_color=BG_COLOR)
        self.attributes("-topmost", True)

        self._build_ui()
        self.lift()
        self.focus_force()

    def _build_ui(self) -> None:
        header_card = ctk.CTkFrame(self, fg_color=CARD_BG, corner_radius=10)
        header_card.pack(fill="x", padx=16, pady=(16, 8))

        subj_lbl = ctk.CTkLabel(
            header_card,
            text=self.msg_data.get("subject", "(No Subject)"),
            font=ctk.CTkFont(family="Segoe UI", size=16, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        subj_lbl.pack(fill="x", padx=14, pady=(12, 4))

        meta_frame = ctk.CTkFrame(header_card, fg_color="transparent")
        meta_frame.pack(fill="x", padx=14, pady=(0, 4))

        sender_lbl = ctk.CTkLabel(
            meta_frame,
            text=f"From: {self.msg_data.get('sender', 'Unknown')}",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        sender_lbl.pack(side="left")

        time_lbl = ctk.CTkLabel(
            meta_frame,
            text=str(self.msg_data.get("received_at", "")),
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
        )
        time_lbl.pack(side="right")

        recipient = self.msg_data.get("recipient", "")
        prof_label = self.msg_data.get("profile_label", "")
        if recipient or prof_label:
            to_text = f"To: {recipient}" + (f"  [{prof_label}]" if prof_label else "")
            to_lbl = ctk.CTkLabel(
                header_card,
                text=to_text,
                font=ctk.CTkFont(family="Segoe UI", size=11),
                text_color=ACCENT_BLUE,
                anchor="w",
            )
            to_lbl.pack(fill="x", padx=14, pady=(0, 10))

        otp = self.msg_data.get("otp")
        verify_url = self.msg_data.get("verify_url")

        if otp or verify_url:
            actions_bar = ctk.CTkFrame(self, fg_color=CARD_BG, corner_radius=10)
            actions_bar.pack(fill="x", padx=16, pady=4)

            if otp:
                otp_lbl = ctk.CTkLabel(
                    actions_bar,
                    text=f"Detected OTP: {otp}",
                    font=ctk.CTkFont(family="Consolas", size=15, weight="bold"),
                    text_color=ACCENT_GREEN,
                )
                otp_lbl.pack(side="left", padx=14, pady=10)

                copy_otp_btn = ctk.CTkButton(
                    actions_bar,
                    text="Copy Code",
                    font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                    fg_color=ACCENT_GREEN,
                    text_color="#121212",
                    hover_color="#00C853",
                    width=100,
                    height=30,
                    command=lambda: self._copy_otp(copy_otp_btn, otp),
                )
                copy_otp_btn.pack(side="left", padx=6, pady=10)

            if verify_url:
                open_url_btn = ctk.CTkButton(
                    actions_bar,
                    text="Open Link ↗",
                    font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                    fg_color=ACCENT_BLUE,
                    text_color="#121212",
                    hover_color="#729fe0",
                    width=110,
                    height=30,
                    command=lambda: self._open_email_link(verify_url),
                )
                open_url_btn.pack(side="right", padx=14, pady=10)

        body_card = ctk.CTkFrame(self, fg_color=CARD_BG, corner_radius=10)
        body_card.pack(fill="both", expand=True, padx=16, pady=(8, 16))

        self.text_box = ctk.CTkTextbox(
            body_card,
            fg_color=INPUT_BG,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            wrap="word",
            corner_radius=8,
        )
        self.text_box.pack(fill="both", expand=True, padx=10, pady=10)

        body_content = self.msg_data.get("full_text") or self.msg_data.get("snippet", "No body content.")
        extra_links = [u for u in (self.msg_data.get("links") or []) if u and u not in body_content]
        if extra_links:
            body_content = f"{body_content}\n\n--- Links in Email ---\n" + "\n".join(f"• {u}" for u in extra_links)

        self.text_box.insert("1.0", body_content)
        self._make_links_clickable()
        self.text_box.configure(state="disabled")

    def _make_links_clickable(self) -> None:
        """Highlight all HTTP/HTTPS/mailto links inside the reader body and make them clickable."""
        inner = getattr(self.text_box, "_textbox", None)
        if inner is None:
            return
        full = inner.get("1.0", "end-1c")
        self._link_urls = []
        url_pattern = re.compile(r"(?:https?://|mailto:)[^\s<>\"'\)\]]+", re.IGNORECASE)
        search_pos = "1.0"
        for idx, match in enumerate(url_pattern.finditer(full)):
            clean_url = match.group(0).rstrip(".,;)>]\"'!")
            if not clean_url:
                continue
            start_pos = inner.search(clean_url, search_pos, "end", exact=True)
            if not start_pos:
                continue
            end_pos = f"{start_pos}+{len(clean_url)}c"
            search_pos = end_pos
            tag_name = f"ghost_link_{idx}"
            inner.tag_add(tag_name, start_pos, end_pos)
            inner.tag_config(tag_name, foreground=ACCENT_BLUE, underline=True)
            inner.tag_bind(tag_name, "<Enter>", lambda e, tb=inner: tb.configure(cursor="hand2"))
            inner.tag_bind(tag_name, "<Leave>", lambda e, tb=inner: tb.configure(cursor="arrow"))
            inner.tag_bind(
                tag_name,
                "<Button-1>",
                lambda e, u=clean_url: self._on_link_tag_click(u),
            )
            self._link_urls.append(clean_url)

    def _open_email_link(self, url: str) -> None:
        if url:
            webbrowser.open(url)

    def _on_link_tag_click(self, url: str) -> str:
        self._open_email_link(url)
        return "break"

    def _copy_otp(self, btn: ctk.CTkButton, code: str) -> None:
        _copy_with_feedback(self, btn, code, "Copy Code", "✓ Copied!")


# ============================================================================
# 3. Toast Notification (Bottom-Right Slide-Up Card)
# ============================================================================

class ToastNotification:
    """Sleek dark toast anchored above the Windows taskbar with OTP copy & countdown pause."""

    def __init__(self, root: tk.Tk, on_view_full_email: Callable[[Dict[str, Any]], None]):
        self.root = root
        self.on_view_full_email = on_view_full_email

        self.window = tk.Toplevel(self.root)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.configure(bg=CARD_BG)

        self.width = 390
        self.height = 224

        self.current_msg: Optional[Dict[str, Any]] = None
        self._countdown_seconds = 15
        self._paused = False
        self._timer_id: Optional[str] = None
        self._last_open_at: float = 0.0

        self._build_ui()

    def _build_ui(self) -> None:
        self.container = tk.Frame(
            self.window,
            bg=CARD_BG,
            highlightbackground=ACCENT_GREEN,
            highlightthickness=1.5,
        )
        self.container.pack(fill="both", expand=True)

        self.container.bind("<Enter>", self._on_mouse_enter)
        self.container.bind("<Leave>", self._on_mouse_leave)

        header_frame = tk.Frame(self.container, bg=CARD_BG)
        header_frame.pack(fill="x", padx=12, pady=(10, 4))

        self.title_lbl = tk.Label(
            header_frame,
            text="⚡ GhostMail Verification Received",
            font=("Segoe UI", 10, "bold"),
            bg=CARD_BG,
            fg=ACCENT_BLUE,
        )
        self.title_lbl.pack(side="left")

        self.countdown_lbl = tk.Label(
            header_frame,
            text="15s",
            font=("Segoe UI", 8),
            bg=CARD_BG,
            fg=TEXT_MUTED,
        )
        self.countdown_lbl.pack(side="left", padx=8)

        close_btn = tk.Label(
            header_frame,
            text="✕",
            font=("Segoe UI", 10, "bold"),
            bg=CARD_BG,
            fg=TEXT_MUTED,
            cursor="hand2",
        )
        close_btn.pack(side="right")
        close_btn.bind("<Button-1>", lambda e: self.hide())
        close_btn.bind("<Enter>", lambda e: close_btn.configure(fg=DANGER_RED))
        close_btn.bind("<Leave>", lambda e: close_btn.configure(fg=TEXT_MUTED))

        self.subject_lbl = tk.Label(
            self.container,
            text="Subject Line",
            font=("Segoe UI", 9, "bold"),
            bg=CARD_BG,
            fg=TEXT_PRIMARY,
            anchor="w",
        )
        self.subject_lbl.pack(fill="x", padx=12, pady=(2, 0))

        self.sender_lbl = tk.Label(
            self.container,
            text="From: sender@domain.com",
            font=("Segoe UI", 8),
            bg=CARD_BG,
            fg=TEXT_SECONDARY,
            anchor="w",
        )
        self.sender_lbl.pack(fill="x", padx=12, pady=(0, 6))

        self.center_box = tk.Frame(self.container, bg=INPUT_BG, highlightbackground=BORDER_COLOR, highlightthickness=1)
        self.center_box.pack(fill="x", padx=12, pady=4)

        self.otp_code_lbl = tk.Label(
            self.center_box,
            text="",
            font=("Consolas", 24, "bold"),
            bg=INPUT_BG,
            fg=ACCENT_GREEN,
        )
        self.otp_code_lbl.pack(pady=(4, 0))

        self.badge_lbl = tk.Label(
            self.center_box,
            text="",
            font=("Segoe UI", 8, "bold"),
            bg=INPUT_BG,
            fg=ACCENT_GREEN,
        )
        self.badge_lbl.pack(pady=(0, 4))

        self.btn_frame = tk.Frame(self.container, bg=CARD_BG)
        self.btn_frame.pack(fill="x", padx=12, pady=(6, 10))

        self.copy_btn = tk.Button(
            self.btn_frame,
            text="📋 Copy Code",
            font=("Segoe UI", 9, "bold"),
            bg=ACCENT_GREEN,
            fg="#121212",
            activebackground="#00C853",
            activeforeground="#121212",
            relief="flat",
            cursor="hand2",
            command=self._on_copy_click,
        )
        self.copy_btn.pack(side="left", padx=(0, 4))

        self.link_btn = tk.Button(
            self.btn_frame,
            text="↗ Open Link",
            font=("Segoe UI", 9, "bold"),
            bg=CARD_BG_HOVER,
            fg=ACCENT_BLUE,
            activebackground="#313244",
            activeforeground=ACCENT_BLUE,
            relief="flat",
            cursor="hand2",
            command=self._on_link_click,
        )
        self.link_btn.pack(side="left", padx=4)

        self.view_btn = tk.Button(
            self.btn_frame,
            text="👁 View Email",
            font=("Segoe UI", 9),
            bg=CARD_BG_HOVER,
            fg=TEXT_PRIMARY,
            activebackground="#313244",
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            cursor="hand2",
            command=self._on_view_click,
        )
        self.view_btn.pack(side="right")

        self.hint_lbl = tk.Label(
            self.container,
            text="Double / triple-click popup to open full email",
            font=("Segoe UI", 7),
            bg=CARD_BG,
            fg=TEXT_MUTED,
            cursor="hand2",
        )
        self.hint_lbl.pack(fill="x", padx=12, pady=(0, 6))

        # Allow opening full email directly by double-clicking or triple-clicking anywhere on toast body
        for w in (
            self.container,
            header_frame,
            self.title_lbl,
            self.countdown_lbl,
            self.subject_lbl,
            self.sender_lbl,
            self.center_box,
            self.otp_code_lbl,
            self.badge_lbl,
            self.btn_frame,
            self.hint_lbl,
        ):
            try:
                if w not in (header_frame, self.btn_frame):
                    w.configure(cursor="hand2")
                w.bind("<Double-Button-1>", self._on_card_multi_click)
                w.bind("<Triple-Button-1>", self._on_card_multi_click)
            except Exception:
                pass

    def show(self, msg_data: Dict[str, Any], auto_copy: bool = True) -> None:
        self.current_msg = msg_data
        self._countdown_seconds = 15
        self._paused = False
        self._last_open_at = 0.0

        if self._timer_id:
            self.root.after_cancel(self._timer_id)
            self._timer_id = None

        try:
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass

        prof_label = msg_data.get("profile_label") or "Inbox"
        self.title_lbl.configure(text=f"⚡ [{prof_label}] Mail Received")

        subject = msg_data.get("subject", "(No Subject)")
        if len(subject) > 45:
            subject = subject[:42] + "..."
        self.subject_lbl.configure(text=subject)

        sender = msg_data.get("sender", "Unknown")
        recipient = msg_data.get("recipient", "")
        meta_line = f"From: {sender}" + (f"  →  {recipient}" if recipient else "")
        if len(meta_line) > 54:
            meta_line = meta_line[:51] + "..."
        self.sender_lbl.configure(text=meta_line)

        otp = msg_data.get("otp")
        verify_url = msg_data.get("verify_url")

        if otp:
            formatted_otp = " ".join(otp) if len(otp) <= 8 else otp
            self.otp_code_lbl.configure(text=formatted_otp, font=("Consolas", 24, "bold"))
            if auto_copy:
                if safe_copy_to_clipboard(self.window, otp):
                    self.badge_lbl.configure(text="⚡ COPIED TO CLIPBOARD")
                else:
                    self.badge_lbl.configure(text="")
            else:
                self.badge_lbl.configure(text="")

            self.copy_btn.configure(text="📋 Copy Code", state="normal")
            self.copy_btn.pack(side="left", padx=(0, 4))
        else:
            snippet = msg_data.get("snippet", "New message received.")
            if len(snippet) > 65:
                snippet = snippet[:62] + "..."
            self.otp_code_lbl.configure(text=snippet, font=("Segoe UI", 10))
            self.badge_lbl.configure(text="")
            self.copy_btn.pack_forget()

        if verify_url:
            self.link_btn.pack(side="left", padx=4)
        else:
            self.link_btn.pack_forget()

        left, top, right, bottom = get_desktop_work_area()
        x = right - self.width - 16
        y = bottom - self.height - 16

        self.window.geometry(f"{self.width}x{self.height}+{x}+{y}")
        self.window.deiconify()
        self.window.lift()
        self._tick_countdown()

    def _tick_countdown(self) -> None:
        if not self._paused:
            self._countdown_seconds -= 1
            self.countdown_lbl.configure(text=f"{self._countdown_seconds}s")
            if self._countdown_seconds <= 0:
                self.hide()
                return
        self._timer_id = self.root.after(1000, self._tick_countdown)

    def _on_mouse_enter(self, event=None) -> None:
        self._paused = True
        self.countdown_lbl.configure(text="Paused")

    def _on_mouse_leave(self, event=None) -> None:
        self._paused = False
        self.countdown_lbl.configure(text=f"{self._countdown_seconds}s")

    def _on_copy_click(self) -> None:
        if self.current_msg and self.current_msg.get("otp"):
            if safe_copy_to_clipboard(self.window, self.current_msg["otp"]):
                self.copy_btn.configure(text="✓ Copied!")
                self.root.after(
                    1500,
                    lambda: self.window.winfo_exists() and self.copy_btn.configure(text="📋 Copy Code"),
                )

    def _on_link_click(self) -> None:
        if self.current_msg and self.current_msg.get("verify_url"):
            webbrowser.open(self.current_msg["verify_url"])

    def _on_card_multi_click(self, event=None) -> str:
        self._on_view_click()
        return "break"

    def _on_view_click(self) -> None:
        now = time.monotonic()
        if (now - self._last_open_at) < 0.45:
            return
        if self.current_msg:
            self._last_open_at = now
            self.on_view_full_email(self.current_msg)
            self.hide()

    def hide(self) -> None:
        if self._timer_id:
            self.root.after_cancel(self._timer_id)
            self._timer_id = None
        self.window.withdraw()


# ============================================================================
# 4. Create Custom / Personal / Work / Temp Email Dialog
# ============================================================================

class CreateEmailDialog(ctk.CTkToplevel):
    """Modal wizard to create a custom-username email across free or custom domains."""

    def __init__(
        self,
        parent,
        mail_client: TempMailManager,
        on_created: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_open_custom_domains: Optional[Callable[[], None]] = None,
    ):
        super().__init__(parent)
        self.mail_client = mail_client
        self.on_created = on_created
        self.on_open_custom_domains = on_open_custom_domains

        self.title("GhostMail — Create Custom / Temp Email")
        self.geometry("580x575")
        self.minsize(520, 520)
        self.configure(fg_color=BG_COLOR)
        self.attributes("-topmost", True)

        self._domain_options: List[Dict[str, Any]] = []
        self._option_by_display: Dict[str, Dict[str, Any]] = {}
        self._label_manually_edited = False
        self._dot_variant_prefilled = False

        self._build_ui()
        self._load_domain_options()
        self.lift()
        self.focus_force()

    def _build_ui(self) -> None:
        card = ctk.CTkFrame(self, fg_color=CARD_BG, corner_radius=12)
        card.pack(fill="both", expand=True, padx=16, pady=16)

        ctk.CTkLabel(
            card,
            text="✨ Create Email Address",
            font=ctk.CTkFont(family="Segoe UI", size=17, weight="bold"),
            text_color=ACCENT_GREEN,
            anchor="w",
        ).pack(fill="x", padx=18, pady=(14, 2))

        ctk.CTkLabel(
            card,
            text="Create Personal, Work, or Disposable inboxes with custom usernames, free domains, +aliases, or your own custom domain.",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
            wraplength=500,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=18, pady=(0, 12))

        # Category Selector
        ctk.CTkLabel(
            card,
            text="Profile Type",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=18)

        self.category_seg = ctk.CTkSegmentedButton(
            card,
            values=["Personal", "Work", "Disposable"],
            selected_color="#2563EB",
            selected_hover_color="#1D4ED8",
            text_color=TEXT_PRIMARY,
            command=self._on_category_change,
        )
        self.category_seg.set("Work")
        self.category_seg.pack(fill="x", padx=18, pady=(4, 10))

        # Label Input
        ctk.CTkLabel(
            card,
            text="Profile Label",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=18)

        self.label_entry = ctk.CTkEntry(
            card,
            placeholder_text="e.g. Work, Personal, Client Portal, Shopping",
            fg_color=INPUT_BG,
            border_color=BORDER_COLOR,
            text_color=TEXT_PRIMARY,
        )
        self.label_entry.insert(0, "Work")
        self.label_entry.bind("<KeyRelease>", self._on_label_typed)
        self.label_entry.pack(fill="x", padx=18, pady=(4, 10))

        # Username Row
        ctk.CTkLabel(
            card,
            text="Username (or +Alias Tag)",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=18)

        uname_row = ctk.CTkFrame(card, fg_color="transparent")
        uname_row.pack(fill="x", padx=18, pady=(4, 10))

        self.username_entry = ctk.CTkEntry(
            uname_row,
            placeholder_text="e.g. alex.work (leave blank for auto)",
            fg_color=INPUT_BG,
            border_color=BORDER_COLOR,
            text_color=TEXT_PRIMARY,
        )
        self.username_entry.insert(0, generate_username("work"))
        self.username_entry.bind("<KeyRelease>", lambda e: self._update_preview())
        self.username_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

        ctk.CTkButton(
            uname_row,
            text="👤 Realistic",
            width=88,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            command=self._fill_realistic_username,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            uname_row,
            text="🎲 Random",
            width=82,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            command=self._fill_random_username,
        ).pack(side="left")

        # Domain / Provider Row
        ctk.CTkLabel(
            card,
            text="Domain / Provider",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=18)

        dom_row = ctk.CTkFrame(card, fg_color="transparent")
        dom_row.pack(fill="x", padx=18, pady=(4, 10))

        self.domain_menu = ctk.CTkOptionMenu(
            dom_row,
            values=["Loading domains..."],
            fg_color=INPUT_BG,
            button_color=CARD_BG_HOVER,
            button_hover_color=BORDER_COLOR,
            text_color=TEXT_PRIMARY,
            command=lambda _: self._on_domain_selected(),
        )
        self.domain_menu.pack(side="left", fill="x", expand=True, padx=(0, 6))

        ctk.CTkButton(
            dom_row,
            text="↻",
            width=36,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            command=lambda: self._load_domain_options(force_refresh=True),
        ).pack(side="left")

        # Live Preview Box
        preview_box = ctk.CTkFrame(card, fg_color=INPUT_BG, corner_radius=8)
        preview_box.pack(fill="x", padx=18, pady=(2, 6))

        self.preview_lbl = ctk.CTkLabel(
            preview_box,
            text="Preview: ...",
            font=ctk.CTkFont(family="Consolas", size=13, weight="bold"),
            text_color=ACCENT_GREEN,
            anchor="w",
        )
        self.preview_lbl.pack(fill="x", padx=12, pady=(8, 2))

        self.acceptance_lbl = ctk.CTkLabel(
            preview_box,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
            anchor="w",
            wraplength=510,
            justify="left",
        )
        self.acceptance_lbl.pack(fill="x", padx=12, pady=(0, 8))

        # Checkboxes
        self.cb_persistent = ctk.CTkCheckBox(
            card,
            text="Keep persistent (protect from Alt+Shift+E burn/rotation)",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_PRIMARY,
            fg_color=ACCENT_GREEN,
        )
        self.cb_persistent.select()
        self.cb_persistent.pack(anchor="w", padx=18, pady=(0, 4))

        self.cb_catch_all = ctk.CTkCheckBox(
            card,
            text="Use as Catch-All fallback for unmatched *@domain emails (IMAP only)",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
            fg_color=ACCENT_BLUE,
        )
        self.cb_catch_all.pack(anchor="w", padx=18, pady=(0, 8))

        # Status / Error label
        self.status_lbl = ctk.CTkLabel(
            card,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=DANGER_RED,
            anchor="w",
            wraplength=500,
        )
        self.status_lbl.pack(fill="x", padx=18, pady=(0, 6))

        # Action Buttons
        btn_row = ctk.CTkFrame(card, fg_color="transparent")
        btn_row.pack(fill="x", padx=18, pady=(4, 14))

        if self.on_open_custom_domains:
            ctk.CTkButton(
                btn_row,
                text="🌐 Setup Custom Domain / IMAP",
                fg_color=CARD_BG_HOVER,
                hover_color=BORDER_COLOR,
                text_color=ACCENT_BLUE,
                command=self._go_custom_domains,
            ).pack(side="left")

        self.create_btn = ctk.CTkButton(
            btn_row,
            text="Create & Activate",
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            text_color="#121212",
            font=ctk.CTkFont(weight="bold"),
            width=150,
            command=self._on_create_clicked,
        )
        self.create_btn.pack(side="right")

    def _on_label_typed(self, event=None) -> None:
        self._label_manually_edited = True

    def _on_category_change(self, val: str) -> None:
        cat = val.lower()
        if not self._label_manually_edited:
            self.label_entry.delete(0, "end")
            self.label_entry.insert(0, val)
        if cat in ("personal", "work"):
            self.cb_persistent.select()
        else:
            self.cb_persistent.deselect()

        opt = self._option_by_display.get(self.domain_menu.get())
        if opt and opt.get("mode") in ("dot_alias", "googlemail_dot"):
            self._fill_gmail_dot_variant(opt)
        elif not (opt and not opt.get("supports_custom_username", True)):
            style = cat if cat in ("personal", "work") else "random"
            self.username_entry.delete(0, "end")
            self.username_entry.insert(0, generate_username(style))
            self._dot_variant_prefilled = False
        self._update_preview()

    def _fill_gmail_dot_variant(self, opt: Dict[str, Any]) -> None:
        try:
            existing = self.mail_client._existing_known_addresses()
            current_raw = self.username_entry.get().strip().lower()
            if current_raw and "@" not in current_raw:
                existing.add(f"{current_raw}@{opt.get('domain', 'gmail.com')}")
            from mail_providers import generate_gmail_dot_variant
            variant = generate_gmail_dot_variant(
                opt.get("base_email", ""),
                existing_addresses=existing,
                domain_override=opt.get("domain"),
            )
            self.username_entry.delete(0, "end")
            self.username_entry.insert(0, variant)
            self._dot_variant_prefilled = True
        except Exception:
            pass

    def _fill_realistic_username(self) -> None:
        opt = self._option_by_display.get(self.domain_menu.get())
        if opt and opt.get("mode") in ("dot_alias", "googlemail_dot"):
            self._fill_gmail_dot_variant(opt)
            self._update_preview()
            return
        cat = self.category_seg.get().lower()
        style = "work" if cat == "work" else "personal"
        self.username_entry.delete(0, "end")
        self.username_entry.insert(0, generate_username(style))
        self._dot_variant_prefilled = False
        self._update_preview()

    def _fill_random_username(self) -> None:
        opt = self._option_by_display.get(self.domain_menu.get())
        if opt and opt.get("mode") in ("dot_alias", "googlemail_dot"):
            self._fill_gmail_dot_variant(opt)
            self._update_preview()
            return
        self.username_entry.delete(0, "end")
        self.username_entry.insert(0, generate_username("random"))
        self._dot_variant_prefilled = False
        self._update_preview()

    def _load_domain_options(self, force_refresh: bool = False) -> None:
        def worker():
            opts = self.mail_client.get_available_domain_options(force_refresh=force_refresh)
            _safe_ui_call(self, lambda: self._apply_domain_options(opts))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_domain_options(self, opts: List[Dict[str, Any]]) -> None:
        if not self.winfo_exists():
            return
        self._domain_options = opts
        self._option_by_display = {o["display"]: o for o in opts}
        displays = [o["display"] for o in opts] or ["No domains available"]
        self.domain_menu.configure(values=displays)
        self.domain_menu.set(displays[0])
        self._on_domain_selected()

    def _on_domain_selected(self) -> None:
        opt = self._option_by_display.get(self.domain_menu.get())
        if not opt:
            self._update_preview()
            return

        if opt.get("provider") == "imap" and opt.get("mode") == "custom_domain":
            self.cb_catch_all.configure(state="normal")
        else:
            self.cb_catch_all.deselect()
            self.cb_catch_all.configure(state="disabled")

        supports_uname = opt.get("supports_custom_username", True)
        if not supports_uname:
            self.username_entry.configure(state="disabled")
        else:
            self.username_entry.configure(state="normal")
            if opt.get("mode") in ("dot_alias", "googlemail_dot"):
                self._fill_gmail_dot_variant(opt)
            elif self._dot_variant_prefilled:
                cat = self.category_seg.get().lower()
                style = cat if cat in ("personal", "work") else "random"
                self.username_entry.delete(0, "end")
                self.username_entry.insert(0, generate_username(style))
                self._dot_variant_prefilled = False

        self._update_preview()

    def _update_preview(self) -> None:
        opt = self._option_by_display.get(self.domain_menu.get())
        if not opt:
            self.preview_lbl.configure(text="Preview: Loading...")
            if hasattr(self, "acceptance_lbl"):
                self.acceptance_lbl.configure(text="")
            return

        prov = opt.get("provider", "")
        mode = opt.get("mode", "")
        dom = opt.get("domain", "")
        raw_u = self.username_entry.get().strip()
        uname = sanitize_username(raw_u) or "<auto>"

        if prov in ("tempmail_lol", "duckduckgo", "simplelogin"):
            sample_dom = dom or "tempmail.lol"
            preview_addr = f"auto_alias@{sample_dom}"
            self.preview_lbl.configure(text=f"Preview: <auto-generated>@{sample_dom}")
        elif mode == "plus_alias" and opt.get("base_email"):
            base_local, base_dom = opt["base_email"].split("@", 1)
            tag = uname if uname != "<auto>" else "alias"
            if tag.startswith(f"{base_local}+") or "+" in tag:
                preview_addr = f"{tag}@{base_dom}"
            else:
                preview_addr = f"{base_local}+{tag}@{base_dom}"
            self.preview_lbl.configure(text=f"Preview: {preview_addr}")
        else:
            preview_addr = f"{uname}@{dom}"
            self.preview_lbl.configure(text=f"Preview: {preview_addr}")

        if hasattr(self, "acceptance_lbl"):
            info = assess_email_acceptance(preview_addr, provider=prov, mode=mode)
            tier = info.get("tier", "low")
            if tier == "high":
                color = ACCENT_GREEN
                prefix = "🛡️"
            elif tier == "medium":
                color = WARN_YELLOW
                prefix = "⚠️"
            else:
                color = DANGER_RED
                prefix = "⚠️"
            self.acceptance_lbl.configure(
                text=f"{prefix} {info['badge']} — {info['reason']}",
                text_color=color,
            )

    def _go_custom_domains(self) -> None:
        cb = self.on_open_custom_domains
        self.destroy()
        if cb:
            cb()

    def _on_create_clicked(self) -> None:
        opt = self._option_by_display.get(self.domain_menu.get())
        if not opt:
            self.status_lbl.configure(text="Please wait for domains to load.")
            return

        label = self.label_entry.get().strip() or self.category_seg.get()
        category = self.category_seg.get().lower()
        username = self.username_entry.get().strip()
        persistent = bool(self.cb_persistent.get())
        is_catch_all = bool(self.cb_catch_all.get())

        self.create_btn.configure(state="disabled", text="Creating...")
        self.status_lbl.configure(text="", text_color=TEXT_SECONDARY)

        def worker():
            try:
                prof = self.mail_client.create_profile(
                    label=label,
                    category=category,
                    username=username,
                    domain=opt.get("domain", ""),
                    provider=opt["provider"],
                    persistent=persistent,
                    imap_account_id=opt.get("imap_account_id"),
                    worker_id=opt.get("worker_id"),
                    mode=opt.get("mode", "disposable"),
                    is_catch_all=is_catch_all,
                    activate=True,
                )
                _safe_ui_call(self, lambda p=prof: self._on_create_success(p))
            except Exception as ex:
                _safe_ui_call(self, lambda err=str(ex): self._on_create_error(err))

        threading.Thread(target=worker, daemon=True).start()

    def _on_create_success(self, prof: Dict[str, Any]) -> None:
        if self.on_created:
            try:
                self.on_created(prof)
            except Exception:
                pass
        self.destroy()

    def _on_create_error(self, err: str) -> None:
        self.create_btn.configure(state="normal", text="Create & Activate")
        self.status_lbl.configure(text=f"Could not create inbox: {err}", text_color=DANGER_RED)


# ============================================================================
# 4B. Relay Account Connector Dialog (Browser Sign-Up/Login + Direct Auth)
# ============================================================================

class RelayConnectDialog(ctk.CTkToplevel):
    """Unified wizard to sign up / log into DuckDuckGo, SimpleLogin, or Addy.io and auto-link."""

    _PROVIDER_NAMES = {
        "duckduckgo": "DuckDuckGo Email Protection (@duck.com)",
        "simplelogin": "SimpleLogin (@aleeas.com / @simplelogin.com)",
        "addy_io": "Addy.io (@anonaddy.me / @addy.io)",
    }

    def __init__(
        self,
        parent,
        provider_id: str,
        mail_client: TempMailManager,
        on_linked: Optional[Callable[[str], None]] = None,
    ):
        super().__init__(parent)
        self.provider_id = provider_id
        self.mail_client = mail_client
        self.on_linked = on_linked
        self._browser_session: Optional[RelayBrowserSession] = None
        self._mfa_key: str = ""

        friendly = self._PROVIDER_NAMES.get(provider_id, provider_id)
        self.title(f"GhostMail — Link {friendly}")
        self.geometry("580x610")
        self.minsize(520, 520)
        self.configure(fg_color=BG_COLOR)
        self.attributes("-topmost", True)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self.lift()
        self.focus_force()

    def _build_ui(self) -> None:
        friendly = self._PROVIDER_NAMES.get(self.provider_id, self.provider_id)
        card = ctk.CTkScrollableFrame(self, fg_color=CARD_BG, corner_radius=12)
        card.pack(fill="both", expand=True, padx=16, pady=16)

        ctk.CTkLabel(
            card,
            text=f"🔗 Connect {friendly}",
            font=ctk.CTkFont(family="Segoe UI", size=16, weight="bold"),
            text_color=ACCENT_GREEN,
            anchor="w",
        ).pack(fill="x", padx=18, pady=(14, 4))

        imaps = self.mail_client.config.get_imap_accounts()
        imap_note = (
            f"Aliases created after linking will automatically poll forwarded verification codes via {imaps[0].get('email')}."
            if imaps
            else "Tip: Connect your Gmail/IMAP mailbox in Tab 2 so GhostMail can also read forwarded emails automatically."
        )
        ctk.CTkLabel(
            card,
            text=imap_note,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
            wraplength=500,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=18, pady=(0, 10))

        # Section 1: Interactive Browser Sign-Up & Auto-Capture
        b_box = ctk.CTkFrame(card, fg_color=INPUT_BG, corner_radius=10)
        b_box.pack(fill="x", padx=18, pady=6)

        ctk.CTkLabel(
            b_box,
            text="Option 1: Open Interactive Browser Session (Sign Up or Log In)",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=ACCENT_BLUE,
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))

        ctk.CTkLabel(
            b_box,
            text=(
                "Opens a dedicated browser window where you can sign up, solve any verification, and log in. "
                "GhostMail monitors that session and captures the API token automatically once completed."
            ),
            font=ctk.CTkFont(size=11),
            text_color=TEXT_SECONDARY,
            wraplength=490,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=12, pady=(0, 8))

        self.browser_btn = ctk.CTkButton(
            b_box,
            text="🌐 Launch Browser Session (Sign Up / Log In)",
            fg_color=ACCENT_BLUE,
            hover_color="#729fe0",
            text_color="#121212",
            font=ctk.CTkFont(weight="bold"),
            height=34,
            command=self._launch_browser_connect,
        )
        self.browser_btn.pack(fill="x", padx=12, pady=(0, 10))

        # Section 2: Direct In-App Sign-In (SimpleLogin / DuckDuckGo)
        if self.provider_id == "simplelogin":
            self._build_simplelogin_direct_section(card, imaps)
        elif self.provider_id == "duckduckgo":
            self._build_duckduckgo_otp_section(card, imaps)

        # Section 3: Direct API Token / Key fallback
        t_box = ctk.CTkFrame(card, fg_color=INPUT_BG, corner_radius=10)
        t_box.pack(fill="x", padx=18, pady=6)

        ctk.CTkLabel(
            t_box,
            text="Option 3: Paste API Key / Bearer Token Directly",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))

        t_row = ctk.CTkFrame(t_box, fg_color="transparent")
        t_row.pack(fill="x", padx=12, pady=(0, 10))

        self.token_entry = ctk.CTkEntry(t_row, placeholder_text="Paste API key / Bearer token...", show="*", fg_color=CARD_BG)
        cur_key = self.mail_client.config.get_provider_key(self.provider_id)
        if cur_key:
            self.token_entry.insert(0, cur_key)
        self.token_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

        ctk.CTkButton(
            t_row,
            text="Verify & Link",
            width=110,
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            text_color="#121212",
            font=ctk.CTkFont(weight="bold"),
            command=self._save_manual_token,
        ).pack(side="right")

        self.status_lbl = ctk.CTkLabel(
            card,
            text="Choose any option above to connect your account.",
            font=ctk.CTkFont(size=11),
            text_color=TEXT_SECONDARY,
            wraplength=500,
            justify="left",
            anchor="w",
        )
        self.status_lbl.pack(fill="x", padx=18, pady=(8, 12))

    def _build_simplelogin_direct_section(self, card: ctk.CTkFrame, imaps: List[Dict[str, Any]]) -> None:
        s_box = ctk.CTkFrame(card, fg_color=INPUT_BG, corner_radius=10)
        s_box.pack(fill="x", padx=18, pady=6)

        ctk.CTkLabel(
            s_box,
            text="Option 2: Direct SimpleLogin Sign-In (Already Signed Up?)",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=ACCENT_GREEN,
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 6))

        row1 = ctk.CTkFrame(s_box, fg_color="transparent")
        row1.pack(fill="x", padx=12, pady=2)
        self.sl_email_entry = ctk.CTkEntry(row1, placeholder_text="SimpleLogin account email", fg_color=CARD_BG)
        if imaps and imaps[0].get("email"):
            self.sl_email_entry.insert(0, imaps[0]["email"])
        self.sl_email_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.sl_pw_entry = ctk.CTkEntry(row1, placeholder_text="SimpleLogin password", show="*", fg_color=CARD_BG)
        self.sl_pw_entry.pack(side="left", fill="x", expand=True)

        row2 = ctk.CTkFrame(s_box, fg_color="transparent")
        row2.pack(fill="x", padx=12, pady=(6, 10))
        self.sl_mfa_entry = ctk.CTkEntry(row2, placeholder_text="2FA OTP (only if enabled)", width=180, fg_color=CARD_BG)
        self.sl_mfa_entry.pack(side="left", padx=(0, 8))

        self.sl_login_btn = ctk.CTkButton(
            row2,
            text="🔐 Sign In & Link",
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            text_color="#121212",
            font=ctk.CTkFont(weight="bold"),
            command=self._on_sl_direct_login,
        )
        self.sl_login_btn.pack(side="right", fill="x", expand=True)

    def _build_duckduckgo_otp_section(self, card: ctk.CTkFrame, imaps: List[Dict[str, Any]]) -> None:
        d_box = ctk.CTkFrame(card, fg_color=INPUT_BG, corner_radius=10)
        d_box.pack(fill="x", padx=18, pady=6)

        ctk.CTkLabel(
            d_box,
            text="Option 2: Passwordless @duck.com 4-Word OTP Login",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=ACCENT_GREEN,
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 6))

        row1 = ctk.CTkFrame(d_box, fg_color="transparent")
        row1.pack(fill="x", padx=12, pady=2)
        self.ddg_user_entry = ctk.CTkEntry(row1, placeholder_text="Your Duck handle (e.g. myname@duck.com)", fg_color=CARD_BG)
        self.ddg_user_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ctk.CTkButton(
            row1,
            text="1. Send OTP Email",
            width=130,
            fg_color=CARD_BG_HOVER,
            text_color=ACCENT_BLUE,
            command=self._on_ddg_send_otp,
        ).pack(side="right")

        row2 = ctk.CTkFrame(d_box, fg_color="transparent")
        row2.pack(fill="x", padx=12, pady=(6, 10))
        self.ddg_otp_entry = ctk.CTkEntry(row2, placeholder_text="4-word login passphrase", fg_color=CARD_BG)
        self.ddg_otp_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

        if imaps:
            ctk.CTkButton(
                row2,
                text="⚡ Read Gmail",
                width=98,
                fg_color=CARD_BG_HOVER,
                text_color=ACCENT_BLUE,
                command=self._on_ddg_auto_fetch_imap,
            ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            row2,
            text="2. Verify & Link",
            width=112,
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            text_color="#121212",
            font=ctk.CTkFont(weight="bold"),
            command=self._on_ddg_verify_otp,
        ).pack(side="right")

    def _set_status(self, msg: str, color: str = TEXT_SECONDARY) -> None:
        if self.winfo_exists() and hasattr(self, "status_lbl"):
            self.status_lbl.configure(text=msg, text_color=color)

    def _launch_browser_connect(self) -> None:
        if self._browser_session:
            self._browser_session.stop(terminate_browser=False)
            self._browser_session = None

        start_url = RELAY_SIGNUP_URLS.get(self.provider_id, "https://duckduckgo.com/email")
        self.browser_btn.configure(text="🌐 Browser Session Active (Waiting for Sign-In...)", state="disabled")
        self._set_status("Launching dedicated GhostMail browser window...", ACCENT_BLUE)

        def on_status(msg: str) -> None:
            _safe_ui_call(self, lambda m=msg: self._set_status(m, ACCENT_BLUE))

        def on_hint(hint: Dict[str, Any]) -> None:
            handle = hint.get("duck_handle")
            if handle and hasattr(self, "ddg_user_entry"):
                _safe_ui_call(
                    self,
                    lambda h=handle: (
                        self.ddg_user_entry.delete(0, "end"),
                        self.ddg_user_entry.insert(0, h),
                    ),
                )

        def on_captured(token: str, meta: Dict[str, Any]) -> None:
            ok, msg, _ = self.mail_client.link_relay_account(self.provider_id, token, meta)
            _safe_ui_call(self, lambda: self._on_linked_complete(ok, msg))

        def on_error(err: str) -> None:
            _safe_ui_call(
                self,
                lambda e=err: (
                    self.browser_btn.winfo_exists()
                    and self.browser_btn.configure(
                        text="🌐 Launch Browser Session (Sign Up / Log In)",
                        state="normal",
                    ),
                    self._set_status(e, WARN_YELLOW),
                ),
            )

        self._browser_session = RelayBrowserSession(
            provider_id=self.provider_id,
            start_url=start_url,
            validator_fn=self.mail_client.test_relay_key,
            on_status=on_status,
            on_captured=on_captured,
            on_error=on_error,
            on_hint=on_hint,
        )
        try:
            self._browser_session.start()
        except Exception as ex:
            self._set_status(f"Could not start managed browser ({ex}). Opening default browser instead...", WARN_YELLOW)
            self.browser_btn.configure(text="🌐 Launch Browser Session (Sign Up / Log In)", state="normal")
            webbrowser.open(start_url)

    def _on_sl_direct_login(self) -> None:
        email = self.sl_email_entry.get().strip()
        pw = self.sl_pw_entry.get()
        mfa = self.sl_mfa_entry.get().strip()
        if not email or not pw:
            self._set_status("Enter both SimpleLogin email and password.", DANGER_RED)
            return
        self.sl_login_btn.configure(state="disabled", text="Signing in...")
        self._set_status("Authenticating with SimpleLogin...", TEXT_SECONDARY)

        def worker():
            try:
                res = self.mail_client.login_simplelogin(email, pw, mfa_token=mfa, mfa_key=self._mfa_key)
                if res.get("mfa_required"):
                    self._mfa_key = res.get("mfa_key", "")
                    _safe_ui_call(
                        self,
                        lambda: (
                            self.sl_login_btn.configure(state="normal", text="🔐 Submit 2FA & Link"),
                            self._set_status("2FA enabled: enter your 6-digit authenticator code above and click Submit.", WARN_YELLOW),
                        ),
                    )
                    return
                _safe_ui_call(self, lambda: self._on_linked_complete(True, res.get("status_msg", "Connected to SimpleLogin!")))
            except Exception as ex:
                _safe_ui_call(
                    self,
                    lambda err=str(ex): (
                        self.sl_login_btn.configure(state="normal", text="🔐 Sign In & Link"),
                        self._set_status(err, DANGER_RED),
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()

    def _on_ddg_send_otp(self) -> None:
        handle = self.ddg_user_entry.get().strip()
        if not handle:
            self._set_status("Enter your DuckDuckGo @duck.com handle first.", DANGER_RED)
            return
        self._set_status(f"Requesting 4-word login passphrase for {handle}...", TEXT_SECONDARY)

        def worker():
            ok, msg = self.mail_client.request_duckduckgo_otp(handle)
            _safe_ui_call(self, lambda: self._set_status(msg, ACCENT_GREEN if ok else DANGER_RED))

        threading.Thread(target=worker, daemon=True).start()

    def _on_ddg_auto_fetch_imap(self) -> None:
        self._set_status("Scanning your connected Gmail IMAP inbox for DuckDuckGo passphrase...", TEXT_SECONDARY)

        def worker():
            otp = self.mail_client.fetch_duckduckgo_otp_from_imap()
            if otp:
                _safe_ui_call(
                    self,
                    lambda: (
                        self.ddg_otp_entry.delete(0, "end"),
                        self.ddg_otp_entry.insert(0, otp),
                        self._set_status("Found 4-word DuckDuckGo OTP in Gmail! Click '2. Verify & Link'.", ACCENT_GREEN),
                    ),
                )
            else:
                _safe_ui_call(
                    self,
                    lambda: self._set_status(
                        "No recent DuckDuckGo OTP email found yet. Wait a few seconds and retry or paste the 4 words.",
                        WARN_YELLOW,
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()

    def _on_ddg_verify_otp(self) -> None:
        handle = self.ddg_user_entry.get().strip()
        otp = self.ddg_otp_entry.get().strip()
        if not handle or not otp:
            self._set_status("Enter both your @duck.com handle and the 4-word passphrase.", DANGER_RED)
            return
        self._set_status("Exchanging OTP for permanent DuckDuckGo token...", TEXT_SECONDARY)

        def worker():
            try:
                ok, msg, _ = self.mail_client.complete_duckduckgo_otp(handle, otp)
                _safe_ui_call(self, lambda: self._on_linked_complete(ok, msg))
            except Exception as ex:
                _safe_ui_call(self, lambda err=str(ex): self._set_status(err, DANGER_RED))

        threading.Thread(target=worker, daemon=True).start()

    def _save_manual_token(self) -> None:
        tok = self.token_entry.get().strip()
        if not tok:
            self._set_status("Paste an API token first.", DANGER_RED)
            return
        self._set_status("Verifying token...", TEXT_SECONDARY)

        def worker():
            ok, msg, _ = self.mail_client.link_relay_account(self.provider_id, tok, {"linked_via": "manual_token"})
            _safe_ui_call(self, lambda: self._on_linked_complete(ok, msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_linked_complete(self, ok: bool, msg: str) -> None:
        if self._browser_session:
            self._browser_session.stop(terminate_browser=ok)
            self._browser_session = None
        if not self.winfo_exists():
            return
        if not ok:
            self.browser_btn.configure(text="🌐 Launch Browser Session (Sign Up / Log In)", state="normal")
            self._set_status(msg, DANGER_RED)
            return
        if self.on_linked:
            try:
                self.on_linked(self.provider_id)
            except Exception:
                pass
        self.destroy()

    def _on_close(self) -> None:
        if self._browser_session:
            self._browser_session.stop(terminate_browser=False)
            self._browser_session = None
        self.destroy()


# ============================================================================
# 5. Settings, Profiles, Custom Domains & Inbox Dashboard
# ============================================================================

class SettingsWindow(ctk.CTkToplevel):
    """Modern tabbed GhostMail Hub for Inbox, Profiles, Custom Domains/IMAP, and Settings."""

    def __init__(
        self,
        parent,
        config: ConfigManager,
        mail_client: TempMailManager,
        on_hotkeys_updated: Callable[[str, str], None],
        on_view_full_email: Callable[[Dict[str, Any]], None],
        on_startup_updated: Optional[Callable[[bool], None]] = None,
        initial_tab: Optional[str] = None,
        on_pause_hotkeys: Optional[Callable[[], None]] = None,
        on_resume_hotkeys: Optional[Callable[[], None]] = None,
        get_hotkey_status: Optional[Callable[[], Dict[str, Any]]] = None,
        on_hidden_to_tray: Optional[Callable[[], None]] = None,
        on_quit_app: Optional[Callable[[], None]] = None,
    ):
        super().__init__(parent)
        self.config = config
        self.mail_client = mail_client
        self.on_hotkeys_updated = on_hotkeys_updated
        self.on_view_full_email = on_view_full_email
        self.on_startup_updated = on_startup_updated
        self.on_pause_hotkeys = on_pause_hotkeys
        self.on_resume_hotkeys = on_resume_hotkeys
        self.get_hotkey_status = get_hotkey_status
        self.on_hidden_to_tray = on_hidden_to_tray
        self.on_quit_app = on_quit_app

        self.title("GhostMail Tray — Inbox, Custom Domains & Settings")
        left, top, right, bottom = get_desktop_work_area()
        work_w = max(680, right - left)
        work_h = max(580, bottom - top)
        init_w = min(780, work_w - 40)
        init_h = min(700, work_h - 40)
        init_x = left + max(10, (work_w - init_w) // 2)
        init_y = top + max(10, (work_h - init_h) // 2)
        self._last_normal_geom: Tuple[int, int, int, int] = (init_w, init_h, init_x, init_y)
        self._prev_state: str = "normal"

        self.geometry(f"{init_w}x{init_h}+{init_x}+{init_y}")
        self.minsize(640, 560)
        self.configure(fg_color=BG_COLOR)
        self.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        self._recording_hotkey_target: Optional[str] = None
        self._filter_profile_map: Dict[str, Optional[str]] = {"All Inboxes": None}
        self._create_dialog: Optional[CreateEmailDialog] = None
        self._show_imap_pw = False
        self._restore_guard_job: Optional[str] = None

        self._build_ui()
        if initial_tab:
            try:
                self.tabview.set(initial_tab)
            except Exception:
                pass
        self.bind("<Configure>", self._on_window_configure)
        self.after(30, self._apply_taskbar_style)
        self._init_show_job: Optional[str] = self.after(60, self.show_and_focus)

    def _get_win32_hwnd(self) -> int:
        if sys.platform != "win32":
            return 0
        try:
            w_id = self.winfo_id()
            return int(ctypes.windll.user32.GetParent(w_id) or w_id)
        except Exception:
            return 0

    def _apply_taskbar_style(self) -> None:
        """Ensure Dashboard appears in taskbar/Alt+Tab and never gets hidden behind withdrawn Tk root."""
        if sys.platform != "win32" or not self.winfo_exists():
            return
        hwnd = self._get_win32_hwnd()
        if not hwnd:
            return
        try:
            u32 = ctypes.windll.user32
            ex = u32.GetWindowLongW(hwnd, -20)
            u32.SetWindowLongW(hwnd, -20, (ex | 0x00040000) & ~0x00000080)  # +WS_EX_APPWINDOW -WS_EX_TOOLWINDOW
        except Exception:
            pass

    def _on_window_configure(self, event=None) -> None:
        if event is not None and event.widget is not self:
            return
        try:
            cur_state = self.state()
            if cur_state == "normal" and self.winfo_viewable():
                w, h = self.winfo_width(), self.winfo_height()
                x, y = self.winfo_x(), self.winfo_y()
                left, top, right, bottom = get_desktop_work_area()
                if w >= 500 and h >= 400 and (left - 100) <= x <= (right - 120) and (top - 20) <= y <= (bottom - 120):
                    self._last_normal_geom = (w, h, x, y)
            if self._prev_state in ("zoomed", "iconic", "withdrawn") and cur_state == "normal":
                if self._restore_guard_job:
                    try:
                        self.after_cancel(self._restore_guard_job)
                    except Exception:
                        pass
                self._restore_guard_job = self.after(40, self._ensure_on_screen)
            self._prev_state = cur_state
        except Exception:
            pass

    def _ensure_on_screen(self) -> None:
        """Guarantee restored window is visible and within the desktop work area."""
        if not self.winfo_exists():
            return
        try:
            hwnd = self._get_win32_hwnd()
            cur_state = self.state()
            if cur_state == "zoomed":
                if sys.platform == "win32" and hwnd:
                    ctypes.windll.user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
                return
            if cur_state in ("iconic", "withdrawn"):
                self.deiconify()
                self.state("normal")
                if sys.platform == "win32" and hwnd:
                    ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE

            self.update_idletasks()
            left, top, right, bottom = get_desktop_work_area()
            w = self.winfo_width()
            h = self.winfo_height()
            x = self.winfo_x()
            y = self.winfo_y()
            is_vis = bool(ctypes.windll.user32.IsWindowVisible(hwnd)) if (sys.platform == "win32" and hwnd) else True

            off_screen = (
                not is_vis
                or w < 300
                or h < 250
                or x < (left - 120)
                or x > (right - 100)
                or y < (top - 30)
                or y > (bottom - 100)
            )
            if off_screen:
                nw, nh, nx, ny = self._last_normal_geom
                work_w = max(640, right - left)
                work_h = max(560, bottom - top)
                nw = max(640, min(nw, work_w - 20))
                nh = max(560, min(nh, work_h - 20))
                nx = max(left, min(nx, right - nw))
                ny = max(top, min(ny, bottom - nh))
                self.geometry(f"{nw}x{nh}+{nx}+{ny}")
                self.deiconify()
                if sys.platform == "win32" and hwnd:
                    ctypes.windll.user32.ShowWindow(hwnd, 1)  # SW_SHOWNORMAL
        except Exception as ex:
            logger.debug("Window restore guard warning: %s", ex)

    def hide_to_tray(self) -> None:
        """Hide Dashboard cleanly to the Windows System Tray instead of destroying it."""
        if self.winfo_exists():
            for job_attr in ("_init_show_job", "_restore_guard_job"):
                job = getattr(self, job_attr, None)
                if job:
                    try:
                        self.after_cancel(job)
                    except Exception:
                        pass
                    setattr(self, job_attr, None)
            self.withdraw()
            if self.on_hidden_to_tray:
                try:
                    self.on_hidden_to_tray()
                except Exception:
                    pass

    def show_and_focus(self) -> None:
        """Restore Dashboard from hidden/minimized/maximized state and bring cleanly to foreground."""
        if not self.winfo_exists():
            return
        try:
            self._apply_taskbar_style()
            cur_state = self.state()
            if cur_state == "withdrawn":
                self.deiconify()
                cur_state = self.state()
            if cur_state == "iconic":
                self.state("normal")
            self._ensure_on_screen()
            self.lift()

            if sys.platform == "win32":
                hwnd = self._get_win32_hwnd()
                if hwnd:
                    u32 = ctypes.windll.user32
                    k32 = ctypes.windll.kernel32
                    fg_hwnd = u32.GetForegroundWindow()
                    fg_tid = u32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
                    cur_tid = k32.GetCurrentThreadId()
                    attached = False
                    if fg_tid and fg_tid != cur_tid:
                        attached = bool(u32.AttachThreadInput(cur_tid, fg_tid, True))
                    try:
                        if u32.IsIconic(hwnd):
                            u32.ShowWindow(hwnd, 9)  # SW_RESTORE
                        elif not u32.IsWindowVisible(hwnd):
                            u32.ShowWindow(hwnd, 5)  # SW_SHOW
                        u32.BringWindowToTop(hwnd)
                        u32.SetForegroundWindow(hwnd)
                    finally:
                        if attached:
                            u32.AttachThreadInput(cur_tid, fg_tid, False)

            self.attributes("-topmost", True)
            self.after(70, lambda: self.winfo_exists() and self.attributes("-topmost", False))
            self.focus_force()
        except Exception as ex:
            logger.debug("show_and_focus warning: %s", ex)

    def _build_ui(self) -> None:
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=20, pady=(14, 4))

        ctk.CTkLabel(
            header,
            text="👻 GhostMail Tray",
            font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
            text_color=ACCENT_GREEN,
        ).pack(side="left")

        ctk.CTkLabel(
            header,
            text="Personal, Work & Disposable Mail Hub",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
        ).pack(side="left", padx=12, pady=(4, 0))

        if self.on_quit_app:
            ctk.CTkButton(
                header,
                text="Quit App",
                width=78,
                height=26,
                fg_color=CARD_BG_HOVER,
                hover_color="#452736",
                text_color=DANGER_RED,
                font=ctk.CTkFont(size=11, weight="bold"),
                command=self.on_quit_app,
            ).pack(side="right")

        ctk.CTkButton(
            header,
            text="Hide to Tray",
            width=92,
            height=26,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            text_color=TEXT_SECONDARY,
            font=ctk.CTkFont(size=11),
            command=self.hide_to_tray,
        ).pack(side="right", padx=(0, 6))

        self.tabview = ctk.CTkTabview(
            self,
            fg_color=BG_COLOR,
            segmented_button_fg_color=CARD_BG,
            segmented_button_selected_color="#008947",
            segmented_button_selected_hover_color="#00A859",
            segmented_button_unselected_color=CARD_BG,
            segmented_button_unselected_hover_color=CARD_BG_HOVER,
            text_color=TEXT_PRIMARY,
        )
        self.tabview.pack(fill="both", expand=True, padx=16, pady=(4, 14))

        tab_inbox = self.tabview.add("📬 Inbox & Profiles")
        tab_domains = self.tabview.add("🌐 Custom Domains & IMAP")
        tab_settings = self.tabview.add("⚙️ Hotkeys & Settings")

        self.inbox_scroll = ctk.CTkScrollableFrame(tab_inbox, fg_color="transparent")
        self.inbox_scroll.pack(fill="both", expand=True)

        self.domains_scroll = ctk.CTkScrollableFrame(tab_domains, fg_color="transparent")
        self.domains_scroll.pack(fill="both", expand=True)

        self.settings_scroll = ctk.CTkScrollableFrame(tab_settings, fg_color="transparent")
        self.settings_scroll.pack(fill="both", expand=True)

        self._build_inbox_tab()
        self._build_domains_tab()
        self._build_settings_tab()

    # ------------------------------------------------------------------------
    # TAB 1: Inbox & Profiles
    # ------------------------------------------------------------------------

    def _build_inbox_tab(self) -> None:
        # 1. Active Profile Card
        active_card = ctk.CTkFrame(self.inbox_scroll, fg_color=CARD_BG, corner_radius=10)
        active_card.pack(fill="x", pady=6)

        top_bar = ctk.CTkFrame(active_card, fg_color="transparent")
        top_bar.pack(fill="x", padx=16, pady=(12, 6))

        ctk.CTkLabel(
            top_bar,
            text="Active Email Profile",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        self.active_badge_lbl = ctk.CTkLabel(
            top_bar,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=ACCENT_GREEN,
        )
        self.active_badge_lbl.pack(side="right")

        row = ctk.CTkFrame(active_card, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=(0, 8))

        self.email_entry = ctk.CTkEntry(
            row,
            font=ctk.CTkFont(family="Consolas", size=13, weight="bold"),
            fg_color=INPUT_BG,
            text_color=ACCENT_GREEN,
            border_color=BORDER_COLOR,
        )
        self.email_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.copy_email_btn = ctk.CTkButton(
            row,
            text="Copy",
            width=58,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            text_color=TEXT_PRIMARY,
            command=self._copy_current_email,
        )
        self.copy_email_btn.pack(side="left", padx=(0, 6))

        self.check_now_btn = ctk.CTkButton(
            row,
            text="↻ Check",
            width=74,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            text_color=ACCENT_BLUE,
            command=self._check_mail_now,
        )
        self.check_now_btn.pack(side="left", padx=(0, 6))

        self.rotate_btn = ctk.CTkButton(
            row,
            text="🛡️ Clean Alias",
            width=108,
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            text_color="#121212",
            font=ctk.CTkFont(weight="bold"),
            command=lambda: self._rotate_email(mode="universal"),
        )
        self.rotate_btn.pack(side="left", padx=(0, 6))

        self.temp_rotate_btn = ctk.CTkButton(
            row,
            text="🔄 Temp",
            width=72,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            text_color=TEXT_SECONDARY,
            command=lambda: self._rotate_email(mode="disposable"),
        )
        self.temp_rotate_btn.pack(side="left")

        accept_row = ctk.CTkFrame(active_card, fg_color=INPUT_BG, corner_radius=8)
        accept_row.pack(fill="x", padx=16, pady=(0, 6))

        self.active_acceptance_lbl = ctk.CTkLabel(
            accept_row,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
            anchor="w",
            wraplength=540,
            justify="left",
        )
        self.active_acceptance_lbl.pack(side="left", fill="x", expand=True, padx=10, pady=6)

        self.fix_acceptance_btn = ctk.CTkButton(
            accept_row,
            text="Switch to Clean Alias",
            width=140,
            height=24,
            fg_color=ACCENT_BLUE,
            hover_color="#729fe0",
            text_color="#121212",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._on_fix_acceptance_clicked,
        )

        self.standby_lbl = ctk.CTkLabel(
            active_card,
            text="Standby Inbox: Warming up...",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.standby_lbl.pack(fill="x", padx=16, pady=(0, 2))

        self.active_status_lbl = ctk.CTkLabel(
            active_card,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.active_status_lbl.pack(fill="x", padx=16, pady=(0, 8))
        self.refresh_email_display()
        self._update_standby_status()

        # 2. Saved Profiles Card
        prof_card = ctk.CTkFrame(self.inbox_scroll, fg_color=CARD_BG, corner_radius=10)
        prof_card.pack(fill="x", pady=6)

        prof_header = ctk.CTkFrame(prof_card, fg_color="transparent")
        prof_header.pack(fill="x", padx=16, pady=(12, 6))

        ctk.CTkLabel(
            prof_header,
            text="Saved Profiles (Personal, Work & Disposable)",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        ctk.CTkButton(
            prof_header,
            text="+ Create Custom Email",
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            text_color="#121212",
            font=ctk.CTkFont(size=12, weight="bold"),
            height=28,
            command=self._open_create_dialog,
        ).pack(side="right")

        self.profiles_list_frame = ctk.CTkFrame(prof_card, fg_color="transparent")
        self.profiles_list_frame.pack(fill="x", padx=16, pady=(0, 10))
        self.refresh_profiles_list()

        # 3. Inbox Messages Card
        inbox_card = ctk.CTkFrame(self.inbox_scroll, fg_color=CARD_BG, corner_radius=10)
        inbox_card.pack(fill="x", pady=6)

        inbox_header = ctk.CTkFrame(inbox_card, fg_color="transparent")
        inbox_header.pack(fill="x", padx=16, pady=(12, 8))

        ctk.CTkLabel(
            inbox_header,
            text="Inbox Messages",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        ctk.CTkButton(
            inbox_header,
            text="Clear",
            width=54,
            height=26,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            text_color=TEXT_SECONDARY,
            command=self._clear_filtered_inbox,
        ).pack(side="right", padx=(6, 0))

        self.inbox_filter_menu = ctk.CTkOptionMenu(
            inbox_header,
            values=["All Inboxes"],
            width=220,
            height=26,
            fg_color=INPUT_BG,
            button_color=CARD_BG_HOVER,
            text_color=TEXT_PRIMARY,
            command=lambda _: self.refresh_inbox_feed(),
        )
        self.inbox_filter_menu.pack(side="right")

        self.inbox_list_frame = ctk.CTkFrame(inbox_card, fg_color="transparent")
        self.inbox_list_frame.pack(fill="x", padx=16, pady=(0, 12))
        self._sync_filter_dropdown()
        self.refresh_inbox_feed()

    def refresh_profiles_list(self) -> None:
        if not hasattr(self, "profiles_list_frame") or not self.profiles_list_frame.winfo_exists():
            return
        for child in self.profiles_list_frame.winfo_children():
            child.destroy()

        profiles = self.mail_client.get_all_profiles()
        active_prof = self.mail_client.get_active_profile()
        active_id = active_prof.get("id") if active_prof else None
        all_msgs = self.config.get_inbox_messages()

        if not profiles:
            ctk.CTkLabel(
                self.profiles_list_frame,
                text="No saved profiles yet. Click '+ Create Custom Email' to add a Personal or Work address.",
                font=ctk.CTkFont(size=11),
                text_color=TEXT_MUTED,
            ).pack(pady=8)
            return

        for prof in profiles:
            pid = prof.get("id", "")
            is_active = pid == active_id
            cat = (prof.get("category") or "disposable").lower()
            cat_color = CATEGORY_COLORS.get(cat, ACCENT_GREEN)
            msg_count = sum(1 for m in all_msgs if m.get("profile_id") == pid)

            row = ctk.CTkFrame(
                self.profiles_list_frame,
                fg_color=INPUT_BG,
                corner_radius=8,
                border_width=1.5 if is_active else 1,
                border_color=ACCENT_GREEN if is_active else BORDER_COLOR,
            )
            row.pack(fill="x", pady=3)

            left = ctk.CTkFrame(row, fg_color="transparent")
            left.pack(side="left", fill="x", expand=True, padx=10, pady=6)

            badge_text = f"[{cat.upper()}] {prof.get('label', 'Inbox')}"
            ctk.CTkLabel(
                left,
                text=badge_text,
                font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                text_color=cat_color,
                anchor="w",
            ).pack(anchor="w")

            info = f"{prof.get('address', '')}   •   {prof.get('provider', '')}   •   {msg_count} msg(s)"
            ctk.CTkLabel(
                left,
                text=info,
                font=ctk.CTkFont(family="Consolas", size=11),
                text_color=TEXT_PRIMARY if is_active else TEXT_SECONDARY,
                anchor="w",
            ).pack(anchor="w")

            actions = ctk.CTkFrame(row, fg_color="transparent")
            actions.pack(side="right", padx=8, pady=6)

            if is_active:
                ctk.CTkLabel(
                    actions,
                    text="● Active",
                    font=ctk.CTkFont(size=11, weight="bold"),
                    text_color=ACCENT_GREEN,
                ).pack(side="left", padx=(0, 8))
            else:
                ctk.CTkButton(
                    actions,
                    text="Use",
                    width=52,
                    height=24,
                    fg_color=ACCENT_BLUE,
                    hover_color="#729fe0",
                    text_color="#121212",
                    font=ctk.CTkFont(size=11, weight="bold"),
                    command=lambda target_id=pid: self._switch_profile(target_id),
                ).pack(side="left", padx=(0, 6))

            prof_copy_btn = ctk.CTkButton(
                actions,
                text="Copy",
                width=58,
                height=24,
                fg_color=CARD_BG_HOVER,
                hover_color=BORDER_COLOR,
                text_color=TEXT_PRIMARY,
                font=ctk.CTkFont(size=11),
            )
            prof_copy_btn.configure(
                command=lambda b=prof_copy_btn, addr=prof.get("address", ""): _copy_with_feedback(self, b, addr, "Copy")
            )
            prof_copy_btn.pack(side="left", padx=(0, 6))

            ctk.CTkButton(
                actions,
                text="✕",
                width=28,
                height=24,
                fg_color=CARD_BG_HOVER,
                hover_color="#452736",
                text_color=DANGER_RED,
                font=ctk.CTkFont(size=11, weight="bold"),
                command=lambda target_id=pid: self._delete_profile(target_id),
            ).pack(side="left")

    def _sync_filter_dropdown(self) -> None:
        if not hasattr(self, "inbox_filter_menu") or not self.inbox_filter_menu.winfo_exists():
            return
        current = self.inbox_filter_menu.get()
        self._filter_profile_map = {"All Inboxes": None}
        values = ["All Inboxes"]
        for prof in self.mail_client.get_all_profiles():
            label = f"[{prof.get('label', 'Inbox')}] {prof.get('address', '')}"
            self._filter_profile_map[label] = prof.get("id")
            values.append(label)
        self.inbox_filter_menu.configure(values=values)
        if current not in values:
            self.inbox_filter_menu.set("All Inboxes")

    def refresh_inbox_feed(self) -> None:
        if not hasattr(self, "inbox_list_frame") or not self.inbox_list_frame.winfo_exists():
            return
        for child in self.inbox_list_frame.winfo_children():
            child.destroy()

        selected_label = self.inbox_filter_menu.get() if hasattr(self, "inbox_filter_menu") else "All Inboxes"
        filter_pid = self._filter_profile_map.get(selected_label)
        messages = self.config.get_inbox_messages(profile_id=filter_pid)[:30]

        if not messages:
            ctk.CTkLabel(
                self.inbox_list_frame,
                text="No incoming messages yet. Paste an email or click '↻ Check Mail' to fetch new mail.",
                font=ctk.CTkFont(family="Segoe UI", size=11),
                text_color=TEXT_MUTED,
            ).pack(pady=16)
            return

        for msg in messages:
            item_card = ctk.CTkFrame(self.inbox_list_frame, fg_color=INPUT_BG, corner_radius=8)
            item_card.pack(fill="x", pady=4)

            top_row = ctk.CTkFrame(item_card, fg_color="transparent")
            top_row.pack(fill="x", padx=10, pady=(8, 2))

            prof_lbl = msg.get("profile_label") or "Inbox"
            cat = (msg.get("category") or "disposable").lower()
            cat_color = CATEGORY_COLORS.get(cat, ACCENT_GREEN)

            ctk.CTkLabel(
                top_row,
                text=f"[{prof_lbl}]",
                font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                text_color=cat_color,
            ).pack(side="left", padx=(0, 6))

            ctk.CTkLabel(
                top_row,
                text=msg.get("subject", "(No Subject)"),
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                text_color=TEXT_PRIMARY,
                anchor="w",
            ).pack(side="left")

            time_str = str(msg.get("received_at", ""))
            if "T" in time_str:
                time_str = time_str.split(".")[0].replace("T", " ")
            ctk.CTkLabel(
                top_row,
                text=time_str,
                font=ctk.CTkFont(family="Segoe UI", size=10),
                text_color=TEXT_MUTED,
            ).pack(side="right")

            recipient = msg.get("recipient", "")
            meta_str = f"From: {msg.get('sender', 'Unknown')}" + (f"   •   To: {recipient}" if recipient else "")
            ctk.CTkLabel(
                item_card,
                text=meta_str,
                font=ctk.CTkFont(family="Segoe UI", size=11),
                text_color=TEXT_SECONDARY,
                anchor="w",
            ).pack(fill="x", padx=10, pady=(0, 2))

            if msg.get("snippet"):
                ctk.CTkLabel(
                    item_card,
                    text=msg["snippet"],
                    font=ctk.CTkFont(family="Segoe UI", size=11),
                    text_color=TEXT_MUTED,
                    anchor="w",
                ).pack(fill="x", padx=10, pady=(0, 4))

            act_row = ctk.CTkFrame(item_card, fg_color="transparent")
            act_row.pack(fill="x", padx=10, pady=(2, 8))

            otp = msg.get("otp")
            if otp:
                otp_copy_btn = ctk.CTkButton(
                    act_row,
                    text=f"OTP: {otp}",
                    font=ctk.CTkFont(family="Consolas", size=11, weight="bold"),
                    fg_color=ACCENT_GREEN,
                    text_color="#121212",
                    hover_color="#00C853",
                    height=24,
                    width=102,
                )
                otp_copy_btn.configure(
                    command=lambda b=otp_copy_btn, code=otp: _copy_with_feedback(self, b, code, f"OTP: {code}")
                )
                otp_copy_btn.pack(side="left", padx=(0, 6))

            verify_url = msg.get("verify_url")
            if verify_url:
                ctk.CTkButton(
                    act_row,
                    text="Open Link ↗",
                    font=ctk.CTkFont(family="Segoe UI", size=11),
                    fg_color=CARD_BG_HOVER,
                    text_color=ACCENT_BLUE,
                    hover_color=BORDER_COLOR,
                    height=24,
                    width=88,
                    command=lambda u=verify_url: webbrowser.open(u),
                ).pack(side="left", padx=(0, 6))

            ctk.CTkButton(
                act_row,
                text="View Full Email",
                font=ctk.CTkFont(family="Segoe UI", size=11),
                fg_color=CARD_BG_HOVER,
                text_color=TEXT_PRIMARY,
                hover_color=BORDER_COLOR,
                height=24,
                width=100,
                command=lambda m=msg: self.on_view_full_email(m),
            ).pack(side="right")

    # Legacy alias
    _build_history_card = refresh_inbox_feed

    # ------------------------------------------------------------------------
    # TAB 2: Custom Domains & IMAP
    # ------------------------------------------------------------------------

    def _build_domains_tab(self) -> None:
        # 1. Free Setup Guide Card
        guide = ctk.CTkFrame(self.domains_scroll, fg_color=CARD_BG, corner_radius=10)
        guide.pack(fill="x", pady=6)

        ctk.CTkLabel(
            guide,
            text="How Universal Emails & Custom Domains Work (Pass Strict Sites Like Medium)",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=ACCENT_BLUE,
            anchor="w",
        ).pack(fill="x", padx=16, pady=(12, 4))

        guide_text = (
            "Public temp domains (@maildrop.cc, @euploading.com, @sharklasers.com) are listed on public "
            "blocklists, and strict sites like Medium also block Gmail '+' aliases. Use any of these clean methods:\n"
            "1) Gmail Dot-Trick (Works Right After Adding Gmail Below): Connect Gmail with an App Password and "
            "create clean variants like yo.ur.name@gmail.com or @googlemail.com (no '+' symbol, passes blocklists).\n"
            "2) Free Privacy Relays (@duck.com, @aleeas.com, @anonaddy.me): Unblocked aliases that hide your real "
            "Gmail and forward verification codes straight into your connected IMAP inbox.\n"
            "3) Own Custom Domain Catch-All (100% Universal Everywhere): Point your domain DNS to Cloudflare (free) "
            "or ForwardEmail, set Catch-All (*@yourdomain.com) to your IMAP mailbox or Cloudflare Worker, and list "
            "yourdomain.com below."
        )
        ctk.CTkLabel(
            guide,
            text=guide_text,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
            justify="left",
            wraplength=700,
            anchor="w",
        ).pack(fill="x", padx=16, pady=(0, 12))

        # 2. IMAP Connections Card
        imap_card = ctk.CTkFrame(self.domains_scroll, fg_color=CARD_BG, corner_radius=10)
        imap_card.pack(fill="x", pady=6)

        ctk.CTkLabel(
            imap_card,
            text="IMAP Mailboxes (+Aliases & Custom Domain Catch-All)",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=16, pady=(12, 6))

        self.imap_list_frame = ctk.CTkFrame(imap_card, fg_color="transparent")
        self.imap_list_frame.pack(fill="x", padx=16, pady=(0, 8))
        self.refresh_imap_list()

        # Add IMAP Form
        form = ctk.CTkFrame(imap_card, fg_color=INPUT_BG, corner_radius=8)
        form.pack(fill="x", padx=16, pady=(4, 12))

        ctk.CTkLabel(
            form,
            text="Add IMAP Connection",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 6))

        row1 = ctk.CTkFrame(form, fg_color="transparent")
        row1.pack(fill="x", padx=12, pady=3)

        self.imap_preset_menu = ctk.CTkOptionMenu(
            row1,
            values=list(IMAP_PRESETS.keys()),
            width=200,
            fg_color=CARD_BG,
            button_color=CARD_BG_HOVER,
            command=self._on_imap_preset_change,
        )
        self.imap_preset_menu.pack(side="left", padx=(0, 8))

        self.imap_name_entry = ctk.CTkEntry(row1, placeholder_text="Label (e.g. My Gmail)", fg_color=CARD_BG)
        self.imap_name_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.imap_email_entry = ctk.CTkEntry(row1, placeholder_text="Mailbox Email (you@gmail.com)", fg_color=CARD_BG)
        self.imap_email_entry.pack(side="left", fill="x", expand=True)

        row2 = ctk.CTkFrame(form, fg_color="transparent")
        row2.pack(fill="x", padx=12, pady=3)

        self.imap_host_entry = ctk.CTkEntry(row2, placeholder_text="IMAP Host", fg_color=CARD_BG)
        self.imap_host_entry.insert(0, "imap.gmail.com")
        self.imap_host_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.imap_port_entry = ctk.CTkEntry(row2, width=75, placeholder_text="993", fg_color=CARD_BG)
        self.imap_port_entry.insert(0, "993")
        self.imap_port_entry.pack(side="left", padx=(0, 8))

        self.imap_pw_entry = ctk.CTkEntry(row2, placeholder_text="App Password", show="*", fg_color=CARD_BG)
        self.imap_pw_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

        ctk.CTkButton(
            row2,
            text="👁",
            width=34,
            fg_color=CARD_BG_HOVER,
            command=self._toggle_imap_pw,
        ).pack(side="left")

        row3 = ctk.CTkFrame(form, fg_color="transparent")
        row3.pack(fill="x", padx=12, pady=(3, 8))

        self.imap_domains_entry = ctk.CTkEntry(
            row3,
            placeholder_text="Optional Custom Domains routed here (comma-separated, e.g. mydomain.com, work.io)",
            fg_color=CARD_BG,
        )
        self.imap_domains_entry.pack(side="left", fill="x", expand=True)

        row4 = ctk.CTkFrame(form, fg_color="transparent")
        row4.pack(fill="x", padx=12, pady=(0, 10))

        self.imap_status_lbl = ctk.CTkLabel(
            row4,
            text="",
            font=ctk.CTkFont(size=11),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.imap_status_lbl.pack(side="left", fill="x", expand=True)

        ctk.CTkButton(
            row4,
            text="Test Connection",
            width=120,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            text_color=ACCENT_BLUE,
            command=self._test_imap_form,
        ).pack(side="right", padx=(6, 0))

        ctk.CTkButton(
            row4,
            text="Save IMAP Account",
            width=135,
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            text_color="#121212",
            font=ctk.CTkFont(weight="bold"),
            command=self._save_imap_form,
        ).pack(side="right")

        # 3. Unblocked Privacy Alias Relays Card (DuckDuckGo / SimpleLogin / Addy.io)
        self._build_privacy_relays_card()

        # 4. Cloudflare Email Worker Card
        cfw_card = ctk.CTkFrame(self.domains_scroll, fg_color=CARD_BG, corner_radius=10)
        cfw_card.pack(fill="x", pady=6)

        cfw_top = ctk.CTkFrame(cfw_card, fg_color="transparent")
        cfw_top.pack(fill="x", padx=16, pady=(12, 6))

        ctk.CTkLabel(
            cfw_top,
            text="Cloudflare Email Worker Catch-All (Serverless Custom Domain)",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        ctk.CTkButton(
            cfw_top,
            text="📋 Copy Worker JS",
            width=125,
            height=26,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            text_color=ACCENT_BLUE,
            command=self._copy_worker_script,
        ).pack(side="right")

        self.cfw_list_frame = ctk.CTkFrame(cfw_card, fg_color="transparent")
        self.cfw_list_frame.pack(fill="x", padx=16, pady=(0, 8))
        self.refresh_cfw_list()

        cfw_form = ctk.CTkFrame(cfw_card, fg_color=INPUT_BG, corner_radius=8)
        cfw_form.pack(fill="x", padx=16, pady=(4, 12))

        crow1 = ctk.CTkFrame(cfw_form, fg_color="transparent")
        crow1.pack(fill="x", padx=12, pady=(10, 4))

        self.cfw_name_entry = ctk.CTkEntry(crow1, width=140, placeholder_text="Label (e.g. MyDomain)", fg_color=CARD_BG)
        self.cfw_name_entry.pack(side="left", padx=(0, 8))

        self.cfw_url_entry = ctk.CTkEntry(crow1, placeholder_text="Worker URL (https://mail-catchall.xxx.workers.dev)", fg_color=CARD_BG)
        self.cfw_url_entry.pack(side="left", fill="x", expand=True)

        crow2 = ctk.CTkFrame(cfw_form, fg_color="transparent")
        crow2.pack(fill="x", padx=12, pady=4)

        self.cfw_token_entry = ctk.CTkEntry(crow2, placeholder_text="AUTH_TOKEN", show="*", fg_color=CARD_BG)
        self.cfw_token_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.cfw_domains_entry = ctk.CTkEntry(crow2, placeholder_text="Custom Domains (e.g. mydomain.com)", fg_color=CARD_BG)
        self.cfw_domains_entry.pack(side="left", fill="x", expand=True)

        crow3 = ctk.CTkFrame(cfw_form, fg_color="transparent")
        crow3.pack(fill="x", padx=12, pady=(4, 10))

        self.cfw_status_lbl = ctk.CTkLabel(crow3, text="", font=ctk.CTkFont(size=11), text_color=TEXT_SECONDARY, anchor="w")
        self.cfw_status_lbl.pack(side="left", fill="x", expand=True)

        ctk.CTkButton(
            crow3,
            text="Test Worker",
            width=105,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            text_color=ACCENT_BLUE,
            command=self._test_cfw_form,
        ).pack(side="right", padx=(6, 0))

        ctk.CTkButton(
            crow3,
            text="Save Worker",
            width=110,
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            text_color="#121212",
            font=ctk.CTkFont(weight="bold"),
            command=self._save_cfw_form,
        ).pack(side="right")

    def _build_privacy_relays_card(self) -> None:
        card = ctk.CTkFrame(self.domains_scroll, fg_color=CARD_BG, corner_radius=10)
        card.pack(fill="x", pady=6)

        ctk.CTkLabel(
            card,
            text="🛡️ Privacy Alias Relays (Free Unblocked Domains That Hide Your Gmail)",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=ACCENT_GREEN,
            anchor="w",
        ).pack(fill="x", padx=16, pady=(12, 2))

        ctk.CTkLabel(
            card,
            text=(
                "Connect any free relay token below to generate @duck.com, @aleeas.com, or @anonaddy.me aliases "
                "not on disposable blocklists. Forwarded mail is polled automatically via your saved IMAP inbox."
            ),
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
            wraplength=700,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=16, pady=(0, 8))

        self._relay_entries: Dict[str, ctk.CTkEntry] = {}
        self._relay_status_pills: Dict[str, ctk.CTkLabel] = {}
        self._relay_connect_dialog: Optional[RelayConnectDialog] = None
        self._relay_list_frame = ctk.CTkFrame(card, fg_color="transparent")
        self._relay_list_frame.pack(fill="x", padx=16, pady=(0, 4))

        self.relay_status_lbl = ctk.CTkLabel(
            card,
            text="",
            font=ctk.CTkFont(size=11),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.relay_status_lbl.pack(fill="x", padx=16, pady=(4, 10))
        self.refresh_relays_list()

    def refresh_relays_list(self) -> None:
        if not hasattr(self, "_relay_list_frame") or not self._relay_list_frame.winfo_exists():
            return
        for child in self._relay_list_frame.winfo_children():
            child.destroy()
        self._relay_entries = {}
        self._relay_status_pills = {}

        relay_specs = [
            ("duckduckgo", "DuckDuckGo (@duck.com):", "Bearer token (or click Sign Up / Link)"),
            ("simplelogin", "SimpleLogin (@aleeas.com):", "API key (or click Sign Up / Link)"),
            ("addy_io", "Addy.io (@anonaddy.me):", "API token (or click Sign Up / Link)"),
        ]
        for key_id, label_txt, placeholder in relay_specs:
            acc_info = self.config.get_provider_account(key_id) or {}
            cur_val = self.config.get_provider_key(key_id)
            linked = bool(cur_val)

            box = ctk.CTkFrame(
                self._relay_list_frame,
                fg_color=INPUT_BG,
                corner_radius=8,
                border_width=1,
                border_color=ACCENT_GREEN if linked else BORDER_COLOR,
            )
            box.pack(fill="x", pady=4)

            top_r = ctk.CTkFrame(box, fg_color="transparent")
            top_r.pack(fill="x", padx=10, pady=(8, 4))

            ctk.CTkLabel(
                top_r,
                text=label_txt,
                font=ctk.CTkFont(size=12, weight="bold"),
                text_color=TEXT_PRIMARY,
            ).pack(side="left")

            if linked:
                ident = acc_info.get("email") or "Linked"
                imap_em = acc_info.get("linked_imap_email")
                badge_txt = f"🟢 {ident}" + (f" → Polls {imap_em}" if imap_em else "")
                badge_col = ACCENT_GREEN
            else:
                badge_txt = "⚪ Not connected"
                badge_col = TEXT_MUTED

            pill_lbl = ctk.CTkLabel(
                top_r,
                text=badge_txt,
                font=ctk.CTkFont(size=11),
                text_color=badge_col,
            )
            pill_lbl.pack(side="right")
            self._relay_status_pills[key_id] = pill_lbl

            ctrl_r = ctk.CTkFrame(box, fg_color="transparent")
            ctrl_r.pack(fill="x", padx=10, pady=(0, 8))

            entry = ctk.CTkEntry(ctrl_r, placeholder_text=placeholder, show="*", fg_color=CARD_BG)
            if cur_val:
                entry.insert(0, cur_val)
            entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
            self._relay_entries[key_id] = entry

            ctk.CTkButton(
                ctrl_r,
                text="🔗 Re-link" if linked else "🔗 Sign Up / Link",
                width=120,
                fg_color=ACCENT_BLUE if not linked else CARD_BG_HOVER,
                hover_color="#729fe0" if not linked else BORDER_COLOR,
                text_color="#121212" if not linked else ACCENT_BLUE,
                font=ctk.CTkFont(size=11, weight="bold"),
                command=lambda k=key_id: self._open_relay_connect(k),
            ).pack(side="left", padx=(0, 6))

            save_btn = ctk.CTkButton(
                ctrl_r,
                text="Save & Test",
                width=86,
                fg_color=CARD_BG_HOVER,
                hover_color=BORDER_COLOR,
                text_color=ACCENT_GREEN,
            )
            save_btn.configure(command=lambda k=key_id, e=entry, b=save_btn: self._save_relay_key(k, e, b))
            save_btn.pack(side="left", padx=(0, 4 if linked else 0))

            if linked:
                ctk.CTkButton(
                    ctrl_r,
                    text="✕",
                    width=28,
                    fg_color=CARD_BG_HOVER,
                    hover_color="#452736",
                    text_color=DANGER_RED,
                    command=lambda k=key_id: self._disconnect_relay(k),
                ).pack(side="left")

    def _open_relay_connect(self, key_id: str) -> None:
        if self._relay_connect_dialog and self._relay_connect_dialog.winfo_exists():
            self._relay_connect_dialog.destroy()
        self._relay_connect_dialog = RelayConnectDialog(
            parent=self,
            provider_id=key_id,
            mail_client=self.mail_client,
            on_linked=lambda pid: (
                self.refresh_relays_list(),
                self.refresh_all_views(),
                hasattr(self, "relay_status_lbl")
                and self.relay_status_lbl.winfo_exists()
                and self.relay_status_lbl.configure(
                    text=f"✓ Connected {pid}! You can now generate unblocked {pid} aliases in Tab 1.",
                    text_color=ACCENT_GREEN,
                ),
            ),
        )

    def _disconnect_relay(self, key_id: str) -> None:
        self.mail_client.disconnect_relay_account(key_id)
        self.refresh_relays_list()
        self.refresh_all_views()
        if hasattr(self, "relay_status_lbl") and self.relay_status_lbl.winfo_exists():
            self.relay_status_lbl.configure(text=f"Disconnected {key_id} account.", text_color=TEXT_MUTED)

    def _save_relay_key(self, key_id: str, entry: ctk.CTkEntry, btn: ctk.CTkButton) -> None:
        val = entry.get().strip()
        if not val:
            self.mail_client.disconnect_relay_account(key_id)
            self.refresh_relays_list()
            self.refresh_email_display()
            if hasattr(self, "relay_status_lbl") and self.relay_status_lbl.winfo_exists():
                self.relay_status_lbl.configure(text=f"Cleared {key_id} token.", text_color=TEXT_MUTED)
            return

        btn.configure(text="Testing...", state="disabled")
        if hasattr(self, "relay_status_lbl") and self.relay_status_lbl.winfo_exists():
            self.relay_status_lbl.configure(text=f"Testing {key_id} token & linking to IMAP...", text_color=TEXT_SECONDARY)

        def worker():
            ok, msg, meta = self.mail_client.link_relay_account(key_id, val, {"linked_via": "manual_token"})
            imap_note = f" Linked to {meta.get('linked_imap_email')}." if (ok and meta and meta.get("linked_imap_email")) else ""

            def done():
                if not self.winfo_exists():
                    return
                if ok:
                    self.refresh_relays_list()
                    self.refresh_email_display()
                elif btn.winfo_exists():
                    btn.configure(state="normal", text="Save & Test")
                if hasattr(self, "relay_status_lbl") and self.relay_status_lbl.winfo_exists():
                    self.relay_status_lbl.configure(
                        text=f"{msg}{imap_note}",
                        text_color=ACCENT_GREEN if ok else DANGER_RED,
                    )

            _safe_ui_call(self, done)

        threading.Thread(target=worker, daemon=True).start()

    def refresh_imap_list(self) -> None:
        if not hasattr(self, "imap_list_frame") or not self.imap_list_frame.winfo_exists():
            return
        for child in self.imap_list_frame.winfo_children():
            child.destroy()

        accounts = self.config.get_imap_accounts()
        if not accounts:
            ctk.CTkLabel(
                self.imap_list_frame,
                text="No IMAP accounts configured yet.",
                font=ctk.CTkFont(size=11),
                text_color=TEXT_MUTED,
            ).pack(anchor="w", pady=4)
            return

        for acc in accounts:
            aid = acc.get("id", "")
            row = ctk.CTkFrame(self.imap_list_frame, fg_color=INPUT_BG, corner_radius=8)
            row.pack(fill="x", pady=3)

            doms = ", ".join(acc.get("custom_domains") or []) or "None (+Aliases only)"
            txt = f"{acc.get('name', 'IMAP')} ({acc.get('email', '')})  •  {acc.get('host')}:{acc.get('port')}  •  Domains: {doms}"
            ctk.CTkLabel(row, text=txt, font=ctk.CTkFont(size=11), text_color=TEXT_PRIMARY, anchor="w").pack(
                side="left", fill="x", expand=True, padx=10, pady=8
            )

            ctk.CTkButton(
                row,
                text="Scan Recent 5",
                width=95,
                height=24,
                fg_color=CARD_BG_HOVER,
                text_color=ACCENT_BLUE,
                command=lambda target_id=aid: self._scan_imap_recent(target_id),
            ).pack(side="left", padx=4)

            ctk.CTkButton(
                row,
                text="✕",
                width=28,
                height=24,
                fg_color=CARD_BG_HOVER,
                text_color=DANGER_RED,
                command=lambda target_id=aid: self._delete_imap_account(target_id),
            ).pack(side="left", padx=(0, 8))

    def refresh_cfw_list(self) -> None:
        if not hasattr(self, "cfw_list_frame") or not self.cfw_list_frame.winfo_exists():
            return
        for child in self.cfw_list_frame.winfo_children():
            child.destroy()

        workers = self.config.get_cloudflare_workers()
        if not workers:
            ctk.CTkLabel(
                self.cfw_list_frame,
                text="No Cloudflare Workers configured.",
                font=ctk.CTkFont(size=11),
                text_color=TEXT_MUTED,
            ).pack(anchor="w", pady=4)
            return

        for w in workers:
            wid = w.get("id", "")
            row = ctk.CTkFrame(self.cfw_list_frame, fg_color=INPUT_BG, corner_radius=8)
            row.pack(fill="x", pady=3)

            doms = ", ".join(w.get("domains") or [])
            txt = f"{w.get('name', 'Worker')}  •  {w.get('worker_url', '')}  •  Domains: {doms}"
            ctk.CTkLabel(row, text=txt, font=ctk.CTkFont(size=11), text_color=TEXT_PRIMARY, anchor="w").pack(
                side="left", fill="x", expand=True, padx=10, pady=8
            )

            ctk.CTkButton(
                row,
                text="✕",
                width=28,
                height=24,
                fg_color=CARD_BG_HOVER,
                text_color=DANGER_RED,
                command=lambda target_id=wid: self._delete_cfw(target_id),
            ).pack(side="right", padx=8)

    # ------------------------------------------------------------------------
    # TAB 3: Hotkeys & Settings
    # ------------------------------------------------------------------------

    def _build_settings_tab(self) -> None:
        # Hotkeys Card
        hk_card = ctk.CTkFrame(self.settings_scroll, fg_color=CARD_BG, corner_radius=10)
        hk_card.pack(fill="x", pady=6)

        ctk.CTkLabel(
            hk_card,
            text="Global Shortcuts",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=16, pady=(12, 8))

        row1 = ctk.CTkFrame(hk_card, fg_color="transparent")
        row1.pack(fill="x", padx=16, pady=4)

        ctk.CTkLabel(row1, text="Paste Current Email:", font=ctk.CTkFont(size=12), text_color=TEXT_SECONDARY).pack(side="left")
        self.btn_rec_paste = ctk.CTkButton(
            row1,
            text=self.config.get("hotkey_paste", "alt+e").upper(),
            width=140,
            fg_color=INPUT_BG,
            border_color=ACCENT_BLUE,
            border_width=1,
            text_color=ACCENT_BLUE,
            command=lambda: self._start_recording_hotkey("hotkey_paste", self.btn_rec_paste),
        )
        self.btn_rec_paste.pack(side="right")

        row2 = ctk.CTkFrame(hk_card, fg_color="transparent")
        row2.pack(fill="x", padx=16, pady=(4, 6))

        ctk.CTkLabel(
            row2,
            text="Clear & Paste New Disposable Email:",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).pack(side="left")
        self.btn_rec_burn = ctk.CTkButton(
            row2,
            text=self.config.get("hotkey_burn_paste", "alt+shift+e").upper(),
            width=140,
            fg_color=INPUT_BG,
            border_color=ACCENT_GREEN,
            border_width=1,
            text_color=ACCENT_GREEN,
            command=lambda: self._start_recording_hotkey("hotkey_burn_paste", self.btn_rec_burn),
        )
        self.btn_rec_burn.pack(side="right")

        hk_status_row = ctk.CTkFrame(hk_card, fg_color=INPUT_BG, corner_radius=8)
        hk_status_row.pack(fill="x", padx=16, pady=(4, 12))

        self.lbl_hk_status = ctk.CTkLabel(
            hk_status_row,
            text="Checking hotkey registration...",
            font=ctk.CTkFont(family="Consolas", size=11),
            text_color=TEXT_SECONDARY,
            anchor="w",
            justify="left",
        )
        self.lbl_hk_status.pack(side="left", fill="x", expand=True, padx=10, pady=8)

        ctk.CTkButton(
            hk_status_row,
            text="🔄 Verify Hotkeys",
            width=120,
            height=26,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            text_color=ACCENT_BLUE,
            command=self._reregister_and_refresh_hotkeys,
        ).pack(side="right", padx=10, pady=8)
        self.refresh_hotkey_status()

        # Preferences Card
        pref_card = ctk.CTkFrame(self.settings_scroll, fg_color=CARD_BG, corner_radius=10)
        pref_card.pack(fill="x", pady=6)

        ctk.CTkLabel(
            pref_card,
            text="Automation & System Preferences",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=16, pady=(12, 8))

        self.cb_screen = ctk.CTkCheckBox(
            pref_card,
            text="Enable OS-Level Screen Awareness (Floating Suggestion Pill)",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_PRIMARY,
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            command=self._on_screen_toggle,
        )
        self.cb_screen.pack(anchor="w", padx=16, pady=4)
        if self.config.get("screen_awareness_enabled", True):
            self.cb_screen.select()

        self.cb_autocopy = ctk.CTkCheckBox(
            pref_card,
            text="Auto-Copy OTP Verification Codes to Clipboard on Arrival",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_PRIMARY,
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            command=self._on_autocopy_toggle,
        )
        self.cb_autocopy.pack(anchor="w", padx=16, pady=4)
        if self.config.get("auto_copy_otp", True):
            self.cb_autocopy.select()

        self.cb_poll_all = ctk.CTkCheckBox(
            pref_card,
            text="Receive Mail Across All Saved Profiles (Personal, Work & Temp) in Background",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_PRIMARY,
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            command=self._on_poll_all_toggle,
        )
        self.cb_poll_all.pack(anchor="w", padx=16, pady=4)
        if self.config.get("poll_all_profiles", True):
            self.cb_poll_all.select()

        self.cb_startup = ctk.CTkCheckBox(
            pref_card,
            text="Start GhostMail Tray silently with Windows (Registry Run Key)",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_PRIMARY,
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            command=self._on_startup_toggle,
        )
        self.cb_startup.pack(anchor="w", padx=16, pady=4)
        if ConfigManager.is_start_with_windows_enabled():
            self.cb_startup.select()

        self.cb_hide_terminal = ctk.CTkCheckBox(
            pref_card,
            text="Hide Terminal Console automatically on application launch",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_PRIMARY,
            fg_color=ACCENT_GREEN,
            hover_color="#00C853",
            command=self._on_hide_terminal_toggle,
        )
        self.cb_hide_terminal.pack(anchor="w", padx=16, pady=(4, 8))
        if self.config.get("hide_terminal_on_start", False):
            self.cb_hide_terminal.select()

        rot_row = ctk.CTkFrame(pref_card, fg_color="transparent")
        rot_row.pack(fill="x", padx=16, pady=(2, 12))
        ctk.CTkLabel(
            rot_row,
            text="New+Paste Hotkey Source:",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).pack(side="left", padx=(0, 8))

        self._rot_mode_labels = {
            "auto": "Auto (Universal First)",
            "universal": "Universal Only (Gmail Dot/Relay/Domain)",
            "disposable": "Disposable Only (Mail.tm/Maildrop)",
        }
        self._rot_label_to_mode = {v: k for k, v in self._rot_mode_labels.items()}
        cur_rot_mode = str(self.config.get("rotation_mode", "auto") or "auto").lower()
        self.rot_mode_menu = ctk.CTkOptionMenu(
            rot_row,
            values=list(self._rot_mode_labels.values()),
            fg_color=INPUT_BG,
            button_color=CARD_BG_HOVER,
            text_color=TEXT_PRIMARY,
            command=self._on_rotation_mode_change,
        )
        self.rot_mode_menu.set(self._rot_mode_labels.get(cur_rot_mode, self._rot_mode_labels["auto"]))
        self.rot_mode_menu.pack(side="right", fill="x", expand=True)

        # Optional Provider API Keys Card
        keys_card = ctk.CTkFrame(self.settings_scroll, fg_color=CARD_BG, corner_radius=10)
        keys_card.pack(fill="x", pady=6)

        ctk.CTkLabel(
            keys_card,
            text="Optional Extra Provider API Keys",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=16, pady=(12, 4))

        krow = ctk.CTkFrame(keys_card, fg_color="transparent")
        krow.pack(fill="x", padx=16, pady=(4, 12))

        ctk.CTkLabel(krow, text="TempMail.lol Key:", font=ctk.CTkFont(size=12), text_color=TEXT_SECONDARY).pack(
            side="left", padx=(0, 8)
        )
        self.tempmail_key_entry = ctk.CTkEntry(
            krow,
            placeholder_text="Optional free key from tempmail.lol/account",
            show="*",
            fg_color=INPUT_BG,
        )
        existing_key = self.config.get_provider_key("tempmail_lol")
        if existing_key:
            self.tempmail_key_entry.insert(0, existing_key)
        self.tempmail_key_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.save_key_btn = ctk.CTkButton(
            krow,
            text="Save Key",
            width=85,
            fg_color=CARD_BG_HOVER,
            hover_color=BORDER_COLOR,
            text_color=ACCENT_GREEN,
            command=self._save_provider_key,
        )
        self.save_key_btn.pack(side="right")

    # ------------------------------------------------------------------------
    # Actions & Refresh Helpers
    # ------------------------------------------------------------------------

    def refresh_all_views(self) -> None:
        if not self.winfo_exists():
            return
        self.refresh_email_display()
        self.refresh_profiles_list()
        self._sync_filter_dropdown()
        self.refresh_inbox_feed()
        self.refresh_imap_list()
        self.refresh_relays_list()
        self.refresh_cfw_list()

    def refresh_email_display(self) -> None:
        if not hasattr(self, "email_entry") or not self.email_entry.winfo_exists():
            return
        current = self.mail_client.get_current_email()
        self.email_entry.delete(0, "end")
        self.email_entry.insert(0, current)

        prof = self.mail_client.get_active_profile()
        if prof and hasattr(self, "active_badge_lbl"):
            cat = (prof.get("category") or "disposable").upper()
            lbl = prof.get("label") or cat
            prov = prof.get("provider") or ""
            color = CATEGORY_COLORS.get(cat.lower(), ACCENT_GREEN)
            self.active_badge_lbl.configure(text=f"[{cat}] {lbl}  •  {prov}", text_color=color)

        if hasattr(self, "active_acceptance_lbl") and self.active_acceptance_lbl.winfo_exists():
            info = self.mail_client.get_active_acceptance()
            tier = info.get("tier", "low")
            if tier == "high":
                self.active_acceptance_lbl.configure(
                    text=f"🛡️ {info['badge']} — {info['reason']}",
                    text_color=ACCENT_GREEN,
                )
                self.fix_acceptance_btn.pack_forget()
            elif tier == "medium":
                self.active_acceptance_lbl.configure(
                    text=f"⚠️ {info['badge']} — {info['reason']}",
                    text_color=WARN_YELLOW,
                )
                self.fix_acceptance_btn.configure(
                    text="Switch to Clean Alias" if self.mail_client.has_universal_backend() else "Setup Clean Domain →"
                )
                self.fix_acceptance_btn.pack(side="right", padx=(6, 10), pady=6)
            else:
                self.active_acceptance_lbl.configure(
                    text=f"⚠️ {info['badge']} — {info['reason']}",
                    text_color=DANGER_RED,
                )
                self.fix_acceptance_btn.configure(
                    text="Switch to Clean Alias" if self.mail_client.has_universal_backend() else "Connect Gmail / Domain →"
                )
                self.fix_acceptance_btn.pack(side="right", padx=(6, 10), pady=6)

    def _on_fix_acceptance_clicked(self) -> None:
        if self.mail_client.has_universal_backend():
            self._rotate_email(mode="universal")
        elif hasattr(self, "tabview"):
            self.tabview.set("🌐 Custom Domains & IMAP")

    def _update_standby_status(self) -> None:
        if not self.winfo_exists():
            return
        standby = self.mail_client.get_standby_email()
        if standby:
            self.standby_lbl.configure(
                text=f"Standby Temp Inbox Ready: {standby} (<150ms instant swap)",
                text_color=ACCENT_GREEN,
            )
        else:
            self.standby_lbl.configure(
                text="Standby Temp Inbox: Warming up in background...",
                text_color=TEXT_MUTED,
            )
        self.after(2000, self._update_standby_status)

    def _copy_current_email(self) -> None:
        email = self.mail_client.get_current_email() or self.email_entry.get().strip()
        if not email:
            self.active_status_lbl.configure(text="No active email address to copy.", text_color=DANGER_RED)
            return
        if _copy_with_feedback(self, self.copy_email_btn, email, "Copy"):
            self.active_status_lbl.configure(text=f"✓ Copied {email} to clipboard.", text_color=ACCENT_GREEN)
        else:
            self.active_status_lbl.configure(text="Clipboard busy — please try again.", text_color=DANGER_RED)

    def _check_mail_now(self) -> None:
        self.check_now_btn.configure(text="Checking...")
        self.active_status_lbl.configure(text="Checking inbox for new messages...", text_color=TEXT_SECONDARY)
        self.mail_client.check_now()
        self.after(
            1200,
            lambda: self.winfo_exists() and (
                self.check_now_btn.configure(text="↻ Check"),
                self.active_status_lbl.configure(text="Inbox check triggered.", text_color=TEXT_MUTED),
            ),
        )

    def _rotate_email(self, mode: Optional[str] = None) -> None:
        self.rotate_btn.configure(state="disabled")
        if hasattr(self, "temp_rotate_btn"):
            self.temp_rotate_btn.configure(state="disabled")
        self.rotate_btn.configure(text="Rotating...")
        msg = "Generating unblocked Universal alias..." if mode == "universal" else "Generating fresh inbox..."
        self.active_status_lbl.configure(text=msg, text_color=TEXT_SECONDARY)

        def task():
            new_email = ""
            err_msg = ""
            try:
                new_email = self.mail_client.burn_and_rotate_inbox(mode=mode)
            except Exception as ex:
                logger.error("Rotate inbox failed: %s", ex)
                err_msg = str(ex)
            _safe_ui_call(self, lambda: self._on_rotated_done(new_email, err_msg))

        threading.Thread(target=task, daemon=True).start()

    def _on_rotated_done(self, new_email: str = "", err_msg: str = "") -> None:
        if not self.winfo_exists():
            return
        self.rotate_btn.configure(state="normal", text="🛡️ Clean Alias")
        if hasattr(self, "temp_rotate_btn"):
            self.temp_rotate_btn.configure(state="normal")
        if err_msg or not new_email:
            reason = err_msg or "No address was returned by the mail provider."
            self.active_status_lbl.configure(text=f"Rotate failed: {reason}", text_color=DANGER_RED)
            messagebox.showerror("GhostMail — Rotation Failed", f"Could not generate a new email:\n{reason}", parent=self)
            return
        self.refresh_all_views()
        self.active_status_lbl.configure(text=f"✓ Active inbox: {new_email}", text_color=ACCENT_GREEN)

    def _open_create_dialog(self) -> None:
        if self._create_dialog and self._create_dialog.winfo_exists():
            self._create_dialog.lift()
            self._create_dialog.focus_force()
            return
        self._create_dialog = CreateEmailDialog(
            parent=self,
            mail_client=self.mail_client,
            on_created=lambda _: self.refresh_all_views(),
            on_open_custom_domains=lambda: self.tabview.set("🌐 Custom Domains & IMAP"),
        )

    def _switch_profile(self, profile_id: str) -> None:
        self.mail_client.switch_profile(profile_id)
        self.refresh_all_views()

    def _delete_profile(self, profile_id: str) -> None:
        self.mail_client.delete_profile(profile_id)
        self.refresh_all_views()

    def _clear_filtered_inbox(self) -> None:
        selected_label = self.inbox_filter_menu.get()
        filter_pid = self._filter_profile_map.get(selected_label)
        self.config.clear_inbox_messages(profile_id=filter_pid)
        self.refresh_inbox_feed()

    # --- IMAP & Cloudflare Worker Handlers ---

    def _on_imap_preset_change(self, preset_name: str) -> None:
        preset = IMAP_PRESETS.get(preset_name)
        if not preset:
            return
        self.imap_host_entry.delete(0, "end")
        self.imap_host_entry.insert(0, preset.get("host", ""))
        self.imap_port_entry.delete(0, "end")
        self.imap_port_entry.insert(0, str(preset.get("port", 993)))

    def _toggle_imap_pw(self) -> None:
        self._show_imap_pw = not self._show_imap_pw
        self.imap_pw_entry.configure(show="" if self._show_imap_pw else "*")

    def _collect_imap_form(self) -> Dict[str, Any]:
        email_addr = self.imap_email_entry.get().strip().lower()
        custom_raw = self.imap_domains_entry.get().strip()
        domains = [sanitize_domain(d) for d in custom_raw.split(",") if sanitize_domain(d)]
        return {
            "name": self.imap_name_entry.get().strip() or email_addr or "IMAP Account",
            "email": email_addr,
            "username": email_addr,
            "host": self.imap_host_entry.get().strip(),
            "port": int(self.imap_port_entry.get().strip() or 993),
            "password": self.imap_pw_entry.get(),
            "use_ssl": True,
            "custom_domains": domains,
        }

    def _test_imap_form(self) -> None:
        cfg = self._collect_imap_form()
        self.imap_status_lbl.configure(text="Testing IMAP connection...", text_color=TEXT_SECONDARY)

        def worker():
            ok, msg, _ = self.mail_client.test_imap_connection(cfg)
            color = ACCENT_GREEN if ok else DANGER_RED
            _safe_ui_call(self, lambda: self.imap_status_lbl.configure(text=msg, text_color=color))

        threading.Thread(target=worker, daemon=True).start()

    def _save_imap_form(self) -> None:
        cfg = self._collect_imap_form()
        if not cfg["email"] or not cfg["host"] or not cfg["password"]:
            self.imap_status_lbl.configure(text="Email, IMAP host, and App Password are required.", text_color=DANGER_RED)
            return

        # Prevent saving consumer public domains or arbitrary subdomains (like sub.gmail.com) as custom domains
        bad_customs = []
        for dom in cfg.get("custom_domains", []):
            if dom in CONSUMER_TRUSTED_DOMAINS or any(dom.endswith(f".{c}") for c in CONSUMER_TRUSTED_DOMAINS):
                bad_customs.append(dom)
        if bad_customs:
            self.imap_status_lbl.configure(
                text=(
                    f"'{bad_customs[0]}' is a public provider domain/subdomain and cannot receive custom DNS routing. "
                    "Leave Custom Domains blank and use built-in Gmail Dot-Trick instead!"
                ),
                text_color=DANGER_RED,
            )
            return

        self.imap_status_lbl.configure(text="Verifying & saving...", text_color=TEXT_SECONDARY)

        def worker():
            ok, msg, max_uid = self.mail_client.test_imap_connection(cfg)
            if ok:
                cfg["last_uid"] = max_uid
            saved = self.config.upsert_imap_account(cfg)

            def done():
                self.refresh_imap_list()
                self.refresh_email_display()
                if ok:
                    self.imap_status_lbl.configure(
                        text=f"Saved '{saved['name']}'! Ready in '+ Create Custom Email'.",
                        text_color=ACCENT_GREEN,
                    )
                else:
                    self.imap_status_lbl.configure(
                        text=f"Saved, but connection check warned: {msg}",
                        text_color=WARN_YELLOW,
                    )

            _safe_ui_call(self, done)

        threading.Thread(target=worker, daemon=True).start()

    def _scan_imap_recent(self, imap_id: str) -> None:
        self.imap_status_lbl.configure(text="Scanning recent 5 IMAP messages...", text_color=TEXT_SECONDARY)

        def worker():
            count = self.mail_client.scan_imap_recent(imap_id, limit=5)
            _safe_ui_call(
                self,
                lambda: (
                    self.refresh_inbox_feed(),
                    self.imap_status_lbl.configure(
                        text=f"Scanned recent mail: matched {count} message(s) for saved profiles.",
                        text_color=ACCENT_GREEN,
                    ),
                ),
            )

        threading.Thread(target=worker, daemon=True).start()

    def _delete_imap_account(self, imap_id: str) -> None:
        self.config.delete_imap_account(imap_id)
        self.refresh_imap_list()

    def _collect_cfw_form(self) -> Dict[str, Any]:
        raw_doms = self.cfw_domains_entry.get().strip()
        domains = [sanitize_domain(d) for d in raw_doms.split(",") if sanitize_domain(d)]
        return {
            "name": self.cfw_name_entry.get().strip() or "Cloudflare Catch-All",
            "worker_url": self.cfw_url_entry.get().strip().rstrip("/"),
            "auth_token": self.cfw_token_entry.get().strip(),
            "domains": domains,
        }

    def _test_cfw_form(self) -> None:
        cfg = self._collect_cfw_form()
        self.cfw_status_lbl.configure(text="Testing Worker endpoint...", text_color=TEXT_SECONDARY)

        def worker():
            ok, msg = self.mail_client.test_cloudflare_worker(cfg)
            color = ACCENT_GREEN if ok else DANGER_RED
            _safe_ui_call(self, lambda: self.cfw_status_lbl.configure(text=msg, text_color=color))

        threading.Thread(target=worker, daemon=True).start()

    def _save_cfw_form(self) -> None:
        cfg = self._collect_cfw_form()
        if not cfg["worker_url"] or not cfg["domains"]:
            self.cfw_status_lbl.configure(text="Worker URL and at least one domain are required.", text_color=DANGER_RED)
            return
        self.config.upsert_cloudflare_worker(cfg)
        self.refresh_cfw_list()
        self.cfw_status_lbl.configure(text="Saved Cloudflare Worker endpoint!", text_color=ACCENT_GREEN)

    def _delete_cfw(self, worker_id: str) -> None:
        self.config.delete_cloudflare_worker(worker_id)
        self.refresh_cfw_list()

    def _copy_worker_script(self) -> None:
        base_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        script_path = os.path.join(base_dir, "cloudflare_worker.js")
        if not os.path.exists(script_path):
            script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cloudflare_worker.js")
        if os.path.exists(script_path):
            with open(script_path, "r", encoding="utf-8") as f:
                if safe_copy_to_clipboard(self, f.read()):
                    self.cfw_status_lbl.configure(text="Copied cloudflare_worker.js to clipboard!", text_color=ACCENT_GREEN)
                else:
                    self.cfw_status_lbl.configure(text="Clipboard busy — failed to copy script.", text_color=DANGER_RED)
        else:
            self.cfw_status_lbl.configure(text="cloudflare_worker.js not found beside script.", text_color=DANGER_RED)

    # --- Settings Handlers ---

    def _on_screen_toggle(self) -> None:
        self.config.set("screen_awareness_enabled", bool(self.cb_screen.get()))

    def _on_autocopy_toggle(self) -> None:
        self.config.set("auto_copy_otp", bool(self.cb_autocopy.get()))

    def _on_poll_all_toggle(self) -> None:
        self.config.set("poll_all_profiles", bool(self.cb_poll_all.get()))

    def _on_startup_toggle(self) -> None:
        val = bool(self.cb_startup.get())
        ConfigManager.set_start_with_windows(val)
        self.config.set("start_with_windows", val)
        if self.on_startup_updated:
            try:
                self.on_startup_updated(val)
            except Exception:
                pass

    def _on_hide_terminal_toggle(self) -> None:
        self.config.set("hide_terminal_on_start", bool(self.cb_hide_terminal.get()))

    def _on_rotation_mode_change(self, selected_label: str) -> None:
        mode = self._rot_label_to_mode.get(selected_label, "auto")
        self.config.set("rotation_mode", mode)

    def _save_provider_key(self) -> None:
        key = self.tempmail_key_entry.get().strip()
        self.config.set_provider_key("tempmail_lol", key)
        self.save_key_btn.configure(text="✓ Saved")
        self.after(1500, lambda: self.winfo_exists() and self.save_key_btn.configure(text="Save Key"))

    def refresh_startup_checkbox(self) -> None:
        if hasattr(self, "cb_startup"):
            if ConfigManager.is_start_with_windows_enabled():
                self.cb_startup.select()
            else:
                self.cb_startup.deselect()

    def _start_recording_hotkey(self, config_key: str, btn: ctk.CTkButton) -> None:
        if self._recording_hotkey_target:
            return
        self._recording_hotkey_target = config_key
        if self.on_pause_hotkeys:
            try:
                self.on_pause_hotkeys()
            except Exception:
                pass
        btn.configure(text="Press shortcut...", fg_color=DANGER_RED, text_color="#121212")

        def record_thread():
            try:
                recorded = keyboard.read_hotkey(suppress=False)
                _safe_ui_call(self, lambda: self._on_hotkey_recorded(config_key, btn, recorded))
            except Exception as ex:
                logger.error("Hotkey record error: %s", ex)
                _safe_ui_call(self, lambda: self._on_hotkey_recorded(config_key, btn, ""))

        threading.Thread(target=record_thread, daemon=True).start()

    def refresh_hotkey_status(self) -> None:
        if not hasattr(self, "lbl_hk_status") or not self.lbl_hk_status.winfo_exists():
            return
        if not self.get_hotkey_status:
            self.lbl_hk_status.configure(text="Hotkey diagnostics unavailable.", text_color=TEXT_MUTED)
            return
        st = self.get_hotkey_status()
        p = st.get("paste", {})
        b = st.get("burn", {})
        p_mark = "✓" if p.get("ok") else "✕"
        b_mark = "✓" if b.get("ok") else "✕"
        p_err = f" [{p.get('error')}]" if p.get("error") else ""
        b_err = f" [{b.get('error')}]" if b.get("error") else ""
        summary = (
            f"{p_mark} Paste ({str(p.get('combo', '')).upper()}): {p.get('backend', 'Unknown')}{p_err}\n"
            f"{b_mark} New+Paste ({str(b.get('combo', '')).upper()}): {b.get('backend', 'Unknown')}{b_err}"
        )
        all_ok = bool(p.get("ok")) and bool(b.get("ok"))
        self.lbl_hk_status.configure(text=summary, text_color=ACCENT_GREEN if all_ok else WARN_YELLOW)

    def _reregister_and_refresh_hotkeys(self) -> None:
        p = self.config.get("hotkey_paste", "alt+e")
        b = self.config.get("hotkey_burn_paste", "alt+shift+e")
        self.on_hotkeys_updated(p, b)
        self.after(150, self.refresh_hotkey_status)

    def _on_hotkey_recorded(self, config_key: str, btn: ctk.CTkButton, hotkey_str: str) -> None:
        self._recording_hotkey_target = None
        norm = normalize_hotkey_string(hotkey_str)
        # Ignore Escape or lone modifier key presses without a main key
        parts = [p for p in norm.split("+") if p]
        non_mods = [p for p in parts if p not in ("ctrl", "alt", "shift", "win")]

        if norm and norm != "esc" and non_mods:
            self.config.set(config_key, norm)
            btn.configure(
                text=norm.upper(),
                fg_color=INPUT_BG,
                text_color=ACCENT_BLUE if "paste" in config_key else ACCENT_GREEN,
            )
            p = self.config.get("hotkey_paste", "alt+e")
            b = self.config.get("hotkey_burn_paste", "alt+shift+e")
            self.on_hotkeys_updated(p, b)
            self.after(150, self.refresh_hotkey_status)
        else:
            default_val = "alt+e" if config_key == "hotkey_paste" else "alt+shift+e"
            current = self.config.get(config_key, default_val).upper()
            btn.configure(
                text=current,
                fg_color=INPUT_BG,
                text_color=ACCENT_BLUE if config_key == "hotkey_paste" else ACCENT_GREEN,
            )
            if self.on_resume_hotkeys:
                try:
                    self.on_resume_hotkeys()
                except Exception:
                    pass
            self.after(150, self.refresh_hotkey_status)
