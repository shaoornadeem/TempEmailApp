"""GhostMail Tray - OS-Level Screen Awareness & Non-Activating Suggestion Pill.

Monitors focused controls across Chrome, Edge, Brave, Firefox, and native Windows apps
using Windows UI Automation (uiautomation). Positions a sleek non-activating floating pill
(WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST) above email input fields without
stealing keyboard focus.
"""

import re
import time
import ctypes
import logging
import threading
import tkinter as tk
from typing import Callable, Optional

import uiautomation as auto
from config_manager import ConfigManager

logger = logging.getLogger("GhostMail.ScreenWatcher")

# Win32 Constants
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008

SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = -1

# Heuristic pattern matching email and sign-in fields
EMAIL_FIELD_REGEX = re.compile(
    r"(?i)(e-?mail|user\s*name|login|identifier|sign\s*in|account|credential)"
)


class FloatingSuggestionPill:
    """Non-activating floating dark-mode pill positioned above active email fields."""

    def __init__(
        self,
        root: tk.Tk,
        on_paste_callback: Callable[[Optional[int]], None],
        on_burn_and_paste_callback: Callable[[Optional[int]], None],
    ):
        self.root = root
        self.on_paste_callback = on_paste_callback
        self.on_burn_and_paste_callback = on_burn_and_paste_callback

        self.pill_window: Optional[tk.Toplevel] = None
        self.hwnd: Optional[int] = None
        self.visible = False
        self.target_hwnd: Optional[int] = None
        self.current_email = ""

        self.width = 305
        self.height = 36

        self._create_pill_window()

    def _create_pill_window(self) -> None:
        """Create and style the borderless, non-activating suggestion pill."""
        self.pill_window = tk.Toplevel(self.root)
        self.pill_window.withdraw()
        self.pill_window.overrideredirect(True)
        self.pill_window.attributes("-topmost", True)
        self.pill_window.configure(bg="#1E1E2E")

        self.container = tk.Frame(
            self.pill_window,
            bg="#1E1E2E",
            highlightbackground="#00E676",
            highlightcolor="#00E676",
            highlightthickness=1.5,
        )
        self.container.pack(fill="both", expand=True)

        self.paste_btn = tk.Label(
            self.container,
            text="⚡ GhostMail...",
            font=("Segoe UI", 9, "bold"),
            bg="#1E1E2E",
            fg="#CDD6F4",
            cursor="hand2",
            padx=8,
            pady=4,
        )
        self.paste_btn.pack(side="left", fill="both", expand=True)
        self.paste_btn.bind("<Enter>", lambda e: self.paste_btn.configure(bg="#252538", fg="#00E676"))
        self.paste_btn.bind("<Leave>", lambda e: self.paste_btn.configure(bg="#1E1E2E", fg="#CDD6F4"))
        self.paste_btn.bind("<Button-1>", self._on_paste_click)

        divider = tk.Frame(self.container, bg="#313244", width=1)
        divider.pack(side="left", fill="y", pady=4)

        self.burn_btn = tk.Label(
            self.container,
            text="🔄 New",
            font=("Segoe UI", 9, "bold"),
            bg="#1E1E2E",
            fg="#89B4FA",
            cursor="hand2",
            padx=8,
            pady=4,
        )
        self.burn_btn.pack(side="right", fill="both")
        self.burn_btn.bind("<Enter>", lambda e: self.burn_btn.configure(bg="#252538", fg="#A6E3A1"))
        self.burn_btn.bind("<Leave>", lambda e: self.burn_btn.configure(bg="#1E1E2E", fg="#89B4FA"))
        self.burn_btn.bind("<Button-1>", self._on_burn_click)

        self.pill_window.update_idletasks()
        self._apply_win32_styles()

    def _apply_win32_styles(self) -> None:
        """Apply WS_EX_NOACTIVATE and WS_EX_TOOLWINDOW so the pill never steals focus."""
        if not self.pill_window:
            return
        try:
            w_id = self.pill_window.winfo_id()
            self.hwnd = ctypes.windll.user32.GetParent(w_id) or w_id
            if self.hwnd:
                cur_style = ctypes.windll.user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE)
                new_style = cur_style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
                ctypes.windll.user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, new_style)
        except Exception as ex:
            logger.warning("Failed to set Win32 styles on suggestion pill: %s", ex)

    def show(
        self,
        x: int,
        y: int,
        email: str,
        target_hwnd: Optional[int] = None,
        profile_label: Optional[str] = None,
    ) -> None:
        """Display the suggestion pill at specified coordinates."""
        if not self.pill_window:
            return

        self.target_hwnd = target_hwnd
        self.current_email = email

        prefix = f"[{profile_label}] " if profile_label and profile_label.lower() != "disposable" else ""
        display_email = f"{prefix}{email}"
        if len(display_email) > 28:
            display_email = display_email[:25] + "..."
        self.paste_btn.configure(text=f"⚡ {display_email}")

        self.pill_window.geometry(f"{self.width}x{self.height}+{x}+{y}")
        self.pill_window.deiconify()
        self.visible = True

        if self.hwnd:
            ctypes.windll.user32.SetWindowPos(
                self.hwnd,
                HWND_TOPMOST,
                x,
                y,
                self.width,
                self.height,
                SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )

    def hide(self) -> None:
        """Hide the suggestion pill."""
        if self.visible and self.pill_window:
            self.visible = False
            self.pill_window.withdraw()

    def _on_paste_click(self, event=None) -> None:
        self.hide()
        if self.target_hwnd:
            ctypes.windll.user32.SetForegroundWindow(self.target_hwnd)
        self.on_paste_callback(self.target_hwnd)

    def _on_burn_click(self, event=None) -> None:
        self.hide()
        if self.target_hwnd:
            ctypes.windll.user32.SetForegroundWindow(self.target_hwnd)
        self.on_burn_and_paste_callback(self.target_hwnd)


