"""GhostMail Tray - Main Application Entry Point.

Production-ready Windows System Tray application for disposable, personal, and work emails:
- Single-instance mutex lock with named-event activation (re-launching brings up Dashboard)
- Native vector-style dynamic tray icon (pystray + Pillow) with reliable left-click show/restore
- Thread-safe UI event queue + Win32 PostMessageW wakeup (zero cross-thread Tcl calls)
- OS-wide screen awareness for email/login input fields (uiautomation)
- Global hotkeys (Win32 RegisterHotKey + keyboard fallback)
- Multi-provider free domains + Custom Domains & +Aliases (IMAP / Cloudflare Worker)
- Persistent Personal & Work profiles with adaptive multi-profile polling
"""

import sys
import os
import queue
import ctypes
import logging
from logging.handlers import RotatingFileHandler
import threading
import tkinter as tk
from typing import Any, Callable, Dict, List, Optional

ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0x00000000
MUTEX_NAME = "Local\\GhostMailTray_SingleInstance_Mutex"
SHOW_EVENT_NAME = "Local\\GhostMailTray_ShowDashboard_Event"


def _configure_logging() -> logging.Logger:
    log_dir = os.path.expanduser(os.path.join("~", ".ghostmail_tray"))
    try:
        os.makedirs(log_dir, exist_ok=True)
        log_file = os.path.join(log_dir, "ghostmail.log")
        handlers: List[logging.Handler] = [
            logging.StreamHandler(),
            RotatingFileHandler(log_file, maxBytes=512 * 1024, backupCount=2, encoding="utf-8"),
        ]
    except Exception:
        handlers = [logging.StreamHandler()]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [%(name)s]: %(message)s",
        handlers=handlers,
    )
    return logging.getLogger("GhostMail.Main")


logger = _configure_logging()


def ensure_single_instance() -> Optional[int]:
    """Acquire single-instance mutex; if already running, signal existing instance to show Dashboard."""
    kernel32 = ctypes.windll.kernel32
    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    last_error = kernel32.GetLastError()
    if last_error == ERROR_ALREADY_EXISTS:
        # Try signaling the already-running instance to pop open its Dashboard
        ev = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_EVENT_NAME)
        if ev:
            kernel32.SetEvent(ev)
            kernel32.CloseHandle(ev)
            if mutex:
                kernel32.CloseHandle(mutex)
            sys.exit(0)

        user32 = ctypes.windll.user32
        user32.MessageBoxW(
            0,
            "GhostMail Tray is already running in the Windows System Tray.\n\n"
            "Look for the ghost icon in the notification area (or check GhostMailTray.exe / pythonw.exe in Task Manager).",
            "GhostMail Tray",
            0x40,
        )
        if mutex:
            kernel32.CloseHandle(mutex)
        sys.exit(0)
    return mutex


def create_show_dashboard_event() -> Optional[int]:
    """Create the named auto-reset wake-up event immediately so second launches never block."""
    if sys.platform != "win32":
        return None
    return ctypes.windll.kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)


if __name__ == "__main__":
    # Acquire mutex and wake-up event BEFORE importing heavy GUI/automation dependencies
    _EARLY_MUTEX = ensure_single_instance()
    _EARLY_SHOW_EVENT = create_show_dashboard_event()
else:
    _EARLY_MUTEX = None
    _EARLY_SHOW_EVENT = None

import customtkinter as ctk
from PIL import Image, ImageDraw
import pystray
import pyperclip

from config_manager import ConfigManager
from console_manager import ConsoleManager
from mail_client import TempMailManager
from screen_watcher import FloatingSuggestionPill, ScreenWatcher
from hotkey_manager import HotkeyManager
from ui_views import (
    CreateEmailDialog,
    EmailViewerModal,
    MiniStatusBadge,
    SettingsWindow,
    ToastNotification,
    safe_copy_to_clipboard,
)


