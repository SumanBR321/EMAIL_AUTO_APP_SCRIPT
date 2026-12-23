"""FastAPI backend for ClearDispatch (SMTP + Database Edition, 500/day)."""
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import (
    ActivityLog,
    Campaign,
    CampaignRecipient,
    Contact,
    SendLog,
    SessionLocal,
    Staff,
    Suppression,
    get_db,
    init_db,
    utcnow,
)
from app.security import decrypt_secret, encrypt_secret, generate_unsub_token, verify_unsub_token
from app.smtp_sender import build_email_html, render_merge_fields, send_via_gmail_smtp

settings = get_settings()
app = FastAPI(title=settings.APP_NAME)
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))
MAX_CONTACTS_LISTED = 1000
EMAIL_REGEX = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


@app.on_event("startup")
def on_startup():
    init_db()
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    # Seed default local admin if staff table is empty
    db = SessionLocal()
    try:
        if not db.query(Staff).filter(Staff.email == "sumanbr16@gmail.com").first():
            db.add(
                Staff(
                    email="sumanbr16@gmail.com",
                    display_name="System Administrator",
                    is_active=True,
                    is_admin=True,
                )
            )
            db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def log_activity(
    db: Session,
    actor_email: str,
    actor_role: str,
    category: str,
    action: str,
    target_id: str = "",
    details: dict = None,
    status: str = "success",
):
    db.add(
        ActivityLog(
            actor_email=actor_email,
            actor_role=actor_role,
            action_category=category,
            action=action,
            target_entity_id=target_id,
            details_json=json.dumps(details or {}),
            status=status,
        )
    )
    db.commit()


def get_remaining_quota(db: Session, staff_email: str) -> int:
    cutoff = utcnow() - timedelta(hours=24)
    sent_24h = (
        db.query(func.count(SendLog.log_id))
        .filter(
            SendLog.staff_email == staff_email.lower(),
            SendLog.status.in_(["sent", "pending"]),
            SendLog.created_at >= cutoff,
        )
        .scalar()
        or 0
    )
    return max(0, settings.DAILY_LIMIT - int(sent_24h))


def save_contacts(db: Session, items: List["ContactInput"]):
    """Add or update contacts using batched lookups. Returns (contacts by email, added, updated, invalid).

    The caller commits. One lookup per contact is far too slow against a remote database.
    """
    cleaned, invalid = {}, 0
    for item in items:
        email = item.email.strip().lower()
        if len(email) > 255 or not EMAIL_REGEX.match(email):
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
            contact = by_email[email] = Contact(email=email)
            db.add(contact)
        for key, value in fields.items():
            if getattr(contact, key) != value:
                setattr(contact, key, value)
    return by_email, len(cleaned) - updated, updated, invalid


def require_staff(x_staff_email: Optional[str] = Header(default=None), db: Session = Depends(get_db)) -> Staff:
    email = (x_staff_email or "sumanbr16@gmail.com").strip().lower()
    staff = db.query(Staff).filter(Staff.email == email).first()
    if not staff or not staff.is_active:
        raise HTTPException(status_code=403, detail="Your account is not on the active staff allowlist.")
    return staff


def require_admin(staff: Staff = Depends(require_staff)) -> Staff:
    if not staff.is_admin:
        raise HTTPException(status_code=403, detail="Administrator privileges required.")
    return staff


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------
class ProfileUpdate(BaseModel):
    display_name: Optional[str] = None
    app_password: Optional[str] = None
    reply_to: Optional[str] = None


class ContactInput(BaseModel):
    email: str
    name: str = ""
    company: str = ""
    tags: str = ""


class PreviewRequest(BaseModel):
    campaign_id: Optional[str] = None
    name: str = "Vendor Outreach"
    subject: str
    body_html: str
    contacts: List[ContactInput]
    attachment_paths: List[str] = []


class UnsuppressRequest(BaseModel):
    email: str
    reason: str


# ---------------------------------------------------------------------------
# UI & Health
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "index.html")


