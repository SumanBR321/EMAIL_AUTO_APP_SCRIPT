"""Sending accounts: each person's Gmail addresses, their 24-hour limits, and which one sends next."""
from datetime import timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import smtp_sender
from app.auth import require_staff
from app.common import clean_email, log_activity, role_of
from app.config import get_settings
from app.database import SendLog, SenderAccount, Staff, get_db, utcnow
from app.security import encrypt_secret

settings = get_settings()
router = APIRouter()


def sent_last_24h(db: Session, emails: List[str]) -> dict:
    rows = (
        db.query(SendLog.sender_email, func.count(SendLog.log_id))
        .filter(
            SendLog.sender_email.in_(emails),
            SendLog.status.in_(["sent", "pending"]),
            SendLog.created_at >= utcnow() - timedelta(hours=24),
        )
        .group_by(SendLog.sender_email)
    )
    return dict(rows.all())


def describe_senders(db: Session, senders: List[SenderAccount]) -> List[dict]:
    """Each account with its remaining sends and one plain status: ready, waiting, blocked, no_password, rejected or limit."""
    used = sent_last_24h(db, [s.email for s in senders]) if senders else {}
    result = []
    for s in senders:
        remaining = max(0, settings.DAILY_LIMIT - used.get(s.email, 0))
        if s.blocked_until and s.blocked_until.replace(tzinfo=timezone.utc) > utcnow():
            remaining = 0
        if s.blocked_by:
            status = "blocked"
        elif not s.is_approved:
            status = "waiting"
        elif not s.app_password_enc:
            status = "no_password"
        elif s.problem:
            status = "rejected"
        elif not remaining:
            status = "limit"
        else:
            status = "ready"
        result.append(
            {
                "email": s.email,
                "staff_email": s.staff_email,
                "is_approved": s.is_approved,
                "has_password": bool(s.app_password_enc),
                "status": status,
                "remaining": remaining if status == "ready" else 0,
            }
        )
    return result


def my_senders(db: Session, staff_email: str) -> List[dict]:
    rows = db.query(SenderAccount).filter(SenderAccount.staff_email == staff_email)
    return describe_senders(db, rows.order_by(SenderAccount.created_at, SenderAccount.email).all())


def remaining_quota(senders: List[dict]) -> int:
    return sum(s["remaining"] for s in senders)


def daily_capacity(senders: List[dict]) -> int:
    return settings.DAILY_LIMIT * sum(s["status"] in ("ready", "limit") for s in senders)


def next_sender(senders: List[dict]) -> Optional[str]:
    """The first account that can still send. The next one takes over when it reaches its limit."""
    return next((s["email"] for s in senders if s["status"] == "ready"), None)


def why_nothing_can_send(senders: List[dict]) -> str:
    statuses = {s["status"] for s in senders}
    if "limit" in statuses:
        return "Your sending accounts have reached their limit for now. Click Resume once 24 hours have passed, or add another account."
    if "rejected" in statuses:
        return "Gmail rejected your App Password. Create a new one, save it in Sending Accounts, then click Resume."
    if "waiting" in statuses:
        return "Your sending accounts are waiting for an administrator to allow them."
    if "blocked" in statuses:
        return "Your administrator has blocked your sending accounts."
    return "Add a Gmail account in Sending Accounts first."


class SenderInput(BaseModel):
    email: str
    app_password: str


class SenderRef(BaseModel):
    email: str


@router.post("/api/senders")
def save_sender(payload: SenderInput, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    email = clean_email(payload.email)
    if not email:
        raise HTTPException(status_code=400, detail="Enter a valid Gmail address.")
    password = "".join(payload.app_password.split())
    if len(password) != 16:
        raise HTTPException(status_code=400, detail=f"An App Password has 16 characters. This one has {len(password)}.")
    sender = db.get(SenderAccount, email)
    if sender and sender.staff_email != staff.email:
        raise HTTPException(status_code=409, detail="This address already belongs to someone else. Ask your administrator.")
    if sender and sender.blocked_by:
        raise HTTPException(status_code=403, detail="Your administrator has blocked this address.")

    checked = True
    session = smtp_sender.GmailSession(email, password)
    try:
        session.connect()
    except smtp_sender.SenderRejected:
        raise HTTPException(status_code=400, detail="Gmail didn't accept this address and App Password. Check that both are from the same Google account.")
    except (smtp_sender.SenderLimitReached, smtp_sender.GmailUnreachable):
        checked = False
    finally:
        session.close()

    if not sender:
        # People can use their own sign-in address straight away. Anything else needs an administrator.
        sender = SenderAccount(email=email, staff_email=staff.email, is_approved=staff.is_admin or email == staff.email)
        db.add(sender)
    sender.app_password_enc = encrypt_secret(password)
    sender.problem = ""
    db.commit()
    log_activity(db, staff.email, role_of(staff), "access", "sending_account_saved", email)
    return {"ok": True, "checked": checked, "senders": my_senders(db, staff.email)}


@router.post("/api/senders/remove")
def remove_sender(payload: SenderRef, staff: Staff = Depends(require_staff), db: Session = Depends(get_db)):
    sender = db.get(SenderAccount, payload.email.strip().lower())
    if not sender or sender.staff_email != staff.email:
        raise HTTPException(status_code=404, detail="Sending account not found.")
    email = sender.email
    if sender.is_approved or sender.blocked_by:
        sender.app_password_enc, sender.problem = "", ""  # the administrator's decision stays
    else:
        db.delete(sender)
    db.commit()
    log_activity(db, staff.email, role_of(staff), "access", "sending_account_disconnected", email)
    return {"ok": True, "senders": my_senders(db, staff.email)}
