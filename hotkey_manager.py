"""GhostMail Tray - Global Hotkeys & Clipboard-Safe Input Synthesis.

Registers customizable global hotkeys (Defaults: Alt+E for Paste, Alt+Shift+E for New & Paste;
supports custom combos like Alt+Shift+E and Ctrl+Shift+B).
Uses native Win32 RegisterHotKey (with keyboard library fallback), waits for physical modifier
release, uses Win32 SendInput for collision-free Ctrl+A / Backspace / Ctrl+V injection,
and preserves/restores the clipboard safely with retries.
"""

import sys
import time
import ctypes
from ctypes import wintypes
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple
import keyboard
import pyperclip

from config_manager import ConfigManager
from mail_client import TempMailManager

logger = logging.getLogger("GhostMail.HotkeyManager")

# Win32 Virtual Key & Input Constants
VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_PRIOR = 0x21
VK_NEXT = 0x22
VK_END = 0x23
VK_HOME = 0x24
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_INSERT = 0x2D
VK_DELETE = 0x2E
VK_A = 0x41
VK_V = 0x56
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

HOTKEY_ID_PASTE = 1001
HOTKEY_ID_BURN = 1002

_MODIFIER_MAP: Dict[str, Tuple[int, str]] = {
    "ctrl": (MOD_CONTROL, "ctrl"),
    "control": (MOD_CONTROL, "ctrl"),
    "left ctrl": (MOD_CONTROL, "ctrl"),
    "right ctrl": (MOD_CONTROL, "ctrl"),
    "alt": (MOD_ALT, "alt"),
    "menu": (MOD_ALT, "alt"),
    "left alt": (MOD_ALT, "alt"),
    "right alt": (MOD_ALT, "alt"),
    "alt gr": (MOD_ALT | MOD_CONTROL, "ctrl+alt"),
    "shift": (MOD_SHIFT, "shift"),
    "left shift": (MOD_SHIFT, "shift"),
    "right shift": (MOD_SHIFT, "shift"),
    "win": (MOD_WIN, "win"),
    "windows": (MOD_WIN, "win"),
    "left windows": (MOD_WIN, "win"),
    "right windows": (MOD_WIN, "win"),
}

_SPECIAL_VK_MAP: Dict[str, int] = {
    "space": VK_SPACE,
    "tab": VK_TAB,
    "enter": VK_RETURN,
    "return": VK_RETURN,
    "esc": VK_ESCAPE,
    "escape": VK_ESCAPE,
    "backspace": VK_BACK,
    "delete": VK_DELETE,
    "del": VK_DELETE,
    "insert": VK_INSERT,
    "ins": VK_INSERT,
    "home": VK_HOME,
    "end": VK_END,
    "page up": VK_PRIOR,
    "page down": VK_NEXT,
    "up": VK_UP,
    "down": VK_DOWN,
    "left": VK_LEFT,
    "right": VK_RIGHT,
    "-": 0xBD,
    "minus": 0xBD,
    "=": 0xBB,
    "equal": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    "comma": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
}


if sys.platform == "win32":
    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_void_p),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_void_p),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", _MOUSEINPUT),
            ("ki", _KEYBDINPUT),
            ("hi", _HARDWAREINPUT),
        ]

    class _INPUT(ctypes.Structure):
        _fields_ = [
            ("type", wintypes.DWORD),
            ("union", _INPUT_UNION),
        ]


def normalize_hotkey_string(combo: str) -> str:
    """Normalize a hotkey string (e.g. 'left ctrl+left shift+b' -> 'ctrl+shift+b')."""
    if not combo:
        return ""
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    mods: List[str] = []
    keys: List[str] = []
    for p in parts:
        if p in _MODIFIER_MAP:
            norm = _MODIFIER_MAP[p][1]
            for sub in norm.split("+"):
                if sub not in mods:
                    mods.append(sub)
        elif p not in keys:
            keys.append(p)

    ordered_mods = [m for m in ("ctrl", "alt", "shift", "win") if m in mods]
    return "+".join(ordered_mods + keys)


def parse_win32_hotkey(combo: str) -> Optional[Tuple[int, int]]:
    """Parse a hotkey string into (win32_modifiers, virtual_key) for RegisterHotKey."""
    norm = normalize_hotkey_string(combo)
    if not norm:
        return None
    parts = [p.strip() for p in norm.split("+") if p.strip()]
    mods = MOD_NOREPEAT
    main_key: Optional[str] = None

    for p in parts:
        if p in _MODIFIER_MAP:
            mods |= _MODIFIER_MAP[p][0]
        elif main_key is None:
            main_key = p
        else:
            return None  # Multi non-modifier keys not supported by RegisterHotKey

    if not main_key:
        return None

    vk: Optional[int] = None
    if len(main_key) == 1 and main_key.isalpha():
        vk = ord(main_key.upper())
    elif len(main_key) == 1 and main_key.isdigit():
        vk = ord(main_key)
    elif main_key.startswith("f") and main_key[1:].isdigit():
        f_num = int(main_key[1:])
        if 1 <= f_num <= 24:
            vk = 0x70 + (f_num - 1)
    elif main_key in _SPECIAL_VK_MAP:
        vk = _SPECIAL_VK_MAP[main_key]

    if vk is None:
        return None
    return mods, vk


