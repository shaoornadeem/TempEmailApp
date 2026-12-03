"""GhostMail Tray - Windows Console Manager.

Manages native Windows command prompt console allocation, visibility toggling (hide/show),
and stdout/stderr handling so the user can run the app with or without a visible terminal.
"""

import os
import sys
import ctypes
from typing import Optional

kernel32 = ctypes.windll.kernel32 if sys.platform == "win32" else None
user32 = ctypes.windll.user32 if sys.platform == "win32" else None

SW_HIDE = 0
SW_SHOW = 5
SW_RESTORE = 9
SC_CLOSE = 0xF060
MF_BYCOMMAND = 0x00000000


class ConsoleManager:
    """Singleton console manager for Windows console visibility and allocation."""

    def __init__(self, app_title: str = "GhostMail Tray - Console"):
        self.app_title = app_title
        self._console_hwnd: Optional[int] = None
        self._is_hidden_by_user: bool = False
        self._init_console_handle()

    def _init_console_handle(self) -> None:
        """Detect existing console attached to the process."""
        if not kernel32:
            return
        hwnd = kernel32.GetConsoleWindow()
        if hwnd and user32 and user32.IsWindow(hwnd):
            self._console_hwnd = hwnd
            # Disable close 'X' button to prevent accidental termination of the app
            try:
                hmenu = user32.GetSystemMenu(hwnd, False)
                if hmenu:
                    user32.DeleteMenu(hmenu, SC_CLOSE, MF_BYCOMMAND)
            except Exception:
                pass

    def get_console_hwnd(self) -> int:
        """Returns the Win32 window handle (HWND) of the attached console, or 0."""
        if not kernel32:
            return 0
        if self._console_hwnd and user32 and user32.IsWindow(self._console_hwnd):
            return self._console_hwnd
        hwnd = kernel32.GetConsoleWindow()
        if hwnd and user32 and user32.IsWindow(hwnd):
            self._console_hwnd = hwnd
            return hwnd
        return 0

    def is_console_visible(self) -> bool:
        """Checks if the console window exists and is currently visible."""
        hwnd = self.get_console_hwnd()
        if not hwnd or not user32:
            return False
        if self._is_hidden_by_user:
            return False
        return bool(user32.IsWindowVisible(hwnd))

    def hide_console(self) -> bool:
        """Hides the native Windows console window without killing the application."""
        hwnd = self.get_console_hwnd()
        if hwnd and user32:
            user32.ShowWindow(hwnd, SW_HIDE)
        self._is_hidden_by_user = True
        return False

    def show_console(self) -> bool:
        """Shows or allocates the native Windows console window."""
        if not kernel32 or not user32:
            return False

        hwnd = self.get_console_hwnd()
        if not hwnd:
            # No console attached yet - allocate one
            try:
                kernel32.FreeConsole()
            except Exception:
                pass
            if kernel32.AllocConsole():
                hwnd = kernel32.GetConsoleWindow()
                self._console_hwnd = hwnd
                try:
                    kernel32.SetConsoleTitleW(self.app_title)
                except Exception:
                    pass
                # Disable the 'X' button to avoid accidental termination
                try:
                    hmenu = user32.GetSystemMenu(hwnd, False)
                    if hmenu:
                        user32.DeleteMenu(hmenu, SC_CLOSE, MF_BYCOMMAND)
                except Exception:
                    pass
                # Rebind stdout / stderr to CONOUT$
                try:
                    conout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
                    sys.stdout = conout
                    sys.stderr = conout
                except Exception:
                    pass
                print("=" * 60)
                print(f"  {self.app_title.upper()}")
                print("  Console window attached. You can hide this window anytime")
                print("  via the GhostMail System Tray menu.")
                print("=" * 60)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetForegroundWindow(hwnd)
            user32.BringWindowToTop(hwnd)

        self._is_hidden_by_user = False
        return True

    def toggle_console(self) -> bool:
        """Toggle between showing and hiding the console window."""
        if self.is_console_visible():
            self.hide_console()
            return False
        else:
            self.show_console()
            return True

