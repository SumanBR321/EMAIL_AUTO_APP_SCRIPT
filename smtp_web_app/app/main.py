"""FastAPI backend for ClearDispatch: contacts, campaigns, background sending and unsubscribe."""
import io
import json
import os
import threading
import time
import uuid
import zipfile
from datetime import timedelta, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from openpyxl import load_workbook
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import admin, auth, senders
from app.auth import require_admin, require_staff, templates
from app.common import clean_email, log_activity, role_of
from app.config import check_secrets, get_settings
from app.database import (
    Campaign,
    CampaignRecipient,
    Contact,
    SendLog,
    SenderAccount,
    SessionLocal,
    Staff,
    Suppression,
    get_db,
    init_db,
    utcnow,
)
from app.security import decrypt_secret, generate_unsub_token, verify_unsub_token
from app.senders import daily_capacity, my_senders, next_sender, remaining_quota, why_nothing_can_send
from app.smtp_sender import (
    GmailSession,
    GmailUnreachable,
    SenderLimitReached,
    SenderRejected,
    build_email_html,
    build_message,
    render_merge_fields,
)

settings = get_settings()
app = FastAPI(title=settings.APP_NAME, docs_url=None, redoc_url=None, openapi_url=None)
for module in (auth, senders, admin):
    app.include_router(module.router)

MAX_CONTACTS_LISTED = 5000
MAX_SHEET_ROWS = 50_000
MAX_SHEET_MB = 10
MAX_TOTAL_ATTACHMENTS_MB = 18  # Gmail allows 25 MB after encoding, which adds about a third


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    if request.url.path.startswith("/api/") or request.url.path == "/":
        response.headers["Cache-Control"] = "no-store"
    return response


@app.on_event("startup")
def on_startup():
    check_secrets(settings)
    init_db()
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    email = clean_email(settings.ADMIN_EMAIL)
    with SessionLocal() as db:
        if email and not db.query(Staff).filter(Staff.is_admin.is_(True)).first():
            db.merge(Staff(email=email, display_name=email.split("@")[0], is_active=True, is_admin=True))
            if not db.get(SenderAccount, email):
                db.add(SenderAccount(email=email, staff_email=email, is_approved=True))
            db.commit()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def merge_tags(current: str, new: str) -> str:
    tags = [t for t in (current or "").split(", ") if t]
    if new in tags or len(", ".join(tags + [new])) > 255:
        return current or ""
    return ", ".join(tags + [new])


def in_cooldown(contact: Contact) -> bool:
    if not contact.last_sent_at or contact.last_status not in ("sent", "pending"):
        return False
    return contact.last_sent_at.replace(tzinfo=timezone.utc) > utcnow() - timedelta(days=settings.WINDOW_DAYS)


def save_contacts(db: Session, items: List["ContactInput"], added_by: str):
    """Add or update contacts using batched lookups. Returns (contacts by email, added, updated, invalid).

    The caller commits. One lookup per contact is far too slow against a remote database.
    """
    cleaned, invalid = {}, 0
    for item in items:
        email = clean_email(item.email)
        if not email:
            invalid += 1
            continue
        fields = cleaned.setdefault(email, {})
        for key in ("name", "company", "tags"):
            value = getattr(item, key).strip()[:255]
            if value:
                fields[key] = value

    emails = list(cleaned)
    by_email = {}
    for i in range(0, len(emails), 500):
        for contact in db.query(Contact).filter(Contact.email.in_(emails[i : i + 500])):
            by_email[contact.email] = contact
    updated = len(by_email)

    for email, fields in cleaned.items():
        contact = by_email.get(email)
        if contact is None:
            contact = by_email[email] = Contact(email=email, added_by=added_by)
            db.add(contact)
        for key, value in fields.items():
            if key == "tags":
                value = merge_tags(contact.tags, value)
            if getattr(contact, key) != value:
                setattr(contact, key, value)
    return by_email, len(cleaned) - updated, updated, invalid


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------
class ProfileUpdate(BaseModel):
    display_name: str
    reply_to: str = ""


class ContactInput(BaseModel):
    email: str
    name: str = ""
    company: str = ""
    tags: str = ""