def _send_win32_inputs(events: List[Tuple[int, int]]) -> bool:
    """Send a sequence of (vk, flags) keyboard events via Win32 SendInput."""
    if sys.platform != "win32" or not events:
        return False
    user32 = ctypes.windll.user32
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    arr = (_INPUT * len(events))()
    for idx, (vk, flags) in enumerate(events):
        scan = user32.MapVirtualKeyW(vk, 0)
        arr[idx].type = INPUT_KEYBOARD
        arr[idx].union.ki = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    sent = user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))
    return sent == len(events)


def wait_for_modifiers_release(timeout_s: float = 0.45) -> None:
    """Wait briefly until the user releases physical Ctrl/Alt/Shift/Win keys."""
    if sys.platform != "win32":
        return
    user32 = ctypes.windll.user32
    mod_vks = (VK_LCONTROL, VK_RCONTROL, VK_LSHIFT, VK_RSHIFT, VK_LMENU, VK_RMENU, VK_LWIN, VK_RWIN)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in mod_vks):
            return
        time.sleep(0.015)


def release_all_modifiers() -> None:
    """Explicitly release Alt, Shift, Ctrl, and Win keys to prevent shortcut collisions."""
    for key_name in (
        "alt", "left alt", "right alt",
        "shift", "left shift", "right shift",
        "ctrl", "left ctrl", "right ctrl",
        "windows", "left windows", "right windows",
    ):
        try:
            keyboard.release(key_name)
        except Exception:
            pass

    if sys.platform == "win32":
        _send_win32_inputs([
            (VK_LMENU, KEYEVENTF_KEYUP),
            (VK_RMENU, KEYEVENTF_KEYUP),
            (VK_MENU, KEYEVENTF_KEYUP),
            (VK_LSHIFT, KEYEVENTF_KEYUP),
            (VK_RSHIFT, KEYEVENTF_KEYUP),
            (VK_SHIFT, KEYEVENTF_KEYUP),
            (VK_LCONTROL, KEYEVENTF_KEYUP),
            (VK_RCONTROL, KEYEVENTF_KEYUP),
            (VK_CONTROL, KEYEVENTF_KEYUP),
            (VK_LWIN, KEYEVENTF_KEYUP),
            (VK_RWIN, KEYEVENTF_KEYUP),
        ])


def _send_ctrl_combo(vk_key: int, fallback_str: str) -> None:
    """Send Ctrl+<key> cleanly using Win32 SendInput with keyboard fallback."""
    ok = _send_win32_inputs([
        (VK_LCONTROL, 0),
        (vk_key, 0),
        (vk_key, KEYEVENTF_KEYUP),
        (VK_LCONTROL, KEYEVENTF_KEYUP),
    ])
    if not ok:
        keyboard.send(fallback_str)


def _send_single_vk(vk_key: int, fallback_str: str) -> None:
    """Send a single key press/release cleanly using Win32 SendInput with keyboard fallback."""
    ok = _send_win32_inputs([
        (vk_key, 0),
        (vk_key, KEYEVENTF_KEYUP),
    ])
    if not ok:
        keyboard.send(fallback_str)


def safe_clipboard_paste() -> str:
    """Read text from Windows clipboard with brief retries on lock."""
    for _ in range(3):
        try:
            val = pyperclip.paste()
            return val if isinstance(val, str) else ""
        except Exception:
            time.sleep(0.025)
    return ""


def safe_clipboard_copy(text: str) -> bool:
    """Write text to Windows clipboard with brief retries on lock."""
    for _ in range(4):
        try:
            pyperclip.copy(text)
            return True
        except Exception:
            time.sleep(0.025)
    return False


