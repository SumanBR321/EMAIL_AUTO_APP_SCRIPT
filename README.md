# Vendor Outreach & Email Automation System

A compliance-first bulk email outreach platform built for teams using personal `@gmail.com` accounts. This repository provides **two complete architectural approaches** side-by-side so you can choose between **zero-server Google Apps Script hosting** or a **high-speed FastAPI + Supabase + Gmail SMTP web app**.

Built according to [DESIGN.md](DESIGN.md) and styled with [THEME.md](THEME.md).

---

## Which Approach Should You Use?

| Feature | Approach 1: Google Apps Script (`control_api/` + `mailer_app/`) | Approach 2: FastAPI + Supabase + Gmail SMTP (`smtp_web_app/`) |
| :--- | :--- | :--- |
| **Hosting & Cost** | **$0** (hosted on Google Apps Script + Google Sheets) | Requires a server that allows Gmail SMTP (free tiers of Render and Railway block it) + Supabase/SQLite |
| **Daily Limit per `@gmail.com`** | **100 emails/day** (GAS `MailApp` platform cap) | **500 emails/day** per account, with automatic rollover across several accounts |
| **Database & Speed** | Google Sheets (8 tabs) | **PostgreSQL (Supabase)** or SQLite (indexed SQL, zero sheet lag) |
| **Staff Authentication** | Automatic Google OAuth (`Session.getActiveUser()`) | Email and password sign-in, admin-controlled access, encrypted Gmail App Passwords |
| **Attachments** | Not supported in v1 | **Supported** (PDF, DOCX, images up to 10 MB via UI) |
| **Email Formatting** | Plain text / template | **Rich HTML editor** + Gmail's own **Unsubscribe** link |
| **Contact Management** | Paste or CSV upload per campaign | **Excel/CSV upload** (an email column is enough) + searchable Saved Contacts |
| **Dispatch Execution** | Sequential client loop (keep tab open) | **Background server worker** (continues if tab closes) |

---

## Repository Structure

```text
Email Automation web app/
├── control_api/          # Approach 1: GAS Database Owner & Policy Engine
├── mailer_app/           # Approach 1: GAS Staff Mailer UI & Execution Engine
├── tests/                # Approach 1: Node.js backend logic test suite
├── smtp_web_app/         # Approach 2: FastAPI + Supabase/SQLite + Gmail SMTP Web App
│   ├── app/
│   │   ├── main.py       # Contacts, campaigns, background worker, unsubscribe
│   │   ├── auth.py       # Sign-in, sessions, set-password links
│   │   ├── dispatch.py   # Background sending engine
│   │   ├── senders.py    # Sending accounts, 24h limits, rollover
│   │   ├── admin.py      # Access control, records, Excel/CSV downloads
│   │   ├── copy_database.py # Moves everything to a new, empty database
│   │   ├── setup_link.py # Prints a set-password link from the terminal
│   │   ├── smtp_sender.py# Email building and the Gmail SMTP connection
│   │   ├── database.py   # SQLAlchemy models (8 tables) and in-place upgrades
│   │   ├── security.py   # Encryption and signed tokens
│   │   ├── common.py     # Shared helpers
│   │   └── config.py     # Settings (.env)
│   ├── templates/        # index.html, login.html, unsubscribe.html
│   └── tests/            # Pytest suite (never touches a real database or Gmail)
├── DESIGN.md             # System architecture & compliance specification
├── THEME.md              # Curvy minimalist SaaS design system
└── README.md             # This guide
```

---

# Approach 1: Google Apps Script (Zero-Server)

A zero-budget system running entirely on Google Apps Script (GAS) and Google Sheets for ~50 staff using personal `@gmail.com` accounts.

## 1.1 Architecture

```mermaid
flowchart TD
    Staff["Staff Member (Personal @gmail.com)"] -->|"1. Opens Web App & OAuth"| MailerApp["Mailer App (Execute as: USER ACCESSING)"]
    MailerApp -->|"2. Server-to-Server POST + SHARED_SECRET"| ControlAPI["Control API (Execute as: ME / Admin)"]
    ControlAPI -->|"3. ScriptLock + Read/Write"| Sheet["Google Sheet Database (8 Tabs, Admin Only)"]
    MailerApp -->|"4. MailApp.sendEmail()"| Gmail["Gmail (100/day GAS quota)"]
    Recipient["Vendor Recipient"] -->|"5. Clicks Unsubscribe (GET -> POST)"| ControlAPI
```

