"""Sends one campaign in the background.

Two things happen side by side: Gmail takes the current email while the database records the
previous one and reserves the next. A recipient is always marked "pending" before their email
goes out, so a crash can never lead to someone being emailed twice.
"""
import json
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Callable, List, Optional

from cryptography.fernet import InvalidToken
from sqlalchemy import and_, delete, select, update
from sqlalchemy.orm import Session

from app import smtp_sender
from app.common import in_cooldown, log_activity, may_be_emailed
from app.config import get_settings
from app.database import Campaign, CampaignRecipient, Contact, SendLog, SenderAccount, SessionLocal, Staff, utcnow
from app.security import decrypt_secret, generate_unsub_token
from app.senders import my_senders, next_sender, why_nothing_can_send
from app.smtp_sender import (
    GmailUnreachable,
    SenderLimitReached,
    SenderRejected,
    build_email_html,
    build_message,
    render_merge_fields,
)

settings = get_settings()


@dataclass
class Job:
    """One reserved recipient, ready to send."""

    recipient_id: int
    email: str
    log_id: str
    sender_email: str
    password_enc: str
    message: EmailMessage
    contact_before: dict  # restored if the email doesn't go out


@dataclass
class Ending:
    """Why the campaign can't continue."""

    status: str
    action: str
    note: str = ""


def finish(db: Session, campaign_id: str, staff_email: str, ending: Ending) -> None:
    """End this run, unless the person has paused or stopped the campaign in the meantime."""
    changed = db.execute(
        update(Campaign)
        .where(Campaign.campaign_id == campaign_id, Campaign.status == "active")
        .values(status=ending.status, status_note=ending.note)
    ).rowcount
    db.commit()
    if changed:
        details, status = ({"note": ending.note}, "blocked") if ending.note else (None, "success")
        log_activity(db, staff_email, "staff", "campaign", ending.action, campaign_id, details, status)