class HotkeyManager:
    """Manages global hotkeys (Win32 RegisterHotKey + keyboard fallback) and input injection."""

    def __init__(
        self,
        config: ConfigManager,
        mail_client: TempMailManager,
        show_badge_callback: Callable[[str], None],
    ):
        self.config = config
        self.mail_client = mail_client
        self.show_badge_callback = show_badge_callback

        self._hotkey_paste_ref: Optional[Any] = None
        self._hotkey_burn_ref: Optional[Any] = None
        self._win32_thread: Optional[threading.Thread] = None
        self._win32_thread_id: Optional[int] = None
        self._win32_stop_event = threading.Event()
        self._action_lock = threading.Lock()
        self._reg_status: Dict[str, Dict[str, Any]] = {
            "paste": {"combo": "", "ok": False, "backend": "Not registered", "error": ""},
            "burn": {"combo": "", "ok": False, "backend": "Not registered", "error": ""},
        }

    def get_registration_status(self) -> Dict[str, Dict[str, Any]]:
        """Return current hotkey registration status for UI diagnostics."""
        return {k: dict(v) for k, v in self._reg_status.items()}

    def register_hotkeys(self) -> None:
        """Register configured global hotkeys via Win32 RegisterHotKey and keyboard fallback."""
        self.unregister_hotkeys()

        paste_combo = normalize_hotkey_string(self.config.get("hotkey_paste", "alt+e")) or "alt+e"
        burn_combo = normalize_hotkey_string(self.config.get("hotkey_burn_paste", "alt+shift+e")) or "alt+shift+e"
        self._reg_status["paste"] = {"combo": paste_combo, "ok": False, "backend": "Pending", "error": ""}
        self._reg_status["burn"] = {"combo": burn_combo, "ok": False, "backend": "Pending", "error": ""}

        if sys.platform == "win32":
            self._start_win32_hotkey_loop(paste_combo, burn_combo)
        else:
            self._register_keyboard_fallback(HOTKEY_ID_PASTE, paste_combo)
            self._register_keyboard_fallback(HOTKEY_ID_BURN, burn_combo)

    def _start_win32_hotkey_loop(self, paste_combo: str, burn_combo: str) -> None:
        """Run a native Win32 RegisterHotKey message loop on a background thread."""
        ready_event = threading.Event()
        self._win32_stop_event.clear()

        def msg_loop():
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.windll.kernel32
            self._win32_thread_id = kernel32.GetCurrentThreadId()

            registered_ids: List[int] = []
            specs = [
                (HOTKEY_ID_PASTE, "paste", paste_combo, "Paste"),
                (HOTKEY_ID_BURN, "burn", burn_combo, "Burn & Paste"),
            ]
            for hk_id, key_slot, combo, label in specs:
                parsed = parse_win32_hotkey(combo)
                ok = False
                win32_err = 0
                if parsed:
                    mods, vk = parsed
                    ctypes.set_last_error(0)
                    if user32.RegisterHotKey(None, hk_id, mods, vk):
                        registered_ids.append(hk_id)
                        ok = True
                        self._reg_status[key_slot] = {
                            "combo": combo,
                            "ok": True,
                            "backend": "Win32 RegisterHotKey",
                            "error": "",
                        }
                        logger.info("Registered Win32 Hotkey (%s): %s", label, combo)
                    else:
                        win32_err = ctypes.get_last_error()
                if not ok:
                    logger.warning(
                        "Win32 RegisterHotKey unavailable for %s (%s, err=%s); using keyboard hook fallback.",
                        label, combo, win32_err,
                    )
                    self._register_keyboard_fallback(hk_id, combo, win32_err=win32_err)

            ready_event.set()

            msg = wintypes.MSG()
            while not self._win32_stop_event.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    if msg.wParam == HOTKEY_ID_PASTE:
                        self.handle_paste_hotkey()
                    elif msg.wParam == HOTKEY_ID_BURN:
                        self.handle_burn_and_paste_hotkey()
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))

            for hk_id in registered_ids:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass
            self._win32_thread_id = None

        self._win32_thread = threading.Thread(target=msg_loop, name="GhostMail-Win32Hotkeys", daemon=True)
        self._win32_thread.start()
        ready_event.wait(timeout=1.0)

    def _register_keyboard_fallback(self, hk_id: int, combo: str, win32_err: int = 0) -> None:
        callback = self.handle_paste_hotkey if hk_id == HOTKEY_ID_PASTE else self.handle_burn_and_paste_hotkey
        label = "Paste" if hk_id == HOTKEY_ID_PASTE else "Burn & Paste"
        key_slot = "paste" if hk_id == HOTKEY_ID_PASTE else "burn"
        try:
            ref = keyboard.add_hotkey(
                combo,
                callback,
                suppress=True,
                trigger_on_release=True,
            )
            if hk_id == HOTKEY_ID_PASTE:
                self._hotkey_paste_ref = ref
            else:
                self._hotkey_burn_ref = ref
            err_note = f"Win32 err {win32_err} (in use)" if win32_err == 1409 else (f"Win32 err {win32_err}" if win32_err else "")
            self._reg_status[key_slot] = {
                "combo": combo,
                "ok": True,
                "backend": "Keyboard Hook Fallback",
                "error": err_note,
            }
            logger.info("Registered fallback Hotkey (%s): %s", label, combo)
        except Exception as ex:
            self._reg_status[key_slot] = {
                "combo": combo,
                "ok": False,
                "backend": "Failed",
                "error": str(ex),
            }
            logger.error("Failed to register %s hotkey (%s): %s", label, combo, ex)

    def unregister_hotkeys(self) -> None:
        """Unregister both Win32 RegisterHotKey bindings and keyboard fallback hooks."""
        self._win32_stop_event.set()
        if sys.platform == "win32" and self._win32_thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._win32_thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._win32_thread and self._win32_thread.is_alive():
            self._win32_thread.join(timeout=1.0)
        self._win32_thread = None

        if self._hotkey_paste_ref is not None:
            try:
                keyboard.remove_hotkey(self._hotkey_paste_ref)
            except Exception:
                pass
            self._hotkey_paste_ref = None

        if self._hotkey_burn_ref is not None:
            try:
                keyboard.remove_hotkey(self._hotkey_burn_ref)
            except Exception:
                pass
            self._hotkey_burn_ref = None

    def update_hotkeys(self, new_paste: str, new_burn: str) -> None:
        """Update and persist new hotkey combinations."""
        self.config.set("hotkey_paste", normalize_hotkey_string(new_paste) or "alt+e")
        self.config.set("hotkey_burn_paste", normalize_hotkey_string(new_burn) or "alt+shift+e")
        self.register_hotkeys()

    # --- Actions ---

    def _prepare_target_focus(self, target_hwnd: Optional[int]) -> None:
        wait_for_modifiers_release(timeout_s=0.45)
        release_all_modifiers()
        time.sleep(0.03)
        if target_hwnd and sys.platform == "win32":
            ctypes.windll.user32.SetForegroundWindow(target_hwnd)
            time.sleep(0.03)

    def _paste_with_clipboard_preservation(self, text: str) -> bool:
        original_clipboard = safe_clipboard_paste()
        if not safe_clipboard_copy(text):
            return False
        time.sleep(0.03)
        _send_ctrl_combo(VK_V, "ctrl+v")

        def restore():
            time.sleep(0.30)
            safe_clipboard_copy(original_clipboard)

        threading.Thread(target=restore, name="GhostMail-RestoreClip", daemon=True).start()
        return True

    def handle_paste_hotkey(self, target_hwnd: Optional[int] = None) -> None:
        """Action 1: Paste current active email with clipboard protection and high alert."""
        def task():
            if not self._action_lock.acquire(blocking=False):
                return
            try:
                self._prepare_target_focus(target_hwnd)

                email = self.mail_client.get_current_email()
                if not email:
                    self.show_badge_callback("No active email available")
                    return

                if not self._paste_with_clipboard_preservation(email):
                    self.show_badge_callback("Clipboard locked — please try again")
                    return

                self.mail_client.trigger_high_alert(120.0)
                self.show_badge_callback(f"Pasted: {email}")
                logger.info("Injected current email: %s", email)
            except Exception as ex:
                logger.error("Paste hotkey error: %s", ex)
                self.show_badge_callback(f"Paste failed: {ex}")
            finally:
                self._action_lock.release()

        threading.Thread(target=task, name="GhostMail-ActionPaste", daemon=True).start()

    def handle_burn_and_paste_hotkey(self, target_hwnd: Optional[int] = None) -> None:
        """Action 2: Generate/rotate to fresh disposable inbox, clear field, and paste."""
        def task():
            if not self._action_lock.acquire(blocking=False):
                return
            try:
                self._prepare_target_focus(target_hwnd)

                # Rotate FIRST so a network failure never wipes the user's input field
                new_email = self.mail_client.burn_and_rotate_inbox()
                if not new_email:
                    self.show_badge_callback("Failed to generate new email")
                    return

                _send_ctrl_combo(VK_A, "ctrl+a")
                time.sleep(0.03)
                _send_single_vk(VK_BACK, "backspace")
                time.sleep(0.03)

                if not self._paste_with_clipboard_preservation(new_email):
                    self.show_badge_callback(f"Rotated to {new_email} (clipboard busy)")
                    return

                self.mail_client.trigger_high_alert(120.0)
                self.show_badge_callback(f"New & Pasted: {new_email}")
                logger.info("Rotated & injected new email: %s", new_email)
            except Exception as ex:
                logger.error("Burn & paste hotkey error: %s", ex)
                self.show_badge_callback(f"New email failed: {ex}")
            finally:
                self._action_lock.release()

        threading.Thread(target=task, name="GhostMail-ActionBurnPaste", daemon=True).start()
