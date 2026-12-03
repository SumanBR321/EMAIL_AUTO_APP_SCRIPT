# Vendor Outreach & Email Automation System

A compliance-first bulk email outreach platform built for teams using personal `@gmail.com` accounts. This repository provides **two complete architectural approaches** side-by-side so you can choose between **zero-server Google Apps Script hosting** or a **high-speed FastAPI + Supabase + Gmail SMTP web app**.

Built according to [DESIGN.md](DESIGN.md) and styled with [THEME.md](THEME.md).

---

## Which Approach Should You Use?

| Feature | Approach 1: Google Apps Script (`control_api/` + `mailer_app/`) | Approach 2: FastAPI + Supabase + Gmail SMTP (`smtp_web_app/`) |
| :--- | :--- | :--- |
| **Hosting & Cost** | **$0** (hosted on Google Apps Script + Google Sheets) | Requires Python hosting (e.g., Render, Railway, VPS) + Supabase/SQLite |
| **Daily Limit per `@gmail.com`** | **100 emails/day** (GAS `MailApp` platform cap) | **500 emails/day** (native Gmail SMTP limit) |
| **Database & Speed** | Google Sheets (8 tabs) | **PostgreSQL (Supabase)** or SQLite (indexed SQL, zero sheet lag) |
| **Staff Authentication** | Automatic Google OAuth (`Session.getActiveUser()`) | Staff allowlist + encrypted 16-char Gmail App Password |
| **Attachments** | Not supported in v1 | **Supported** (PDF, DOCX, images up to 10 MB via UI) |
| **Email Formatting** | Plain text / template | **Rich HTML editor** + styled **Unsubscribe** button |
| **Contact Management** | Paste or CSV upload per campaign | **Saved Contacts Directory** + checkbox selection + 1-click bulk mail |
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
│   │   ├── config.py     # Pydantic settings (.env)
│   │   ├── database.py   # SQLAlchemy models (7 tables, SSL auto-enforced)
│   │   ├── security.py   # Fernet App Password encryption & HMAC-SHA256 tokens
│   │   ├── smtp_sender.py# Gmail SMTP SSL (465) + HTML/Unsubscribe/Attachments
│   │   └── main.py       # FastAPI routes, background worker, 2-step unsubscribe
│   ├── templates/
│   │   ├── index.html    # THEME.md SPA (Compose, Saved Contacts, Dispatch, Admin)
│   │   └── unsubscribe.html
│   └── tests/            # Pytest suite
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
    Recipient["Vendor Recipient"] -->|"Clicks Styled Unsubscribe Button (GET -> POST /unsubscribe)"| FastAPI
```

### Key Features
* **500/day Rolling 24h Quota**: Tracks sends per staff email in `send_log` over a rolling 24-hour window.
* **Saved Contacts Directory**: Every imported CSV/contact is stored in `contacts` for 1-click reuse, with search, `eligible_only` filtering, and checkboxes to select specific recipients.
* **Attachments & HTML Editor**: Upload PDF/DOCX/images once per campaign (`/api/attachments/upload`) and compose formatted HTML with an automatically appended **Unsubscribe** pill button + `List-Unsubscribe` headers.
* **Encrypted Credentials**: Staff Gmail App Passwords are encrypted at rest using Fernet (`ENCRYPTION_KEY`).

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

# Local SQLite:
# DATABASE_URL=sqlite:///./smtp_web_app.db

# Or Supabase (use Transaction Pooler port 6543 + sslmode=require):
DATABASE_URL=postgresql://postgres.<project-ref>:<password>@aws-1-us-east-2.pooler.supabase.com:6543/postgres?sslmode=require

DAILY_LIMIT=500
WINDOW_DAYS=30
```

### Step 2: Install Dependencies & Start Server
```powershell
cd smtp_web_app
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\uvicorn.exe app.main:app --reload --port 8000
```
On startup, `init_db()` automatically creates all 7 tables (`staff`, `contacts`, `suppression`, `campaigns`, `campaign_recipients`, `send_log`, `activity_log`).

### Step 3: Send Emails
1. Open **http://localhost:8000**.
2. Click **SMTP Settings** (top right) and save your **16-character Gmail App Password** (generated in Google Account → Security → 2-Step Verification → App passwords).
3. Compose your HTML email, attach any documents, and paste/upload contacts (or pick them from **Saved Contacts**).
4. Click **Validate & Preview** → **Start Background Dispatch**.

### Verification (Approach 2)
```powershell
cd smtp_web_app
.\.venv\Scripts\python.exe -m pytest tests/test_smtp_web_app.py -v
```