### Architectural Highlights
* **Two-Project Security Model**:
  * **Control API (`control_api/`)**: Deployed with **Execute as: ME** (Admin account), Access: **Anyone**. Owns the private Google Sheet database, enforces the staff allowlist, suppression register, 30-day contact cooldowns, two-phase commit locks, and serves the public bot-resistant unsubscribe flow.
  * **Mailer App (`mailer_app/`)**: Deployed with **Execute as: USER ACCESSING**, Access: **Anyone with a Google account**. Sends from the staff member's own Gmail account via `MailApp`.
* **Server-Derived Identity**: Staff identity is computed server-side via `Session.getActiveUser().getEmail()`.
* **Two-Phase Commit**: `/presend` reserves the recipient with `status = "pending"` inside `LockService.getScriptLock()`. `/log` updates to `sent` or `failed`.
* **Bot-Resistant Two-Step Unsubscribe**: `GET` renders a confirmation page; `POST` records permanent suppression. Links are signed with HMAC-SHA256 (365-day expiry).

## 1.2 Database Schema (8 Google Sheet Tabs)
1. `contact_state`: Fast lookup index (`is_suppressed`, `last_sent_at`, `last_status`).
2. `suppression`: Permanent opt-out register (`active` | `lifted`). Rows are never deleted.
3. `send_log`: Append-only transactional audit trail.
4. `campaigns`: Persistent campaign records.
5. `campaign_recipients`: Persistent recipient queues (`queued` | `pending` | `sent` | `failed`).
6. `staff`: Whitelist of authorized staff emails and admin flags.
7. `audit_log`: Admin records for manual suppression lifts (requires >= 10 char justification).
8. `activity_log`: Universal ledger of all user and system actions.

## 1.3 Setup & Deployment (Approach 1)

