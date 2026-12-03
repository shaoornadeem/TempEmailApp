# 👻 GhostMail Tray

**GhostMail Tray** is an ultra-lightweight Windows System Tray application for managing **Personal**, **Work**, and **Disposable** email inboxes, complete with custom usernames, multi-provider free domains, free `+alias` and custom-domain catch-all routing (IMAP or Cloudflare Workers), OS-wide email field detection, clipboard-safe shortcut pasting, deterministic OTP/link extraction, and sleek dark-mode toast notifications.

---

## 🚀 Key Features

- **Multi-Inbox Profiles (Personal, Work & Disposable):**
  - Maintain multiple persistent **Personal** and **Work** addresses alongside burnable **Disposable** inboxes.
  - Switch active profiles straight from the System Tray **Switch Profile** menu or the **Inbox & Profiles** dashboard.
  - Rotating with `Alt+Shift+E` (or `🔄 New Temp`) safely preserves all saved Personal, Work, IMAP, and Cloudflare Worker profiles instead of burning them.
- **Custom Usernames & Multi-Provider Free Domains:**
  - Create custom usernames (or generate realistic `first.last` / `first.work` / random names) across built-in keyless providers:
    - **Mail.tm** (private JWT-authenticated disposable inboxes)
    - **GuerrillaMail** (custom usernames across 9 domains: `guerrillamail.com`, `sharklasers.com`, `grr.la`, `guerrillamailblock.com`, `guerrillamail.net`, `guerrillamail.org`, `guerrillamail.de`, `pokemail.net`, `spam4.me`)
    - **Maildrop.cc** (custom usernames `@maildrop.cc`)
    - **TempMail.lol** (optional free API key in Settings)
- **Custom Domain Catch-All & Zero-Cost `+` Aliases:**
  - **Zero-Domain `+` Aliases (IMAP):** Connect any Gmail, Outlook, Yahoo, Zoho, GMX, or custom IMAP account (via App Password) to generate unlimited tracked aliases like `you+work@gmail.com` or `you+personal@gmail.com`.
  - **Your Own Custom Domain for Free:** Enable free **Cloudflare Email Routing** (or ImprovMX / ForwardEmail) with a catch-all rule (`*@yourdomain.com`) forwarding to your IMAP mailbox, OR deploy the included [`cloudflare_worker.js`](cloudflare_worker.js) serverless JSON inbox — then create unlimited custom addresses like `billing@yourdomain.com`, `alex@yourdomain.com`, or a catch-all profile right inside GhostMail Tray.
  - *(Note: Receiving real internet mail on a custom domain always requires owning or controlling DNS `MX` records for that domain; external senders cannot route mail for unowned domains to a local app.)*
- **Unified Multi-Profile Inbox & Adaptive Polling:**
  - Polls the active profile every **5.0s** (or **1.5s for 120s** High-Alert burst after pasting) and checks other saved profiles in the background so Personal & Work mail still pops toast alerts automatically.
  - Filterable Inbox feed in the Dashboard (`All Inboxes` or per-profile) with one-click OTP copy, verification link launch, and dark Email Reader modal.
- **OS-Level Screen Awareness & Modifier-Safe Global Hotkeys:**
  - Detects focused email/login inputs across browsers and desktop apps via Windows UI Automation (`WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST` floating pill).
  - `Alt + E`: Clipboard-safe paste + High-Alert polling.
  - `Alt + Shift + E`: Clears field, swaps to standby disposable email (<150ms), and pastes.
- **Smart Multi-Pass OTP & Verification Link Extractor:**
  - Extracts 4–8 digit/alphanumeric OTPs and high-confidence confirmation URLs while discarding years, hex colors, and unsubscribe links.
- **Windows Integration:** Single-instance kernel mutex, Run at Windows Startup registry toggle, dynamic vector tray icon, and terminal show/hide toggle.

---

## 🛠️ Tech Stack & Requirements

- **Python:** 3.11+
- **System Tray:** `pystray`, `Pillow`
- **UI & Overlays:** `tkinter`, `customtkinter`
- **OS Accessibility & Automation:** `uiautomation`, `keyboard`, `pyperclip`
- **Mail Engines:** `requests`, `urllib3`, Python stdlib `imaplib` & `email`
- **Persistence:** Local JSON at `~/.ghostmail_tray/config.json`

---

## 📦 Installation & Setup

1. Navigate to the project directory:
   ```cmd
   cd d:\Cursor\Projects\DailyWindowsApps\TempEmailApp
   ```

2. Install dependencies:
   ```cmd
   python -m pip install -r requirements.txt
   ```

3. Launch GhostMail Tray:
   ```cmd
   python main.py
   ```
   *(Or run `pythonw main.py` for zero console window.)*

4. Run the automated test suite:
   ```cmd
   python test_suite.py
   ```
   *(Optional live API smoke test: `python test_suite.py --live`)*

---

## 🌐 Setting Up Custom Domains or Free `+` Aliases

### Option A: Zero-Domain Free `+` Aliases (Gmail / Outlook)
1. Open **GhostMail Hub** (click tray icon) → **Custom Domains & IMAP**.
2. Choose **Gmail (App Password)** (or Outlook/Zoho/Custom), enter your email and App Password, click **Test Connection**, and click **Save IMAP Account**.
3. Click **+ Create Custom Email** → pick `+Alias` domain → enter a tag like `work` or `personal` → GhostMail creates `you+work@gmail.com` and isolates incoming mail for that profile automatically.

### Option B: Your Own Custom Domain via Free Cloudflare Email Routing
1. Point your domain's DNS to a free Cloudflare account and enable **Email → Email Routing**.
2. Set the **Catch-All (`*@yourdomain.com`)** rule either to:
   - **Forward to your IMAP email**, and add `yourdomain.com` under *Custom Domains* on your IMAP connection in GhostMail; **or**
   - **Send to a Worker** using [`cloudflare_worker.js`](cloudflare_worker.js) (click **📋 Copy Worker JS** inside GhostMail, bind a free KV namespace `EMAIL_STORE` and secret `AUTH_TOKEN`, then add the Worker URL + domain in GhostMail).
3. Create unlimited `@yourdomain.com` personal and work addresses inside GhostMail!

---

## 🔨 Build Standalone Windows Executable

Run `build.bat` or execute:
```cmd
pyinstaller --noconsole --onefile --distpath distribution --workpath build --name "GhostMailTray" --clean --collect-all customtkinter --add-data "cloudflare_worker.js;." main.py
```

---

## 📁 Project Architecture

```
TempEmailApp/
├── requirements.txt      # Pip dependencies
├── config_manager.py     # Multi-profile JSON persistence, v1->v2 migration & startup registry
├── otp_extractor.py      # Multi-pass deterministic OTP & verification URL extractor
├── mail_providers.py     # Mail.tm, GuerrillaMail, Maildrop, IMAP Catch-All/+Alias, Cloudflare Worker
├── mail_client.py        # Unified multi-profile manager, standby pool & adaptive polling
├── cloudflare_worker.js  # Optional free serverless Cloudflare Email Routing catch-all worker
├── screen_watcher.py     # UIAutomation focus monitor & WS_EX_NOACTIVATE suggestion pill
├── hotkey_manager.py     # Global hotkeys, modifier release & clipboard-safe injection
├── ui_views.py           # Toast popups, reader modal, custom email wizard & 3-tab hub
├── main.py               # Single-instance mutex, tray icon with profile switcher, lifecycle
├── test_suite.py         # Automated unit & GUI integration test suite
├── build.bat             # PyInstaller build script
└── README.md             # Project documentation
```