class Dispatcher:
    def __init__(self, db: Session, campaign: Campaign, staff: Staff, attachments: List[Path]):
        self.db, self.campaign_id, self.staff_email = db, campaign.campaign_id, staff.email
        self.subject, self.body = campaign.subject, campaign.body_html
        self.sender_name = f"{staff.display_name} - {settings.AGENCY_NAME}" if staff.display_name else settings.AGENCY_NAME
        self.reply_to, self.attachments = staff.reply_to, attachments
        self.sender, self.sender_left = None, 0
        self.unsaved = []  # (job, status, error) for emails whose outcome isn't in the database yet
        self.connections = {}  # sender email -> (password_enc, GmailSession), used only by the sending thread
        self.ending: Optional[Ending] = None

    # ----- choosing the account -----
    def choose_sender(self) -> None:
        accounts = my_senders(self.db, self.staff_email)
        self.sender = next_sender(accounts)
        self.sender_left = next((a["remaining"] for a in accounts if a["email"] == self.sender), 0)
        if not self.sender:
            self.ending = Ending("paused", "no_account_available", why_nothing_can_send(accounts))

    # ----- database side -----
    def _save(self, reserve: Optional[dict] = None) -> None:
        """Record finished emails, and optionally reserve the next recipient, in as few statements as possible."""
        now, sent = utcnow(), [job.email for job, status, _ in self.unsaved if status == "sent"]
        rows = [{"id": job.recipient_id, "status": status, "error_message": error, "updated_at": now} for job, status, error in self.unsaved]
        if reserve:
            rows.append({**reserve, "updated_at": now})
        if rows:
            self.db.execute(update(CampaignRecipient), rows)
        if self.unsaved:
            self.db.execute(
                update(SendLog),
                [{"log_id": job.log_id, "status": status, "error_message": error, "completed_at": now} for job, status, error in self.unsaved],
            )
            self.db.execute(
                update(Campaign)
                .where(Campaign.campaign_id == self.campaign_id)
                .values(sent_count=Campaign.sent_count + len(sent), failed_count=Campaign.failed_count + len(self.unsaved) - len(sent))
            )
        if sent:
            self.db.execute(
                update(Contact)
                .where(Contact.email.in_(sent))
                .values(last_sent_at=now, last_status="sent", last_staff_email=self.staff_email)
            )
        self._release(*[job for job, status, _ in self.unsaved if status != "sent"])
        self.unsaved = []

    def _claim(self, email: str) -> bool:
        """Mark this contact as being emailed, unless a colleague's campaign got there first.

        The database lets only one campaign win. Saved on its own, so two campaigns never wait on each other.
        """
        claimed = self.db.execute(
            update(Contact)
            .where(Contact.email == email, may_be_emailed())
            .values(last_sent_at=utcnow(), last_status="pending", last_staff_email=self.staff_email)
            .execution_options(synchronize_session=False)
        ).rowcount
        self.db.commit()
        return bool(claimed)

    def _release(self, *jobs: Job) -> None:
        for job in jobs:
            self.db.execute(update(Contact).where(Contact.email == job.email, Contact.last_status == "pending").values(**job.contact_before))

    def _next_row(self):
        """The next queued recipient with everything that may have changed since the last one, in a single query."""
        return self.db.execute(
            select(
                Campaign.status,
                Staff.is_active,
                CampaignRecipient.id,
                CampaignRecipient.recipient_email,
                CampaignRecipient.recipient_name,
                CampaignRecipient.company_name,
                Contact.is_suppressed,
                Contact.last_sent_at,
                Contact.last_status,
                Contact.last_staff_email,
                SenderAccount.is_approved,
                SenderAccount.blocked_by,
                SenderAccount.app_password_enc,
            )
            .select_from(Campaign)
            .join(Staff, Staff.email == Campaign.staff_email)
            .outerjoin(CampaignRecipient, and_(CampaignRecipient.campaign_id == Campaign.campaign_id, CampaignRecipient.status == "queued"))
            .outerjoin(Contact, Contact.email == CampaignRecipient.recipient_email)
            .outerjoin(SenderAccount, SenderAccount.email == self.sender)
            .where(Campaign.campaign_id == self.campaign_id)
            .order_by(CampaignRecipient.id)
            .limit(1)
        ).one()

    def reserve_next(self) -> Optional[Job]:
        """Save what has finished and reserve the next recipient. None when there is nothing more to send."""
        while True:
            row = self._next_row()
            if row.status != "active":
                break
            if not row.is_active:
                self.ending = Ending("paused", "access_removed", "This person no longer has access.")
                break
            if row.id is None:
                self.ending = Ending("completed", "campaign_completed")
                break

            # Things may have changed since the preview: an unsubscribe, or a colleague emailing the same person.
            skip = "Unsubscribed" if row.is_suppressed else "Emailed recently" if in_cooldown(row) else ""
            if skip:
                self._skip(row, "skipped", skip)
                continue

            usable = row.is_approved and not row.blocked_by and row.app_password_enc
            if not usable or self.sender_left <= 0:
                self.choose_sender()
                if self.ending:
                    break
                continue

            try:
                message = self._write_email(row)
            except OSError:
                raise  # an attachment can't be read, which isn't about this recipient
            except Exception as exc:
                self._skip(row, "failed", f"This email couldn't be written: {exc}"[:400])
                continue
            if not self._claim(row.recipient_email):
                self._skip(row, "skipped", "Emailed recently")
                continue

            before = {"last_sent_at": row.last_sent_at, "last_status": row.last_status, "last_staff_email": row.last_staff_email}
            job = Job(row.id, row.recipient_email, f"log_{uuid.uuid4().hex[:16]}", self.sender, row.app_password_enc, message, before)
            self._save({"id": row.id, "status": "pending", "error_message": ""})
            self.db.add(
                SendLog(
                    log_id=job.log_id,
                    campaign_id=self.campaign_id,
                    staff_email=self.staff_email,
                    sender_email=job.sender_email,
                    recipient_email=job.email,
                    subject=self.subject,
                    status="pending",
                )
            )
            self.db.commit()
            self.sender_left -= 1
            return job
        self.db.commit()
        return None

    def _skip(self, row, status: str, reason: str) -> None:
        """Record that this recipient gets no email from this campaign."""
        self._save({"id": row.id, "status": status, "error_message": reason})
        if status == "failed":
            self.db.execute(update(Campaign).where(Campaign.campaign_id == self.campaign_id).values(failed_count=Campaign.failed_count + 1))
        self.db.commit()

    def put_back(self, *jobs: Job) -> None:
        """Return recipients whose email never went out to the queue."""
        self.db.execute(update(CampaignRecipient).where(CampaignRecipient.id.in_([j.recipient_id for j in jobs])).values(status="queued"))
        self.db.execute(delete(SendLog).where(SendLog.log_id.in_([j.log_id for j in jobs])))
        self._release(*jobs)
        self.db.commit()

    # ----- Gmail side -----
    def _write_email(self, row) -> EmailMessage:
        unsub_url = f"{settings.BASE_URL.rstrip('/')}/unsubscribe?token={generate_unsub_token(row.recipient_email)}"
        body = render_merge_fields(self.body, row.recipient_name, row.company_name)
        return build_message(
            sender_email=self.sender,
            sender_name=self.sender_name,
            recipient_email=row.recipient_email,
            subject=render_merge_fields(self.subject, row.recipient_name, row.company_name, as_html=False),
            html_body=build_email_html(body, settings.AGENCY_NAME, settings.AGENCY_POSTAL_ADDRESS),
            unsub_url=unsub_url,
            attachments=self.attachments,
            reply_to=self.reply_to,
        )

    def _send(self, job: Job) -> None:
        password_enc, connection = self.connections.get(job.sender_email, (None, None))
        if password_enc != job.password_enc:
            try:
                password = decrypt_secret(job.password_enc)
            except InvalidToken as exc:  # ENCRYPTION_KEY has changed since it was saved
                raise SenderRejected("The saved App Password can't be read any more.") from exc
            connection = smtp_sender.GmailSession(job.sender_email, password)
            self.connections[job.sender_email] = (job.password_enc, connection)
        connection.send(job.message)

    def _account_problem(self, exc: Exception, *unsent: Job) -> None:
        """Gmail wouldn't take the email, so nobody in `unsent` got one. Work out how to carry on."""
        self.put_back(*unsent)
        self.ending = None
        if isinstance(exc, GmailUnreachable):
            self.ending = Ending("paused", "gmail_unreachable", "The server couldn't reach Gmail. Click Resume to try again.")
            return
        sender = unsent[0].sender_email
        if isinstance(exc, SenderRejected):
            change = {"problem": "Gmail rejected the App Password"}
        else:
            change = {"blocked_until": utcnow() + timedelta(hours=exc.hours)}
        self.db.execute(update(SenderAccount).where(SenderAccount.email == sender).values(**change))
        self.db.commit()
        log_activity(self.db, self.staff_email, "staff", "campaign", "sending_account_skipped", sender, {"reason": str(exc)[:300]}, "blocked")
        self.choose_sender()

    def run(self) -> None:
        self.choose_sender()
        sending: Optional[Future] = None
        current: Optional[Job] = None
        started = 0.0
        with ThreadPoolExecutor(max_workers=1) as gmail:
            try:
                while True:
                    upcoming = None if self.ending else self.reserve_next()
                    if sending:
                        try:
                            sending.result()
                            self.unsaved.append((current, "sent", ""))
                        except (SenderRejected, SenderLimitReached, GmailUnreachable) as exc:
                            sending = None
                            self._account_problem(exc, *[job for job in (current, upcoming) if job])
                            continue
                        except Exception as exc:
                            self.unsaved.append((current, "failed", str(exc)[:400]))
                        sending = None
                    if not upcoming:
                        break
                    # A minimum gap between emails, not an extra wait on top of the time each one takes.
                    time.sleep(max(0.0, started + settings.SEND_DELAY_SECONDS - time.monotonic()))
                    started, current = time.monotonic(), upcoming
                    sending = gmail.submit(self._send, current)
            finally:
                if sending:  # something unexpected happened here while an email was on its way
                    self.unsaved.append((current, "failed", str(sending.exception())[:400]) if sending.exception() else (current, "sent", ""))
                    self.db.rollback()
                self._save()
                self.db.commit()
                for _, connection in self.connections.values():
                    gmail.submit(connection.close)
        if self.ending:
            finish(self.db, self.campaign_id, self.staff_email, self.ending)


def run_campaign(campaign_id: str, staff_email: str, find_attachment: Callable) -> None:
    with SessionLocal(expire_on_commit=False) as db:
        staff, campaign = db.get(Staff, staff_email), db.get(Campaign, campaign_id)
        if not staff or not campaign:
            return
        attachments = [find_attachment(p) for p in json.loads(campaign.attachment_paths_json or "[]")]
        if None in attachments:
            note = "An attachment is no longer on the server. Stop this campaign and create it again."
            finish(db, campaign_id, staff_email, Ending("paused", "attachment_missing", note))
            return
        Dispatcher(db, campaign, staff, attachments).run()
