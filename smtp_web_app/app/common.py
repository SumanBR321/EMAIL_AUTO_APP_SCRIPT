"""Small helpers shared by the route modules."""
import json
import re
from datetime import timedelta, timezone
from html.parser import HTMLParser

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import ActivityLog, Contact, Staff, utcnow

# Brackets, colons and the like are legal in theory, but break the email's headers.
_PART = r"[^\s@,;:<>()\[\]\\\"\x00-\x1f.]+"
EMAIL_REGEX = re.compile(rf"{_PART}(\.{_PART})*@({_PART}\.)+{_PART}")


def clean_email(value: str) -> str:
    """Normalised address, or an empty string if it is not a valid one."""
    email = (value or "").strip().lower()
    return email if len(email) <= 255 and EMAIL_REGEX.fullmatch(email) else ""


def role_of(staff: Staff) -> str:
    return "admin" if staff.is_admin else "staff"


def _cooldown_start():
    return utcnow() - timedelta(days=get_settings().WINDOW_DAYS)


def in_cooldown(contact) -> bool:
    if not contact.last_sent_at or contact.last_status not in ("sent", "pending"):
        return False
    return contact.last_sent_at.replace(tzinfo=timezone.utc) > _cooldown_start()


def may_be_emailed():
    """The same rule as a database filter: not unsubscribed, and not emailed recently."""
    return Contact.is_suppressed.is_(False) & or_(
        Contact.last_sent_at.is_(None),
        Contact.last_sent_at <= _cooldown_start(),
        Contact.last_status.not_in(("sent", "pending")),
    )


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


class _TextExtractor(HTMLParser):
    BLOCKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "ul", "ol", "table"}

    def __init__(self):
        super().__init__()
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.hidden += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(value: str) -> str:
    parser = _TextExtractor()
    parser.feed(value or "")
    parser.close()
    lines = (line.strip() for line in "".join(parser.parts).split("\n"))
    return "\n".join(line for line in lines if line)
