"""Administrator pages: who has access, everything stored, and downloads."""
import csv
import io
import json
import os
import tempfile
from datetime import timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from openpyxl.cell import WriteOnlyCell
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.auth import make_setup_link, require_admin
from app.common import clean_email, html_to_text, log_activity
from app.database import (
    ActivityLog,
    Campaign,
    CampaignRecipient,
    Contact,
    SendLog,
    SenderAccount,
    SessionLocal,
    Staff,
    Suppression,
    get_db,
    utcnow,
)
from app.senders import describe_senders

router = APIRouter(prefix="/api/admin")
PAGE_SIZE = 100


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------
class PersonInput(BaseModel):
    email: str
    display_name: str = ""
    is_admin: bool = False


class PersonUpdate(BaseModel):
    email: str
    is_active: bool | None = None
    is_admin: bool | None = None


class EmailRef(BaseModel):
    email: str


class SenderGrant(BaseModel):
    email: str
    staff_email: str


class SenderUpdate(BaseModel):
    email: str
    is_approved: bool


def _find(db: Session, model, email: str, what: str):
    row = db.get(model, email.strip().lower())
    if not row:
        raise HTTPException(status_code=404, detail=f"{what} not found.")
    return row


@router.get("/access")
def list_access(admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    senders = describe_senders(db, db.query(SenderAccount).order_by(SenderAccount.created_at, SenderAccount.email).all())
    return {
        "people": [
            {
                "email": p.email,
                "display_name": p.display_name,
                "is_admin": p.is_admin,
                "is_active": p.is_active,
                "has_signed_up": bool(p.password_hash),
                "is_you": p.email == admin.email,
                "senders": [s for s in senders if s["staff_email"] == p.email],
            }
            for p in db.query(Staff).order_by(Staff.is_active.desc(), Staff.created_at, Staff.email)
        ]
    }


@router.post("/people")
def add_person(payload: PersonInput, admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    email = clean_email(payload.email)
    if not email:
        raise HTTPException(status_code=400, detail="Enter a valid email address.")
    if db.get(Staff, email):
        raise HTTPException(status_code=409, detail="This person is already on the list.")
    person = Staff(email=email, display_name=payload.display_name.strip()[:255] or email.split("@")[0], is_admin=payload.is_admin)
    db.add(person)
    if not db.get(SenderAccount, email):
        db.add(SenderAccount(email=email, staff_email=email, is_approved=True))
    db.commit()
    log_activity(db, admin.email, "admin", "access", "person_added", email, {"is_admin": payload.is_admin})
    return {"ok": True, "email": email, "setup_link": make_setup_link(person)}


@router.post("/people/update")
def update_person(payload: PersonUpdate, admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    person = _find(db, Staff, payload.email, "Person")
    if person.email == admin.email:
        raise HTTPException(status_code=400, detail="You can't change your own access. Ask another administrator.")
    for field, on, off in (("is_active", "access_given", "access_removed"), ("is_admin", "made_admin", "admin_removed")):
        value = getattr(payload, field)
        if value is not None and value != getattr(person, field):
            setattr(person, field, value)
            db.commit()
            log_activity(db, admin.email, "admin", "access", on if value else off, person.email)
    return {"ok": True}


@router.post("/people/setup-link")
def new_setup_link(payload: EmailRef, admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    person = _find(db, Staff, payload.email, "Person")
    if not person.is_active:
        raise HTTPException(status_code=400, detail="Give this person access first.")
    log_activity(db, admin.email, "admin", "access", "setup_link_created", person.email)
    return {"ok": True, "email": person.email, "setup_link": make_setup_link(person)}


@router.post("/senders")
def allow_sender(payload: SenderGrant, admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    email = clean_email(payload.email)
    if not email:
        raise HTTPException(status_code=400, detail="Enter a valid Gmail address.")
    person = _find(db, Staff, payload.staff_email, "Person")
    sender = db.get(SenderAccount, email)
    if sender and sender.staff_email != person.email:
        raise HTTPException(status_code=409, detail=f"This address already belongs to {sender.staff_email}.")
    if not sender:
        sender = SenderAccount(email=email, staff_email=person.email)
        db.add(sender)
    sender.is_approved = True
    db.commit()
    log_activity(db, admin.email, "admin", "access", "sending_account_allowed", email, {"person": person.email})
    return {"ok": True}


@router.post("/senders/update")
def update_sender(payload: SenderUpdate, admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    sender = _find(db, SenderAccount, payload.email, "Sending account")
    sender.is_approved = payload.is_approved
    db.commit()
    log_activity(db, admin.email, "admin", "access", "sending_account_allowed" if payload.is_approved else "sending_account_blocked", sender.email)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Records: one definition drives the on-screen tables, the CSV files and the workbook
# ---------------------------------------------------------------------------
class Dataset:
    def __init__(self, title, model, columns, search, newest, download_only=()):
        self.title, self.model, self.columns = title, model, columns
        self.search, self.newest, self.download_only = search, newest, download_only

    def query(self, db: Session):
        keys = [c.key for c in self.model.__table__.primary_key]
        return db.query(self.model).order_by(getattr(self.model, self.newest).desc(), *(getattr(self.model, k) for k in keys))


# Passwords and keys are deliberately not listed anywhere here.
DATASETS = {
    "campaigns": Dataset(
        "Campaigns", Campaign,
        [("campaign_id", "Campaign ID"), ("created_at", "Created"), ("staff_email", "Created by"), ("name", "Campaign"), ("subject", "Subject"),
         ("body_html", "Email content"), ("status", "Status"), ("total_count", "Recipients"), ("sent_count", "Sent"), ("failed_count", "Failed"), ("status_note", "Note")],
        ["campaign_id", "staff_email", "name", "subject", "status"], "created_at", download_only=("body_html", "status_note"),
    ),
    "emails": Dataset(
        "Emails Sent", SendLog,
        [("created_at", "Time"), ("recipient_email", "Recipient"), ("sender_email", "Sent from"), ("staff_email", "Sent by"), ("subject", "Subject"),
         ("status", "Status"), ("error_message", "Error"), ("campaign_id", "Campaign ID"), ("log_id", "Email ID")],
        ["recipient_email", "sender_email", "staff_email", "subject", "status", "campaign_id", "log_id"], "created_at",
    ),
    "contacts": Dataset(
        "Contacts", Contact,
        [("email", "Email"), ("name", "Name"), ("company", "Company"), ("tags", "List"), ("added_by", "Added by"), ("created_at", "Added"),
         ("is_suppressed", "Unsubscribed"), ("last_sent_at", "Last emailed"), ("last_staff_email", "Last emailed by")],
        ["email", "name", "company", "tags", "added_by"], "created_at",
    ),
    "recipients": Dataset(
        "Campaign Recipients", CampaignRecipient,
        [("campaign_id", "Campaign ID"), ("recipient_email", "Recipient"), ("recipient_name", "Name"), ("company_name", "Company"),
         ("status", "Status"), ("error_message", "Note"), ("updated_at", "Updated")],
        ["campaign_id", "recipient_email", "status"], "id",
    ),
    "suppression": Dataset(
        "Suppression", Suppression,
        [("email", "Email"), ("status", "Status"), ("reason", "Reason"), ("source", "Source"), ("created_at", "Added"),
         ("lifted_at", "Lifted"), ("lifted_by", "Lifted by"), ("lifted_reason", "Why it was lifted")],
        ["email", "status", "reason", "source"], "created_at",
    ),
    "activity": Dataset(
        "Activity", ActivityLog,
        [("timestamp", "Time"), ("actor_email", "Who"), ("actor_role", "Role"), ("action_category", "Category"), ("action", "Action"),
         ("target_entity_id", "Target"), ("details_json", "Details"), ("status", "Status")],
        ["actor_email", "action_category", "action", "target_entity_id"], "timestamp",
    ),
    "people": Dataset(
        "People", Staff,
        [("email", "Email"), ("display_name", "Name"), ("is_active", "Has access"), ("is_admin", "Administrator"), ("reply_to", "Reply-to"), ("created_at", "Added")],
        ["email", "display_name"], "created_at",
    ),
    "senders": Dataset(
        "Sending Accounts", SenderAccount,
        [("email", "Email"), ("staff_email", "Used by"), ("is_approved", "Allowed"), ("problem", "Problem"), ("created_at", "Added")],
        ["email", "staff_email"], "created_at",
    ),
}


def _dataset(name: str) -> Dataset:
    if name not in DATASETS:
        raise HTTPException(status_code=404, detail="Unknown table.")
    return DATASETS[name]


@router.get("/data/{name}")
def list_data(name: str, search: str = "", page: int = 0, admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    data = _dataset(name)
    query = data.query(db)
    if search.strip():
        query = query.filter(or_(*(getattr(data.model, c).icontains(search.strip(), autoescape=True) for c in data.search)))
    rows = query.offset(max(0, page) * PAGE_SIZE).limit(PAGE_SIZE + 1).all()
    columns = [(key, label) for key, label in data.columns if key not in data.download_only]

    def shown(value):
        # SQLite drops the time zone; everything is stored in UTC.
        return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat() if hasattr(value, "isoformat") else value

    return {
        "columns": [{"key": key, "label": label} for key, label in columns],
        "rows": [{key: shown(getattr(row, key)) for key, _ in columns} for row in rows[:PAGE_SIZE]],
        "has_more": len(rows) > PAGE_SIZE,
    }


@router.get("/campaigns/{campaign_id}")
def campaign_detail(campaign_id: str, admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    campaign = db.get(Campaign, campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found.")
    return {
        "campaign_id": campaign.campaign_id,
        "name": campaign.name,
        "subject": campaign.subject,
        "body_html": campaign.body_html,
        "staff_email": campaign.staff_email,
        "status": campaign.status,
        "status_note": campaign.status_note,
        "total_count": campaign.total_count,
        "sent_count": campaign.sent_count,
        "failed_count": campaign.failed_count,
        "attachments": [Path(p).name.split("__", 1)[-1] for p in json.loads(campaign.attachment_paths_json or "[]")],
    }


# ---------------------------------------------------------------------------
# Downloads
# ---------------------------------------------------------------------------
def _export_value(key: str, value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int):
        return value
    if hasattr(value, "strftime"):
        value = value.astimezone(timezone.utc) if value.tzinfo else value
        return value.strftime("%Y-%m-%d %H:%M:%S")
    value = ILLEGAL_CHARACTERS_RE.sub("", html_to_text(value) if key == "body_html" else str(value))[:32000]
    # Stop spreadsheets from running text as a formula.
    return "'" + value if value.startswith(("=", "+", "-", "@", "\t", "\r")) else value


def _labels(data: Dataset):
    dates = {c.key for c in data.model.__table__.columns if c.type.python_type.__name__ == "datetime"}
    return [f"{label} (UTC)" if key in dates else label for key, label in data.columns]


def _export_rows(db: Session, data: Dataset):
    for row in data.query(db).yield_per(1000):
        yield [_export_value(key, getattr(row, key)) for key, _ in data.columns]


@router.get("/export/all.xlsx")
def export_workbook(admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    book = Workbook(write_only=True)
    for data in DATASETS.values():
        sheet = book.create_sheet(data.title)
        sheet.freeze_panes = "A2"
        for i in range(len(data.columns)):
            sheet.column_dimensions[chr(65 + i)].width = 26
        header = [WriteOnlyCell(sheet, value=label) for label in _labels(data)]
        for cell in header:
            cell.font = Font(bold=True)
        sheet.append(header)
        for number, row in enumerate(_export_rows(db, data), start=2):
            if number > 1_048_576:  # the most rows Excel can hold
                break
            sheet.append(row)
    handle, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(handle)
    book.save(path)
    log_activity(db, admin.email, "admin", "admin", "everything_downloaded")
    return FileResponse(path, filename=f"cleardispatch-{utcnow():%Y-%m-%d}.xlsx", background=BackgroundTask(os.unlink, path))


@router.get("/export/{name}.csv")
def export_csv(name: str, admin: Staff = Depends(require_admin), db: Session = Depends(get_db)):
    data = _dataset(name)
    log_activity(db, admin.email, "admin", "admin", "table_downloaded", name)

    def lines():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        yield "\ufeff"  # so Excel reads accents correctly
        with SessionLocal() as session:
            writer.writerow(_labels(data))
            for row in _export_rows(session, data):
                writer.writerow(row)
                if buffer.tell() > 64_000:
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate()
        yield buffer.getvalue()

    filename = f"cleardispatch-{name}-{utcnow():%Y-%m-%d}.csv"
    return StreamingResponse(lines(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{filename}"'})