class ScreenWatcher:
    """Background monitor using Windows UI Automation to detect active email fields."""

    def __init__(
        self,
        config: ConfigManager,
        get_current_email_fn: Callable[[], str],
        pill: FloatingSuggestionPill,
        get_profile_label_fn: Optional[Callable[[], str]] = None,
    ):
        self.config = config
        self.get_current_email_fn = get_current_email_fn
        self.pill = pill
        self.get_profile_label_fn = get_profile_label_fn

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._last_control_id: Optional[str] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="GhostMail-ScreenWatcher",
            daemon=True,
        )
        self._thread.start()
        logger.info("Screen Awareness watcher thread started.")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        logger.info("Screen Awareness watcher thread stopped.")

    def _run_loop(self) -> None:
        try:
            with auto.UIAutomationInitializerInThread():
                while not self._stop_event.is_set():
                    if not self.config.get("screen_awareness_enabled", True):
                        if self.pill.visible:
                            self.pill.root.after(0, self.pill.hide)
                        time.sleep(0.5)
                        continue

                    try:
                        self._inspect_focused_control()
                    except Exception as ex:
                        logger.debug("Control inspection exception: %s", ex)

                    time.sleep(0.35)
        except Exception as ex:
            logger.error("ScreenWatcher thread fatal exception: %s", ex)

    def _inspect_focused_control(self) -> None:
        ctrl = auto.GetFocusedControl()
        if not ctrl:
            self._clear_active()
            return

        type_name = getattr(ctrl, "ControlTypeName", "")
        if type_name not in ("EditControl", "ComboBoxControl"):
            self._clear_active()
            return

        name = ""
        auto_id = ""
        help_text = ""
        acc_key = ""
        class_name = ""

        try:
            name = ctrl.Name or ""
        except Exception:
            pass
        try:
            auto_id = ctrl.AutomationId or ""
        except Exception:
            pass
        try:
            help_text = ctrl.HelpText or ""
        except Exception:
            pass
        try:
            acc_key = ctrl.AcceleratorKey or ""
        except Exception:
            pass
        try:
            class_name = ctrl.ClassName or ""
        except Exception:
            pass

        combined_attributes = f"{name} {auto_id} {help_text} {acc_key} {class_name}"
        if not EMAIL_FIELD_REGEX.search(combined_attributes):
            self._clear_active()
            return

        try:
            rect = ctrl.BoundingRectangle
            if not rect or rect.width() < 20 or rect.height() < 10:
                self._clear_active()
                return

            ctrl_id = f"{ctrl.NativeWindowHandle}:{rect.left}:{rect.top}"
            target_hwnd = ctrl.NativeWindowHandle or ctypes.windll.user32.GetForegroundWindow()

            pill_x = rect.left
            pill_y = rect.top - 38
            if pill_y < 10:
                pill_y = rect.bottom + 6

            email = self.get_current_email_fn()
            if not email:
                return
            label = self.get_profile_label_fn() if self.get_profile_label_fn else None

            self._last_control_id = ctrl_id
            self.pill.root.after(0, self.pill.show, pill_x, pill_y, email, target_hwnd, label)

        except Exception as ex:
            logger.debug("Bounding rectangle extraction error: %s", ex)
            self._clear_active()

    def _clear_active(self) -> None:
        if self._last_control_id is not None or self.pill.visible:
            self._last_control_id = None
            self.pill.root.after(0, self.pill.hide)