@app.get("/api/context")
def get_context(staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    return {
        "callerEmail": staff.email,
        "displayName": staff.display_name or staff.email,
        "isAdmin": staff.is_admin,
        "hasAppPassword": bool(staff.smtp_app_password_enc),
        "replyTo": staff.reply_to,
        "remainingQuota": get_remaining_quota(db, staff.email),
        "dailyLimit": settings.DAILY_LIMIT,
        "windowDays": settings.WINDOW_DAYS,
        "agencyName": settings.AGENCY_NAME,
        "agencyPostalAddress": settings.AGENCY_POSTAL_ADDRESS,
    }


@app.post("/api/profile")
def update_profile(payload: ProfileUpdate, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    if payload.display_name is not None:
        staff.display_name = payload.display_name.strip()
    if payload.reply_to is not None:
        staff.reply_to = payload.reply_to.strip().lower()
    if payload.app_password is not None and payload.app_password.strip():
        cleaned_pw = payload.app_password.replace(" ", "").strip()
        staff.smtp_app_password_enc = encrypt_secret(cleaned_pw)
    db.commit()
    log_activity(db, staff.email, "admin" if staff.is_admin else "staff", "session", "profile_updated", staff.email)
    return {"ok": True, "hasAppPassword": bool(staff.smtp_app_password_enc)}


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
        in_cooldown = bool(
            c.last_sent_at
            and c.last_sent_at.replace(tzinfo=timezone.utc) > cutoff
            and c.last_status in ("sent", "pending")
        )
        eligible = (not c.is_suppressed) and (not in_cooldown)
        result.append(
            {
                "email": c.email,
                "name": c.name,
                "company": c.company,
                "tags": c.tags,
                "is_suppressed": c.is_suppressed,
                "in_cooldown": in_cooldown,
                "eligible": eligible,
                "last_sent_at": c.last_sent_at.isoformat() if c.last_sent_at else None,
            }
        )
    return {"contacts": result, "truncated": truncated}


@app.post("/api/contacts/upsert")
def upsert_contacts(contacts: List[ContactInput], staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    _, added, updated, invalid = save_contacts(db, contacts)
    db.commit()
    log_activity(db, staff.email, "admin" if staff.is_admin else "staff", "contacts", "contacts_saved", details={"added": added, "updated": updated})
    return {"ok": True, "added": added, "updated": updated, "invalid": invalid}


# ---------------------------------------------------------------------------
# Attachments Upload
# ---------------------------------------------------------------------------
@app.post("/api/attachments/upload")
async def upload_attachments(
    files: List[UploadFile] = File(...),
    staff: Staff = Depends(require_staff),
):
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    max_bytes = settings.MAX_ATTACHMENT_MB * 1024 * 1024
    saved = []
    for f in files:
        data = await f.read()
        if len(data) > max_bytes:
            raise HTTPException(status_code=400, detail=f"'{f.filename}' exceeds {settings.MAX_ATTACHMENT_MB} MB limit.")
        safe_name = Path(f.filename or "attachment").name
        dest = Path(settings.UPLOAD_DIR) / f"{uuid.uuid4().hex[:10]}__{safe_name}"
        dest.write_bytes(data)
        saved.append({"filename": safe_name, "path": str(dest), "size": len(data)})
    return {"ok": True, "files": saved}


# ---------------------------------------------------------------------------
# Campaign Preview & Background Dispatch
# ---------------------------------------------------------------------------
@app.post("/api/campaigns/preview")
def preview_campaign(req: PreviewRequest, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    campaign_id = req.campaign_id or f"camp_{uuid.uuid4().hex[:8]}"
    cutoff = utcnow() - timedelta(days=settings.WINDOW_DAYS)

    total = len(req.contacts)
    valid = invalid = duplicate = suppressed = recently_contacted = sendable = 0
    seen = set()
    recipients_preview = []
    # Everyone previewed is also saved to the directory.
    saved, _, _, _ = save_contacts(db, req.contacts)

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
        if contact.is_suppressed:
            suppressed += 1
            recipients_preview.append({"email": email, "name": name, "company": company, "status": "suppressed"})
            continue

        if contact.last_sent_at and contact.last_sent_at.replace(tzinfo=timezone.utc) > cutoff and contact.last_status in ("sent", "pending"):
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
        attachment_paths_json=json.dumps(req.attachment_paths),
        total_count=sendable,
        status="draft",
    )
    db.merge(campaign)
    db.query(CampaignRecipient).filter(CampaignRecipient.campaign_id == campaign_id).delete()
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

    log_activity(db, staff.email, "admin" if staff.is_admin else "staff", "campaign", "contacts_previewed", campaign_id, {"total": total, "sendable": sendable})
    return {
        "campaign_id": campaign_id,
        "total": total,
        "valid": valid,
        "invalid": invalid,
        "duplicate": duplicate,
        "suppressed": suppressed,
        "recently_contacted": recently_contacted,
        "sendable": sendable,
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
        .update({"status": new_status}, synchronize_session=False)
    )
    db.commit()
    if not changed:
        raise HTTPException(status_code=409, detail=error)


def _dispatch_worker(campaign_id: str, staff_email: str):
    """Background thread sending queued recipients via Gmail SMTP."""
    db = SessionLocal()
    try:
        staff = db.query(Staff).filter(Staff.email == staff_email).first()
        campaign = db.query(Campaign).filter(Campaign.campaign_id == campaign_id).first()
        if not staff or not campaign or not staff.smtp_app_password_enc:
            return
        app_password = decrypt_secret(staff.smtp_app_password_enc)
        attachments = json.loads(campaign.attachment_paths_json or "[]")

        while True:
            db.refresh(campaign)
            if campaign.status in ("paused", "stopped", "completed"):
                break

            if get_remaining_quota(db, staff.email) <= 0:
                campaign.status = "paused"
                db.commit()
                log_activity(db, staff.email, "staff", "campaign", "quota_exhausted", campaign_id, status="blocked")
                break

            rec = (
                db.query(CampaignRecipient)
                .filter(CampaignRecipient.campaign_id == campaign_id, CampaignRecipient.status == "queued")
                .order_by(CampaignRecipient.id.asc())
                .first()
            )
            if not rec:
                campaign.status = "completed"
                db.commit()
                log_activity(db, staff.email, "staff", "campaign", "campaign_completed", campaign_id)
                break

            # Double-check suppression before sending
            contact = db.query(Contact).filter(Contact.email == rec.recipient_email).first()
            if contact and contact.is_suppressed:
                rec.status = "skipped"
                rec.error_message = "Suppressed"
                db.commit()
                continue

            log_id = f"log_{uuid.uuid4().hex[:12]}"
            rec.status = "pending"
            db.add(
                SendLog(
                    log_id=log_id,
                    campaign_id=campaign_id,
                    staff_email=staff.email,
                    recipient_email=rec.recipient_email,
                    subject=campaign.subject,
                    status="pending",
                )
            )
            db.commit()

            unsub_token = generate_unsub_token(rec.recipient_email)
            unsub_url = f"{settings.BASE_URL.rstrip('/')}/unsubscribe?token={unsub_token}"
            subj = render_merge_fields(campaign.subject, rec.recipient_name, rec.company_name)
            body_inner = render_merge_fields(campaign.body_html, rec.recipient_name, rec.company_name)
            full_html = build_email_html(body_inner, settings.AGENCY_NAME, settings.AGENCY_POSTAL_ADDRESS, unsub_url)

            send_log = db.query(SendLog).filter(SendLog.log_id == log_id).first()
            try:
                send_via_gmail_smtp(
                    sender_email=staff.email,
                    sender_name=f"{staff.display_name} - {settings.AGENCY_NAME}" if staff.display_name else settings.AGENCY_NAME,
                    app_password=app_password,
                    recipient_email=rec.recipient_email,
                    subject=subj,
                    html_body=full_html,
                    unsub_url=unsub_url,
                    attachment_paths=attachments,
                    reply_to=staff.reply_to,
                )
                rec.status = "sent"
                send_log.status = "sent"
                send_log.completed_at = utcnow()
                campaign.sent_count += 1
                if contact:
                    contact.last_sent_at = utcnow()
                    contact.last_status = "sent"
                    contact.last_staff_email = staff.email
            except Exception as exc:
                rec.status = "failed"
                rec.error_message = str(exc)[:400]
                send_log.status = "failed"
                send_log.error_message = str(exc)[:400]
                send_log.completed_at = utcnow()
                campaign.failed_count += 1

            db.commit()
            time.sleep(settings.SEND_DELAY_SECONDS)
    finally:
        db.close()


@app.post("/api/campaigns/{campaign_id}/start")
def start_campaign(campaign_id: str, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    if not staff.smtp_app_password_enc:
        raise HTTPException(status_code=400, detail="Please save your 16-character Gmail App Password in Profile Settings first.")
    campaign = db.query(Campaign).filter(Campaign.campaign_id == campaign_id).first()
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found.")
    if not campaign.total_count:
        raise HTTPException(status_code=400, detail="This campaign has no one to send to.")
    staff_email, role = staff.email, "admin" if staff.is_admin else "staff"

    with _workers_lock:
        others = db.query(Campaign.campaign_id).filter(
            Campaign.staff_email == staff_email, Campaign.status == "active", Campaign.campaign_id != campaign_id
        )
        if any(_is_sending(other_id) for (other_id,) in others):
            raise HTTPException(status_code=409, detail="Another campaign is still sending. Wait for it to finish, or stop it first.")
        # "active" with no worker means the server restarted mid-send, so it may be picked up again.
        allowed = ("draft", "paused") if _is_sending(campaign_id) else ("draft", "paused", "active")
        _change_status(db, campaign_id, allowed, "active", "This campaign is already sending or has finished.")
        t = threading.Thread(target=_dispatch_after, args=(_workers.get(campaign_id), campaign_id, staff_email), daemon=True)
        _workers[campaign_id] = t
        t.start()
    log_activity(db, staff_email, role, "campaign", "campaign_started", campaign_id)
    return {"ok": True, "status": "active"}


@app.post("/api/campaigns/{campaign_id}/pause")
def pause_campaign(campaign_id: str, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    _change_status(db, campaign_id, ("active",), "paused", "Only a campaign that is sending can be paused.")
    return {"ok": True, "status": "paused"}


@app.post("/api/campaigns/{campaign_id}/stop")
def stop_campaign(campaign_id: str, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    _change_status(db, campaign_id, ("active", "paused"), "stopped", "This campaign is not sending.")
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
def campaign_status(campaign_id: str, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter(Campaign.campaign_id == campaign_id).first()
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found.")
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
        "remainingQuota": get_remaining_quota(db, staff.email),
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
# Admin: Suppression & Activity Log
# ---------------------------------------------------------------------------
@app.get("/api/admin/suppression")
def list_suppression(admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    rows = db.query(Suppression).order_by(Suppression.created_at.desc()).limit(500).all()
    return {
        "rows": [
            {"email": r.email, "status": r.status, "reason": r.reason, "source": r.source}
            for r in rows
        ]
    }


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


@app.get("/api/admin/activity")
def list_activity(admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    rows = db.query(ActivityLog).order_by(ActivityLog.timestamp.desc()).limit(100).all()
    return {
        "rows": [
            {
                "timestamp": r.timestamp.isoformat() if r.timestamp else "",
                "actor_email": r.actor_email,
                "actor_role": r.actor_role,
                "action_category": r.action_category,
                "action": r.action,
                "target_entity_id": r.target_entity_id,
                "status": r.status,
            }
            for r in rows
        ]
    }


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
def unsubscribe_post(request: Request, token: str = Form(...), db: Session = Depends(get_db)):
    res = verify_unsub_token(token)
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