def create_vector_tray_icon(accent_color: str = "#00E676") -> Image.Image:
    """Dynamically draw a crisp 64x64 vector-style RGBA tray icon in code."""
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle(
        [4, 4, 60, 60],
        radius=14,
        fill=(30, 30, 46, 255),
        outline=(0, 230, 118, 255),
        width=2,
    )
    draw.rounded_rectangle(
        [14, 22, 50, 48],
        radius=3,
        fill=(24, 24, 37, 255),
        outline=(0, 230, 118, 255),
        width=2,
    )
    draw.polygon(
        [(14, 23), (50, 23), (32, 37)],
        fill=(49, 50, 68, 255),
        outline=(0, 230, 118, 255),
    )
    draw.ellipse(
        [44, 10, 54, 20],
        fill=(0, 230, 118, 255),
        outline=(255, 255, 255, 230),
        width=1,
    )
    return img


class GhostMailTrayApp:
    """Master application controller coordinating tray, UI, mail engine, and automation."""

    def __init__(
        self,
        root: tk.Tk,
        mutex_handle: Optional[int],
        auto_init_mail: bool = True,
        config: Optional[ConfigManager] = None,
        show_event_handle: Optional[int] = None,
    ):
        self.root = root
        self.mutex_handle = mutex_handle

        self.root.withdraw()
        self.root.title("GhostMail Tray Controller")
        try:
            self.root.update_idletasks()
            self._root_hwnd: int = int(self.root.winfo_id())
        except Exception:
            self._root_hwnd = 0

        # Thread-safe UI queue (avoids cross-thread Tcl calls from pystray/hotkeys/poller)
        self._ui_queue: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self._pump_job: Optional[str] = None
        self._shutting_down = False
        self._show_event_handle: Optional[int] = show_event_handle
        self._show_event_thread: Optional[threading.Thread] = None

        self.config = config or ConfigManager()
        self.console_mgr = ConsoleManager("GhostMail Tray - Backend Console")
        self.mail_client = TempMailManager(self.config, auto_init=auto_init_mail)

        self.mini_badge = MiniStatusBadge(self.root)
        self.toast = ToastNotification(self.root, on_view_full_email=self.open_email_reader)
        self.settings_window: Optional[SettingsWindow] = None
        self.reader_window: Optional[EmailViewerModal] = None
        self.create_dialog: Optional[CreateEmailDialog] = None

        self.pill = FloatingSuggestionPill(
            root=self.root,
            on_paste_callback=self._on_pill_paste,
            on_burn_and_paste_callback=self._on_pill_burn_and_paste,
        )
        self.screen_watcher = ScreenWatcher(
            config=self.config,
            get_current_email_fn=self.mail_client.get_current_email,
            pill=self.pill,
            get_profile_label_fn=self._get_active_profile_label,
        )

        self.hotkey_manager = HotkeyManager(
            config=self.config,
            mail_client=self.mail_client,
            show_badge_callback=self._show_badge_from_thread,
        )

        self.tray_icon: Optional[pystray.Icon] = None

        self.mail_client.register_message_listener(self._on_new_email_arrived)
        self.mail_client.register_profile_change_listener(
            lambda: self._dispatch_to_ui(self._on_profiles_changed)
        )

    def _dispatch_to_ui(self, fn: Callable[[], Any]) -> None:
        """Queue a UI callback safely from any background thread and wake Tk immediately."""
        if self._shutting_down:
            return
        self._ui_queue.put(fn)
        if sys.platform == "win32" and self._root_hwnd:
            try:
                ctypes.windll.user32.PostMessageW(self._root_hwnd, 0, 0, 0)
            except Exception:
                pass

    def _pump_ui_queue(self) -> None:
        """Drain queued UI actions on the Tk main thread."""
        if self._shutting_down:
            return
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as ex:
                logger.error("Error executing UI callback: %s", ex)
        try:
            self._pump_job = self.root.after(40, self._pump_ui_queue)
        except Exception:
            self._pump_job = None

    def _start_show_event_listener(self) -> None:
        """Listen for secondary launch wake-up events to open Dashboard instead of blocking."""
        if sys.platform != "win32":
            return
        kernel32 = ctypes.windll.kernel32
        if not self._show_event_handle:
            self._show_event_handle = create_show_dashboard_event()
        if not self._show_event_handle:
            return

        def waiter():
            while not self._shutting_down and self._show_event_handle:
                res = kernel32.WaitForSingleObject(self._show_event_handle, 500)
                if res == WAIT_OBJECT_0 and not self._shutting_down:
                    logger.info("Received wake-up signal from second launch; opening Dashboard.")
                    self._dispatch_to_ui(self.open_settings)

        self._show_event_thread = threading.Thread(
            target=waiter,
            name="GhostMail-ShowSignalWatcher",
            daemon=True,
        )
        self._show_event_thread.start()

    def _get_active_profile_label(self) -> str:
        prof = self.mail_client.get_active_profile()
        return (prof.get("label") or "") if prof else ""

    def start(self) -> None:
        """Start all subsystem threads and display the system tray icon."""
        logger.info("Starting GhostMail Tray subsystems...")
        self._pump_ui_queue()
        self._start_show_event_listener()
        self.mail_client.start_polling()
        self.screen_watcher.start()
        self.hotkey_manager.register_hotkeys()

        try:
            ConfigManager.sync_startup_registration()
        except Exception as ex:
            logger.warning("Startup registry sync warning: %s", ex)

        if self.config.get("hide_terminal_on_start", False):
            self.root.after(400, self.console_mgr.hide_console)

        self._setup_tray_icon()

        email = self.mail_client.get_current_email()
        hk_status = self.hotkey_manager.get_registration_status()
        paste_info = hk_status.get("paste", {})
        burn_info = hk_status.get("burn", {})
        logger.info(
            "Hotkeys: Paste=%s (%s, ok=%s) | New+Paste=%s (%s, ok=%s)",
            paste_info.get("combo"), paste_info.get("backend"), paste_info.get("ok"),
            burn_info.get("combo"), burn_info.get("backend"), burn_info.get("ok"),
        )
        self.root.after(700, lambda: self.mini_badge.show(f"GhostMail Active: {email}", 2000))

    def _setup_tray_icon(self) -> None:
        icon_image = create_vector_tray_icon()
        self.tray_icon = pystray.Icon(
            "GhostMailTray",
            icon_image,
            f"GhostMail: {self.mail_client.get_current_email()}",
            menu=self._build_tray_menu(),
        )

        tray_thread = threading.Thread(
            target=self.tray_icon.run,
            name="GhostMail-TrayThread",
            daemon=True,
        )
        tray_thread.start()
        logger.info("System Tray Icon started.")

    def _build_switch_profile_menu(self) -> pystray.Menu:
        profiles = self.mail_client.get_all_profiles()
        active_prof = self.mail_client.get_active_profile()
        active_id = active_prof.get("id") if active_prof else None

        items: List[pystray.MenuItem] = []
        for prof in profiles:
            pid = prof.get("id", "")
            cat = (prof.get("category") or "disposable").upper()
            lbl = prof.get("label") or cat
            addr = prof.get("address") or ""
            text = f"[{cat}] {lbl}: {addr}"

            def make_cb(target_id: str):
                return lambda icon=None, item=None: self._tray_switch_profile(target_id)

            def make_checked(target_id: str):
                return lambda item: target_id == active_id

            items.append(pystray.MenuItem(text, make_cb(pid), checked=make_checked(pid)))

        if not items:
            items.append(pystray.MenuItem("(No saved profiles)", lambda: None, enabled=False))

        return pystray.Menu(*items)

    def _build_tray_menu(self) -> pystray.Menu:
        active_prof = self.mail_client.get_active_profile()
        current_email = self.mail_client.get_current_email()
        label = (active_prof.get("label") or "Active") if active_prof else "Active"
        term_label = "👁️ Hide Terminal Window" if self.console_mgr.is_console_visible() else "🖥️ Show Terminal Window"

        return pystray.Menu(
            pystray.MenuItem(f"[{label}] {current_email}", lambda: None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("📬 Open Inbox & Settings", self._tray_open_settings, default=True),
            pystray.MenuItem("📋 Copy Current Email", self._tray_copy_email),
            pystray.MenuItem("✨ Create Custom / Work Email...", self._tray_open_create_email),
            pystray.MenuItem("🔀 Switch Profile", self._build_switch_profile_menu()),
            pystray.MenuItem("🛡️ New Universal Alias (Unblocked)", lambda i=None, it=None: self._tray_rotate_email(mode="universal")),
            pystray.MenuItem("🔄 New Disposable Email", lambda i=None, it=None: self._tray_rotate_email(mode="disposable")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "⚡ Screen Awareness",
                self._tray_toggle_screen_awareness,
                checked=lambda item: self.config.get("screen_awareness_enabled", True),
            ),
            pystray.MenuItem(
                "🚀 Run at Windows Startup",
                self._tray_toggle_startup,
                checked=lambda item: ConfigManager.is_start_with_windows_enabled(),
            ),
            pystray.MenuItem(term_label, self._tray_toggle_terminal),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("❌ Quit GhostMail", self._tray_quit),
        )

    def _update_tray_menu(self) -> None:
        if self.tray_icon:
            email = self.mail_client.get_current_email()
            self.tray_icon.title = f"GhostMail: {email}"
            self.tray_icon.menu = self._build_tray_menu()

    def _on_profiles_changed(self) -> None:
        self._update_tray_menu()
        if self.settings_window and self.settings_window.winfo_exists():
            self.settings_window.refresh_all_views()

    # --- Tray Actions ---

    def _tray_copy_email(self, icon=None, item=None) -> None:
        email = self.mail_client.get_current_email()
        if email:
            safe_copy_to_clipboard(None, email)
            self._show_badge_from_thread(f"Copied: {email}")

    def _tray_switch_profile(self, profile_id: str) -> None:
        prof = self.mail_client.switch_profile(profile_id)
        if prof:
            self._show_badge_from_thread(f"Switched to [{prof.get('label')}]: {prof.get('address')}")

    def _tray_open_create_email(self, icon=None, item=None) -> None:
        self._dispatch_to_ui(self.open_create_email_dialog)

    def _tray_rotate_email(self, icon=None, item=None, mode: Optional[str] = None) -> None:
        def task():
            try:
                new_email = self.mail_client.burn_and_rotate_inbox(mode=mode)
                if new_email:
                    tag = "Universal Alias" if mode == "universal" else "Active Email"
                    self._show_badge_from_thread(f"{tag}: {new_email}")
                else:
                    self._show_badge_from_thread("Failed to generate new email")
            except Exception as ex:
                logger.error("Tray rotate failed: %s", ex)
                self._show_badge_from_thread(f"Rotate Failed: {ex}")

        threading.Thread(target=task, daemon=True).start()

    def _tray_open_settings(self, icon=None, item=None) -> None:
        logger.info("Tray icon clicked -> opening Dashboard.")
        self._dispatch_to_ui(self.open_settings)

    def _tray_toggle_screen_awareness(self, icon=None, item=None) -> None:
        cur = self.config.get("screen_awareness_enabled", True)
        self.config.set("screen_awareness_enabled", not cur)
        self._update_tray_menu()
        status_text = "Enabled" if not cur else "Disabled"
        self._show_badge_from_thread(f"Screen Awareness: {status_text}")

    def _tray_toggle_startup(self, icon=None, item=None) -> None:
        current = ConfigManager.is_start_with_windows_enabled()
        new_state = not current
        success = ConfigManager.set_start_with_windows(new_state)
        self.config.set("start_with_windows", new_state)
        self._update_tray_menu()
        if success:
            status_text = "Enabled (Runs on Boot)" if new_state else "Disabled"
            self._show_badge_from_thread(f"Windows Startup: {status_text}")
        else:
            self._show_badge_from_thread("Startup Registry Update Failed")
        self._dispatch_to_ui(
            lambda: self.settings_window and self.settings_window.winfo_exists() and self.settings_window.refresh_startup_checkbox()
        )

    def _tray_toggle_terminal(self, icon=None, item=None) -> None:
        is_visible = self.console_mgr.toggle_console()
        self._update_tray_menu()
        status_text = "Shown" if is_visible else "Hidden"
        self._show_badge_from_thread(f"Terminal Window: {status_text}")

    def _tray_quit(self, icon=None, item=None) -> None:
        logger.info("Quit requested from System Tray.")
        self._dispatch_to_ui(self.shutdown)

    # --- UI Callbacks ---

    def _show_badge_from_thread(self, text: str) -> None:
        self._dispatch_to_ui(lambda: self.mini_badge.show(text, 1800))

    def _on_pill_paste(self, target_hwnd: Optional[int]) -> None:
        self.hotkey_manager.handle_paste_hotkey(target_hwnd)

    def _on_pill_burn_and_paste(self, target_hwnd: Optional[int]) -> None:
        self.hotkey_manager.handle_burn_and_paste_hotkey(target_hwnd)

    def _on_new_email_arrived(self, msg_data: Dict[str, Any], is_otp: bool) -> None:
        auto_copy = bool(self.config.get("auto_copy_otp", True))
        self._dispatch_to_ui(lambda: self.toast.show(msg_data, auto_copy))
        self._dispatch_to_ui(
            lambda: self.settings_window and self.settings_window.winfo_exists() and self.settings_window.refresh_inbox_feed()
        )

    def open_email_reader(self, msg_data: Dict[str, Any]) -> None:
        if self.reader_window and self.reader_window.winfo_exists():
            self.reader_window.destroy()
        self.reader_window = EmailViewerModal(self.root, msg_data)

    def open_create_email_dialog(self) -> None:
        if self.create_dialog and self.create_dialog.winfo_exists():
            self.create_dialog.deiconify()
            self.create_dialog.lift()
            self.create_dialog.focus_force()
            return
        self.create_dialog = CreateEmailDialog(
            parent=self.root,
            mail_client=self.mail_client,
            on_created=lambda prof: self._on_profiles_changed(),
            on_open_custom_domains=self._open_custom_domains_tab,
        )

    def _open_custom_domains_tab(self) -> None:
        self.open_settings(initial_tab="🌐 Custom Domains & IMAP")

    def open_settings(self, initial_tab: Optional[str] = None) -> None:
        if self.settings_window and self.settings_window.winfo_exists():
            if initial_tab and hasattr(self.settings_window, "tabview"):
                self.settings_window.tabview.set(initial_tab)
            self.settings_window.refresh_all_views()
            self.settings_window.show_and_focus()
            return

        self.settings_window = SettingsWindow(
            parent=self.root,
            config=self.config,
            mail_client=self.mail_client,
            on_hotkeys_updated=self.hotkey_manager.update_hotkeys,
            on_view_full_email=self.open_email_reader,
            on_startup_updated=lambda state: self._dispatch_to_ui(self._update_tray_menu),
            initial_tab=initial_tab,
            on_pause_hotkeys=self.hotkey_manager.unregister_hotkeys,
            on_resume_hotkeys=self.hotkey_manager.register_hotkeys,
            get_hotkey_status=self.hotkey_manager.get_registration_status,
            on_hidden_to_tray=lambda: self.mini_badge.show("GhostMail still running in System Tray", 1600),
            on_quit_app=self.shutdown,
        )

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        logger.info("Executing clean application shutdown...")

        if self._pump_job:
            try:
                self.root.after_cancel(self._pump_job)
            except Exception:
                pass
        if self._show_event_handle:
            try:
                ctypes.windll.kernel32.SetEvent(self._show_event_handle)
                ctypes.windll.kernel32.CloseHandle(self._show_event_handle)
            except Exception:
                pass
            self._show_event_handle = None

        try:
            self.mail_client.stop_polling()
        except Exception:
            pass
        try:
            self.screen_watcher.stop()
        except Exception:
            pass
        try:
            self.hotkey_manager.unregister_hotkeys()
        except Exception:
            pass
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        if self.mutex_handle:
            try:
                ctypes.windll.kernel32.ReleaseMutex(self.mutex_handle)
            except Exception:
                pass
            try:
                ctypes.windll.kernel32.CloseHandle(self.mutex_handle)
            except Exception:
                pass
            self.mutex_handle = None
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass
        sys.exit(0)


def main():
    if getattr(sys, "frozen", False):
        app_dir = os.path.dirname(sys.executable)
    else:
        app_dir = os.path.dirname(os.path.abspath(__file__))
    try:
        os.chdir(app_dir)
    except Exception:
        pass

    mutex = _EARLY_MUTEX if _EARLY_MUTEX is not None else ensure_single_instance()
    show_ev = _EARLY_SHOW_EVENT if _EARLY_SHOW_EVENT is not None else create_show_dashboard_event()
    root = ctk.CTk()
    app = GhostMailTrayApp(root, mutex, show_event_handle=show_ev)
    app.start()

    try:
        root.mainloop()
    except KeyboardInterrupt:
        app.shutdown()


if __name__ == "__main__":
    main()