class PreviewRequest(BaseModel):
    name: str = "Vendor Outreach"
    subject: str
    body_html: str
    contacts: List[ContactInput]
    attachments: List[str] = []  # ids returned by the upload


class UnsuppressRequest(BaseModel):
    email: str
    reason: str


# ---------------------------------------------------------------------------
# Signed-in person
# ---------------------------------------------------------------------------
@app.get("/api/context")
def get_context(staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    accounts = my_senders(db, staff.email)
    return {
        "callerEmail": staff.email,
        "displayName": staff.display_name or staff.email,
        "isAdmin": staff.is_admin,
        "replyTo": staff.reply_to,
        "senders": accounts,
        "remainingQuota": remaining_quota(accounts),
        "dailyCapacity": daily_capacity(accounts),
        "dailyLimit": settings.DAILY_LIMIT,
        "windowDays": settings.WINDOW_DAYS,
        "agencyName": settings.AGENCY_NAME,
        "agencyPostalAddress": settings.AGENCY_POSTAL_ADDRESS,
    }


@app.post("/api/profile")
def update_profile(payload: ProfileUpdate, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    reply_to = clean_email(payload.reply_to)
    if payload.reply_to.strip() and not reply_to:
        raise HTTPException(status_code=400, detail="Enter a valid reply-to address, or leave it empty.")
    staff.display_name = payload.display_name.strip()[:255]
    staff.reply_to = reply_to
    db.commit()
    log_activity(db, staff.email, role_of(staff), "session", "profile_updated", staff.email)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Saved Contacts Directory (1-click bulk mail + selective checkboxes)
# ---------------------------------------------------------------------------
@app.get("/api/contacts")
def list_contacts(
    search: str = "",
    eligible_only: bool = False,
    staff: Staff = Depends(require_staff),
    db: Session = Depends(get_db),
):
    q = db.query(Contact)
    term = search.strip()
    if term:
        columns = (Contact.email, Contact.name, Contact.company, Contact.tags)
        q = q.filter(or_(*(col.icontains(term, autoescape=True) for col in columns)))
    cutoff = utcnow() - timedelta(days=settings.WINDOW_DAYS)
    if eligible_only:
        # Filter before the limit, so eligible contacts are never hidden behind ineligible ones.
        q = q.filter(
            Contact.is_suppressed.is_(False),
            or_(
                Contact.last_sent_at.is_(None),
                Contact.last_sent_at <= cutoff,
                Contact.last_status.not_in(("sent", "pending")),
            ),
        )
    rows = q.order_by(Contact.updated_at.desc(), Contact.email).limit(MAX_CONTACTS_LISTED + 1).all()
    truncated = len(rows) > MAX_CONTACTS_LISTED
    rows = rows[:MAX_CONTACTS_LISTED]

    result = []
    for c in rows:
        eligible = not c.is_suppressed and not in_cooldown(c)
        result.append(
            {
                "email": c.email,
                "name": c.name,
                "company": c.company,
                "tags": c.tags,
                "is_suppressed": c.is_suppressed,
                "in_cooldown": in_cooldown(c),
                "eligible": eligible,
                "last_sent_at": c.last_sent_at.isoformat() if c.last_sent_at else None,
            }
        )
    return {"contacts": result, "truncated": truncated}


@app.post("/api/contacts/upsert")
def upsert_contacts(contacts: List[ContactInput], staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    _, added, updated, invalid = save_contacts(db, contacts, staff.email)
    db.commit()
    log_activity(db, staff.email, role_of(staff), "contacts", "contacts_saved", details={"added": added, "updated": updated})
    return {"ok": True, "added": added, "updated": updated, "invalid": invalid}


# ---------------------------------------------------------------------------
# Uploads
# ---------------------------------------------------------------------------
@app.post("/api/sheets/read")
def read_sheet(file: UploadFile = File(...), staff: Staff = Depends(require_staff)):
    """Rows of the first Excel sheet that contains email addresses. The browser picks out the columns."""
    data = file.file.read(MAX_SHEET_MB * 1024 * 1024 + 1)
    if len(data) > MAX_SHEET_MB * 1024 * 1024:
        raise HTTPException(status_code=400, detail=f"This file is larger than {MAX_SHEET_MB} MB.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 300 * 1024 * 1024:
                raise ValueError("unpacked file is too large")
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        for sheet in book.worksheets:
            rows = [
                ["" if cell is None else str(cell)[:255] for cell in row[:50]]
                for row in sheet.iter_rows(max_row=MAX_SHEET_ROWS + 1, values_only=True)
            ]
            if any("@" in cell for row in rows for cell in row):
                break
    except Exception:
        raise HTTPException(status_code=400, detail="This file couldn't be read. Save it as .xlsx or .csv and try again.")
    if len(rows) > MAX_SHEET_ROWS:
        raise HTTPException(status_code=400, detail=f"This sheet has more than {MAX_SHEET_ROWS:,} rows. Split it into smaller files.")
    return {"rows": rows}


def stored_attachment(file_id: str) -> Optional[Path]:
    """The uploaded file with this id. Never resolves to anything outside the uploads folder."""
    name = Path(file_id.replace("\\", "/")).name  # campaigns from earlier versions stored full paths
    path = Path(settings.UPLOAD_DIR) / name
    return path if "__" in name and path.is_file() else None


@app.post("/api/attachments/upload")
def upload_attachments(files: List[UploadFile] = File(...), staff: Staff = Depends(require_staff)):
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    max_bytes = settings.MAX_ATTACHMENT_MB * 1024 * 1024
    saved = []
    for f in files:
        data = f.file.read(max_bytes + 1)
        name = Path((f.filename or "attachment").replace("\\", "/")).name[-120:]
        if len(data) > max_bytes:
            raise HTTPException(status_code=400, detail=f"'{name}' is larger than {settings.MAX_ATTACHMENT_MB} MB.")
        file_id = f"{uuid.uuid4().hex}__{name}"
        (Path(settings.UPLOAD_DIR) / file_id).write_bytes(data)
        saved.append({"filename": name, "id": file_id, "size": len(data)})
    return {"ok": True, "files": saved}


# ---------------------------------------------------------------------------
# Campaign Preview & Background Dispatch
# ---------------------------------------------------------------------------
@app.post("/api/campaigns/preview")
def preview_campaign(req: PreviewRequest, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    attachments = [stored_attachment(file_id) for file_id in req.attachments if "/" not in file_id and "\\" not in file_id]
    if len(attachments) != len(req.attachments) or None in attachments:
        raise HTTPException(status_code=400, detail="An attachment is missing. Remove it and attach it again.")
    if sum(path.stat().st_size for path in attachments) > MAX_TOTAL_ATTACHMENTS_MB * 1024 * 1024:
        raise HTTPException(status_code=400, detail=f"The attachments add up to more than {MAX_TOTAL_ATTACHMENTS_MB} MB, which Gmail won't send.")
    campaign_id = f"camp_{uuid.uuid4().hex[:12]}"

    total = len(req.contacts)
    valid = invalid = duplicate = suppressed = recently_contacted = sendable = 0
    seen = set()
    recipients_preview = []
    # Everyone previewed is also saved to the directory.
    saved, _, _, _ = save_contacts(db, req.contacts, staff.email)

    for item in req.contacts:
        email = item.email.strip().lower()
        name = item.name.strip()
        company = item.company.strip()

        if email not in saved:
            invalid += 1
            recipients_preview.append({"email": email or "invalid", "name": name, "company": company, "status": "invalid"})
            continue
        if email in seen:
            duplicate += 1
            continue
        seen.add(email)
        valid += 1

        contact = saved[email]
        name, company = name or contact.name or "", company or contact.company or ""
        if contact.is_suppressed:
            suppressed += 1
            recipients_preview.append({"email": email, "name": name, "company": company, "status": "suppressed"})
            continue

        if in_cooldown(contact):
            recently_contacted += 1
            recipients_preview.append({"email": email, "name": name, "company": company, "status": "recent"})
            continue

        sendable += 1
        recipients_preview.append({"email": email, "name": name, "company": company, "status": "sendable"})

    campaign = Campaign(
        campaign_id=campaign_id,
        staff_email=staff.email,
        name=req.name.strip() or "Vendor Outreach",
        subject=req.subject.strip(),
        body_html=req.body_html,
        attachment_paths_json=json.dumps([path.name for path in attachments]),
        total_count=sendable,
        status="draft",
    )
    db.add(campaign)
    db.flush()
    for r in recipients_preview:
        if r["status"] == "sendable":
            db.add(
                CampaignRecipient(
                    campaign_id=campaign_id,
                    recipient_email=r["email"],
                    recipient_name=r["name"],
                    company_name=r["company"],
                    status="queued",
                )
            )
    db.commit()

    log_activity(db, staff.email, role_of(staff), "campaign", "contacts_previewed", campaign_id, {"total": total, "sendable": sendable})
    return {
        "campaign_id": campaign_id,
        "total": total,
        "valid": valid,
        "invalid": invalid,
        "duplicate": duplicate,
        "suppressed": suppressed,
        "recently_contacted": recently_contacted,
        "sendable": sendable,
        "without_name": sum(r["status"] == "sendable" and not r["name"] for r in recipients_preview),
        "without_company": sum(r["status"] == "sendable" and not r["company"] for r in recipients_preview),
        "remainingQuota": remaining_quota(my_senders(db, staff.email)),
        "recipients": recipients_preview[:100],
    }


_workers = {}  # campaign_id -> latest dispatch thread in this process
_workers_lock = threading.Lock()


def _is_sending(campaign_id: str) -> bool:
    thread = _workers.get(campaign_id)
    return bool(thread and thread.is_alive())


def _dispatch_after(previous: Optional[threading.Thread], campaign_id: str, staff_email: str):
    """Wait for any earlier worker to finish, so a quick pause and resume never sends twice."""
    if previous:
        previous.join()
    _dispatch_worker(campaign_id, staff_email)


def _change_status(db: Session, campaign_id: str, allowed: tuple, new_status: str, error: str):
    """Move a campaign to new_status only if it is in an allowed status right now."""
    changed = (
        db.query(Campaign)
        .filter(Campaign.campaign_id == campaign_id, Campaign.status.in_(allowed))
        .update({"status": new_status, "status_note": ""}, synchronize_session=False)
    )
    db.commit()
    if not changed:
        raise HTTPException(status_code=409, detail=error)


def _finish(db: Session, campaign: Campaign, status: str, action: str, note: str = ""):
    """End this run, unless the person has paused or stopped the campaign in the meantime."""
    campaign_id, staff_email = campaign.campaign_id, campaign.staff_email
    changed = (
        db.query(Campaign)
        .filter(Campaign.campaign_id == campaign_id, Campaign.status == "active")
        .update({"status": status, "status_note": note}, synchronize_session=False)
    )
    db.commit()
    if changed:
        log_activity(db, staff_email, "staff", "campaign", action, campaign_id, {"note": note} if note else None, "blocked" if note else "success")


def _dispatch_worker(campaign_id: str, staff_email: str):
    """Send queued recipients one by one, moving to the next Gmail account when one reaches its limit."""
    db = SessionLocal()
    sessions = {}  # sender email -> GmailSession
    try:
        staff = db.get(Staff, staff_email)
        campaign = db.get(Campaign, campaign_id)
        if not staff or not campaign:
            return
        attachments = [stored_attachment(p) for p in json.loads(campaign.attachment_paths_json or "[]")]
        if None in attachments:
            return _finish(db, campaign, "paused", "attachment_missing", "An attachment is no longer on the server. Stop this campaign and create it again.")

        while True:
            db.expire_all()  # see changes made by other requests
            if campaign.status != "active":
                break
            if not staff.is_active:
                _finish(db, campaign, "paused", "access_removed", "This person no longer has access.")
                break

            rec = (
                db.query(CampaignRecipient)
                .filter(CampaignRecipient.campaign_id == campaign_id, CampaignRecipient.status == "queued")
                .order_by(CampaignRecipient.id.asc())
                .first()
            )
            if not rec:
                _finish(db, campaign, "completed", "campaign_completed")
                break

            # Things may have changed since the preview: an unsubscribe, or a colleague emailing the same person.
            contact = db.get(Contact, rec.recipient_email)
            skip = "Unsubscribed" if contact and contact.is_suppressed else "Emailed recently" if contact and in_cooldown(contact) else ""
            if skip:
                rec.status, rec.error_message = "skipped", skip
                db.commit()
                continue

            accounts = my_senders(db, staff_email)
            sender_email = next_sender(accounts)
            if not sender_email:
                _finish(db, campaign, "paused", "no_account_available", why_nothing_can_send(accounts))
                break
            sender = db.get(SenderAccount, sender_email)

            unsub_url = f"{settings.BASE_URL.rstrip('/')}/unsubscribe?token={generate_unsub_token(rec.recipient_email)}"
            body = render_merge_fields(campaign.body_html, rec.recipient_name, rec.company_name)
            message = build_message(
                sender_email=sender_email,
                sender_name=f"{staff.display_name} - {settings.AGENCY_NAME}" if staff.display_name else settings.AGENCY_NAME,
                recipient_email=rec.recipient_email,
                subject=render_merge_fields(campaign.subject, rec.recipient_name, rec.company_name, as_html=False),
                html_body=build_email_html(body, settings.AGENCY_NAME, settings.AGENCY_POSTAL_ADDRESS, unsub_url),
                unsub_url=unsub_url,
                attachments=attachments,
                reply_to=staff.reply_to,
            )
            send_log = SendLog(
                log_id=f"log_{uuid.uuid4().hex[:16]}",
                campaign_id=campaign_id,
                staff_email=staff_email,
                sender_email=sender_email,
                recipient_email=rec.recipient_email,
                subject=campaign.subject,
                status="pending",
            )
            rec.status = "pending"
            db.add(send_log)
            password_enc = sender.app_password_enc
            db.commit()

            try:
                session = sessions.get(sender_email)
                if not session or session.password_enc != password_enc:
                    session = sessions[sender_email] = GmailSession(sender_email, decrypt_secret(password_enc))
                    session.password_enc = password_enc
                session.send(message)
            except (SenderRejected, SenderLimitReached, GmailUnreachable) as exc:
                # Nothing went out, so this recipient goes back in the queue.
                rec.status = "queued"
                db.delete(send_log)
                if isinstance(exc, SenderRejected):
                    sender.problem = "Gmail rejected the App Password"
                elif isinstance(exc, SenderLimitReached):
                    sender.blocked_until = utcnow() + timedelta(hours=exc.hours)
                db.commit()
                if isinstance(exc, GmailUnreachable):
                    _finish(db, campaign, "paused", "gmail_unreachable", "The server couldn't reach Gmail. Click Resume to try again.")
                    break
                log_activity(db, staff_email, "staff", "campaign", "sending_account_skipped", sender_email, {"reason": str(exc)[:300]}, "blocked")
                continue
            except Exception as exc:
                rec.status = send_log.status = "failed"
                rec.error_message = send_log.error_message = str(exc)[:400]
                campaign.failed_count += 1
            else:
                rec.status = send_log.status = "sent"
                campaign.sent_count += 1
                if contact:
                    contact.last_sent_at = utcnow()
                    contact.last_status = "sent"
                    contact.last_staff_email = staff_email
            send_log.completed_at = utcnow()
            db.commit()
            time.sleep(settings.SEND_DELAY_SECONDS)
    finally:
        for session in sessions.values():
            session.close()
        db.close()


def own_campaign(campaign_id: str, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)) -> Campaign:
    """The campaign, if it belongs to the person asking or they are an administrator."""
    campaign = db.get(Campaign, campaign_id)
    if not campaign or (campaign.staff_email != staff.email and not staff.is_admin):
        raise HTTPException(status_code=404, detail="Campaign not found.")
    return campaign


@app.post("/api/campaigns/{campaign_id}/start")
def start_campaign(
    campaign_id: str,
    campaign: Campaign = Depends(own_campaign),
    staff: Staff = Depends(require_staff),
    db: Session = Depends(get_db),
):
    owner = campaign.staff_email
    accounts = my_senders(db, owner)
    if not next_sender(accounts):
        raise HTTPException(status_code=400, detail=why_nothing_can_send(accounts))
    if not campaign.total_count:
        raise HTTPException(status_code=400, detail="This campaign has no one to send to.")
    staff_email, role = staff.email, role_of(staff)

    with _workers_lock:
        others = db.query(Campaign.campaign_id).filter(
            Campaign.staff_email == owner, Campaign.status == "active", Campaign.campaign_id != campaign_id
        )
        if any(_is_sending(other_id) for (other_id,) in others):
            raise HTTPException(status_code=409, detail="Another campaign is still sending. Wait for it to finish, or stop it first.")
        # "active" with no worker means the server restarted mid-send, so it may be picked up again.
        allowed = ("draft", "paused") if _is_sending(campaign_id) else ("draft", "paused", "active")
        _change_status(db, campaign_id, allowed, "active", "This campaign is already sending or has finished.")
        t = threading.Thread(target=_dispatch_after, args=(_workers.get(campaign_id), campaign_id, owner), daemon=True)
        _workers[campaign_id] = t
        t.start()
    log_activity(db, staff_email, role, "campaign", "campaign_started", campaign_id)
    return {"ok": True, "status": "active"}


@app.post("/api/campaigns/{campaign_id}/pause")
def pause_campaign(
    campaign_id: str,
    campaign: Campaign = Depends(own_campaign),
    staff: Staff = Depends(require_staff),
    db: Session = Depends(get_db),
):
    _change_status(db, campaign_id, ("active",), "paused", "Only a campaign that is sending can be paused.")
    log_activity(db, staff.email, role_of(staff), "campaign", "campaign_paused", campaign_id)
    return {"ok": True, "status": "paused"}


@app.post("/api/campaigns/{campaign_id}/stop")
def stop_campaign(
    campaign_id: str,
    campaign: Campaign = Depends(own_campaign),
    staff: Staff = Depends(require_staff),
    db: Session = Depends(get_db),
):
    _change_status(db, campaign_id, ("active", "paused"), "stopped", "This campaign is not sending.")
    log_activity(db, staff.email, role_of(staff), "campaign", "campaign_stopped", campaign_id)
    return {"ok": True, "status": "stopped"}


@app.get("/api/campaigns/current")
def current_campaign(staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    """The caller's latest unfinished campaign, so the Dispatch page survives a refresh."""
    row = (
        db.query(Campaign.campaign_id)
        .filter(Campaign.staff_email == staff.email, Campaign.status.in_(("active", "paused")))
        .order_by(Campaign.updated_at.desc())
        .first()
    )
    return {"campaign_id": row[0] if row else None}


@app.get("/api/campaigns/{campaign_id}/status")
def campaign_status(campaign_id: str, campaign: Campaign = Depends(own_campaign), db: Session = Depends(get_db)):
    accounts = my_senders(db, campaign.staff_email)
    recent = (
        db.query(CampaignRecipient)
        .filter(CampaignRecipient.campaign_id == campaign_id, CampaignRecipient.status != "queued")
        .order_by(CampaignRecipient.updated_at.desc())
        .limit(50)
        .all()
    )
    return {
        "campaign_id": campaign.campaign_id,
        "name": campaign.name,
        "status": campaign.status,
        "interrupted": campaign.status == "active" and not _is_sending(campaign_id),
        "total_count": campaign.total_count,
        "sent_count": campaign.sent_count,
        "failed_count": campaign.failed_count,
        "note": campaign.status_note,
        "senders": accounts,
        "remainingQuota": remaining_quota(accounts),
        "dailyCapacity": daily_capacity(accounts),
        "feed": [
            {
                "email": r.recipient_email,
                "status": r.status,
                "message": r.error_message or ("Delivered" if r.status == "sent" else r.status),
                "updated_at": r.updated_at.isoformat() if r.updated_at else "",
            }
            for r in recent
        ],
    }


# ---------------------------------------------------------------------------
# Admin: Suppression
# ---------------------------------------------------------------------------
@app.post("/api/admin/unsuppress")
def unsuppress(req: UnsuppressRequest, admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    if len(req.reason.strip()) < 10:
        raise HTTPException(status_code=400, detail="Justification must be at least 10 characters.")
    email = req.email.strip().lower()
    supp = db.query(Suppression).filter(Suppression.email == email).first()
    if not supp:
        raise HTTPException(status_code=404, detail="Suppression record not found.")
    supp.status = "lifted"
    supp.lifted_reason = req.reason.strip()
    supp.lifted_at = utcnow()
    supp.lifted_by = admin.email

    contact = db.query(Contact).filter(Contact.email == email).first()
    if contact:
        contact.is_suppressed = False
        contact.suppression_reason = ""
    db.commit()
    log_activity(db, admin.email, "admin", "admin", "suppress_lifted", email, {"reason": req.reason.strip()})
    return {"ok": True}


# ---------------------------------------------------------------------------
# Public Two-Step Bot-Resistant Unsubscribe
# ---------------------------------------------------------------------------
@app.get("/unsubscribe", response_class=HTMLResponse)
def unsubscribe_get(request: Request, token: str = "", db: Session = Depends(get_db)):
    res = verify_unsub_token(token)
    if res["valid"]:
        log_activity(db, res["email"], "recipient", "compliance", "unsub_page_viewed", res["email"])
        return templates.TemplateResponse(
            request,
            "unsubscribe.html",
            {
                "view": "confirm",
                "pageTitle": f"Confirm Unsubscribe - {settings.AGENCY_NAME}",
                "agencyName": settings.AGENCY_NAME,
                "agencyPostalAddress": settings.AGENCY_POSTAL_ADDRESS,
                "recipientEmail": res["email"],
                "token": token,
                "errorMessage": "",
            },
        )
    return templates.TemplateResponse(
        request,
        "unsubscribe.html",
        {
            "view": "error",
            "pageTitle": f"Invalid Link - {settings.AGENCY_NAME}",
            "agencyName": settings.AGENCY_NAME,
            "agencyPostalAddress": settings.AGENCY_POSTAL_ADDRESS,
            "recipientEmail": "",
            "token": "",
            "errorMessage": res["error"] or "This unsubscribe link is invalid or expired.",
        },
    )


@app.post("/unsubscribe", response_class=HTMLResponse)
def unsubscribe_post(request: Request, token: str = "", form_token: str = Form("", alias="token"), db: Session = Depends(get_db)):
    # The page posts the token as a form field. Gmail's own Unsubscribe button leaves it in the address.
    res = verify_unsub_token(form_token or token)
    if not res["valid"]:
        return templates.TemplateResponse(
            request,
            "unsubscribe.html",
            {
                "view": "error",
                "pageTitle": f"Invalid Link - {settings.AGENCY_NAME}",
                "agencyName": settings.AGENCY_NAME,
                "agencyPostalAddress": settings.AGENCY_POSTAL_ADDRESS,
                "recipientEmail": "",
                "token": "",
                "errorMessage": res["error"] or "Invalid token.",
            },
        )

    email = res["email"]
    supp = db.query(Suppression).filter(Suppression.email == email).first()
    if supp:
        supp.status = "active"
        supp.reason = "unsubscribe"
        supp.source = "recipient_link"
    else:
        db.add(Suppression(email=email, status="active", reason="unsubscribe", source="recipient_link"))

    contact = db.query(Contact).filter(Contact.email == email).first()
    if contact:
        contact.is_suppressed = True
        contact.suppression_reason = "unsubscribe"
    else:
        db.add(Contact(email=email, is_suppressed=True, suppression_reason="unsubscribe"))

    db.commit()
    log_activity(db, email, "recipient", "compliance", "unsub_confirmed", email)
    return templates.TemplateResponse(
        request,
        "unsubscribe.html",
        {
            "view": "success",
            "pageTitle": f"Unsubscribed - {settings.AGENCY_NAME}",
            "agencyName": settings.AGENCY_NAME,
            "agencyPostalAddress": settings.AGENCY_POSTAL_ADDRESS,
            "recipientEmail": email,
            "token": "",
            "errorMessage": "",
        },
    )