### Step 1: Deploy the Control API
1. Create a Google Sheet named `Vendor Outreach Database` in the Admin account and copy its **Spreadsheet ID**.
2. Go to [script.google.com](https://script.google.com) and create **Vendor Outreach Control API**.
3. Copy all files from `control_api/` (`appsscript.json`, `Config.js`, `Db.gs`, `Auth.gs`, `Activity.gs`, `Endpoints.gs`, `Setup.gs`, `Unsubscribe.html`, `Code.gs`).
4. Set **Script Properties**: `SPREADSHEET_ID`, `SHARED_SECRET`, `HMAC_KEY`, `AGENCY_NAME`, `AGENCY_POSTAL_ADDRESS`, `WINDOW_DAYS` (`30`).
5. Run **`setupDatabase`** in `Setup.gs` to create all 8 tabs and seed your admin email.
6. **Deploy > New Deployment** as **Web app** (`Execute as: Me`, `Who has access: Anyone`) and save the URL as `CONTROL_API_URL` in Script Properties.

### Step 2: Deploy the Mailer App
1. Create a second project **Vendor Outreach Mailer App** at [script.google.com](https://script.google.com).
2. Copy all files from `mailer_app/` (`appsscript.json`, `Config.js`, `ApiClient.js`, `MailerService.js`, `Code.js`, `index.html`).
3. Set **Script Properties**: `CONTROL_API_URL` and `SHARED_SECRET` (matching Step 1).
4. **Deploy > New Deployment** as **Web app** (`Execute as: User accessing`, `Who has access: Anyone with a Google account`).

### Verification (Approach 1)
```powershell
node tests/test_backend_logic.js
```

---

# Approach 2: FastAPI + Supabase + Gmail SMTP (`smtp_web_app/`)

Built for teams that need **500 emails/day** per personal `@gmail.com`, **file attachments**, **rich HTML formatting**, **saved contacts**, and **zero Google Sheets lag**.

## 2.1 Architecture

```mermaid
flowchart TD
    Staff["Staff Browser (THEME.md UI)"] -->|"HTTP / REST API"| FastAPI["FastAPI Backend (smtp_web_app/app/main.py)"]
    FastAPI -->|"SQLAlchemy (Indexed Queries)"| DB["Supabase PostgreSQL / SQLite"]
    FastAPI -->|"Background Thread + Fernet-Decrypted App Password"| SMTP["Gmail SMTP (smtp.gmail.com:465 SSL - 500/day)"]
    Recipient["Vendor Recipient"] -->|"Clicks Gmail's Unsubscribe link (POST /unsubscribe)"| FastAPI
```

### Key Features
* **Several Gmail accounts per person**: each sends up to 500 emails in a rolling 24 hours. When one reaches its limit, or Gmail rejects it, the next takes over. If none are left the campaign pauses and can be resumed.
* **Lists from Excel or CSV**: a single email column is enough. Lists are saved online as soon as they are uploaded and can be found again by file name in **Saved Contacts**.
* **No double sending**: nobody is emailed twice in a campaign, or again within `WINDOW_DAYS`, even if two people send to the same list at the same moment.
* **Admin page**: give and remove access, allow the Gmail accounts people add, add lists, and see every campaign, email, contact, unsubscribe and action. Any table downloads as CSV, or everything as one Excel workbook.
* **Encrypted credentials**: Gmail App Passwords are encrypted at rest (`ENCRYPTION_KEY`) and are never included in downloads.

### Who can do what
| | Staff | Administrator |
| :--- | :---: | :---: |
| Upload lists, write and send campaigns | Yes | Yes |
| Connect their own Gmail address | Yes | Yes |
| Connect extra Gmail addresses | After an administrator allows them | Yes |
| See other people's campaigns, the records and downloads | No | Yes |
| Give or remove access | No | Yes |

## 2.2 Setup & Usage Guide (Approach 2)

### Step 1: Configure `.env`
Copy `smtp_web_app/.env.example` to `smtp_web_app/.env`:
```env
APP_NAME=ClearDispatch
AGENCY_NAME=Suman Technologies
AGENCY_POSTAL_ADDRESS=100 Montgomery St, Suite 1500, San Francisco, CA 94104
BASE_URL=http://localhost:8000

SECRET_KEY=replace-with-random-32-char-secret
ENCRYPTION_KEY=replace-with-random-32-char-key

# First administrator, created on startup if there is none
ADMIN_EMAIL=you@example.com

# Local SQLite:
# DATABASE_URL=sqlite:///./smtp_web_app.db

# Or Supabase (use Transaction Pooler port 6543 + sslmode=require):
DATABASE_URL=postgresql://postgres.<project-ref>:<password>@aws-1-us-east-2.pooler.supabase.com:6543/postgres?sslmode=require

DAILY_LIMIT=500
WINDOW_DAYS=30
```

**Keep `ENCRYPTION_KEY` when you move to another server.** With a different key the saved App Passwords can't be read, and everyone has to connect their Gmail accounts again.

### Step 2: Install Dependencies & Start Server
```powershell
cd smtp_web_app
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\uvicorn.exe app.main:app --reload --port 8000
```
On startup the app creates any missing tables and upgrades older databases in place. On a public address it refuses to start with the example keys.

On a server, leave out `--reload`, run **one** worker (sending happens inside the app), and put it behind an HTTPS proxy on the same machine.

### Step 3: Sign In
Print a link for choosing the administrator's password. Use the same command if an administrator is ever locked out:
```powershell
.\.venv\Scripts\python.exe -m app.setup_link you@example.com
```
Then add everyone else under **Admin > Access**. Each person gets their own link to choose a password.

### Step 4: Send Emails
1. Open **Sending Accounts** and connect each Gmail address with its 16-character App Password. The page explains how to get one.
2. Write the email and upload an Excel or CSV list.
3. Click **Validate & Preview**, then **Start Background Dispatch**.

### Verification (Approach 2)
```powershell
cd smtp_web_app
.\.venv\Scripts\python.exe -m pytest tests -v
```
