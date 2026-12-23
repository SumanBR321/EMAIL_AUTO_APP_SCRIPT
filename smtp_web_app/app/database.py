"""SQLAlchemy database models & session setup (SQLite or PostgreSQL/Supabase)."""
import time
from datetime import datetime, timezone
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.orm import declarative_base, sessionmaker

from app.config import get_settings

settings = get_settings()
if settings.DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False}
elif "sslmode" not in settings.DATABASE_URL:
    connect_args = {"sslmode": "require"}
else:
    connect_args = {}
if make_url(settings.DATABASE_URL).get_dialect().driver == "psycopg":
    # Supabase's transaction pooler (port 6543) does not support prepared statements.
    connect_args["prepare_threshold"] = None
# Room for everyone sending at once. Supabase's free pooler accepts 200 connections.
engine = create_engine(settings.DATABASE_URL, connect_args=connect_args, pool_size=10, max_overflow=20)


@event.listens_for(engine, "checkin")
def _note_when_idle(_connection, record):
    record.info["idle_since"] = time.monotonic()


@event.listens_for(engine, "checkout")
def _check_if_idle(connection, record, _proxy):
    """Test connections that have been idle for a while. Testing every time doubles the wait on a distant database."""
    if time.monotonic() - record.info.get("idle_since", time.monotonic()) > 20:
        try:
            engine.dialect.do_ping(connection)
        except Exception as exc:
            raise DisconnectionError() from exc  # the pool replaces it with a new one


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Staff(Base):
    __tablename__ = "staff"

    email = Column(String(255), primary_key=True, index=True)
    display_name = Column(String(255), nullable=False, default="")
    is_active = Column(Boolean, default=True, nullable=False)
    is_admin = Column(Boolean, default=False, nullable=False)
    password_hash = Column(Text, default="", nullable=False)  # empty until they choose one
    smtp_app_password_enc = Column(Text, default="", nullable=False)  # legacy, moved to sender_accounts
    reply_to = Column(String(255), default="", nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)


class SenderAccount(Base):
    """A Gmail address someone sends from. One person can have several."""

    __tablename__ = "sender_accounts"

    email = Column(String(255), primary_key=True, index=True)
    staff_email = Column(String(255), nullable=False, index=True)
    app_password_enc = Column(Text, default="", nullable=False)
    is_approved = Column(Boolean, default=False, nullable=False)  # an administrator has allowed it
    blocked_by = Column(String(255), default="", nullable=False)  # the administrator who said no, if any
    problem = Column(Text, default="", nullable=False)  # set when Gmail rejects the App Password
    blocked_until = Column(DateTime(timezone=True), nullable=True)  # set when Gmail says it is over its limit
    created_at = Column(DateTime(timezone=True), default=utcnow)


class Contact(Base):
    __tablename__ = "contacts"

    email = Column(String(255), primary_key=True, index=True)
    name = Column(String(255), default="", nullable=False)
    company = Column(String(255), default="", nullable=False)
    tags = Column(String(255), default="", nullable=False)  # names of the uploaded lists it came from
    added_by = Column(String(255), default="", nullable=False)
    is_suppressed = Column(Boolean, default=False, nullable=False, index=True)
    suppression_reason = Column(String(255), default="", nullable=False)
    last_sent_at = Column(DateTime(timezone=True), nullable=True)
    last_status = Column(String(50), default="", nullable=False)
    last_staff_email = Column(String(255), default="", nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Suppression(Base):
    __tablename__ = "suppression"

    email = Column(String(255), primary_key=True, index=True)
    status = Column(String(32), default="active", nullable=False)  # active | lifted
    reason = Column(String(64), default="unsubscribe", nullable=False)
    source = Column(String(64), default="recipient_link", nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    created_by = Column(String(255), default="system", nullable=False)
    lifted_reason = Column(Text, default="", nullable=False)
    lifted_at = Column(DateTime(timezone=True), nullable=True)
    lifted_by = Column(String(255), default="", nullable=False)


class Campaign(Base):
    __tablename__ = "campaigns"

    campaign_id = Column(String(64), primary_key=True, index=True)
    staff_email = Column(String(255), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    subject = Column(String(500), nullable=False)
    body_html = Column(Text, nullable=False)
    attachment_paths_json = Column(Text, default="[]", nullable=False)
    total_count = Column(Integer, default=0, nullable=False)
    sent_count = Column(Integer, default=0, nullable=False)
    failed_count = Column(Integer, default=0, nullable=False)
    status = Column(String(32), default="draft", nullable=False)  # draft|active|paused|completed|stopped
    status_note = Column(Text, default="", nullable=False)  # why it paused by itself
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class CampaignRecipient(Base):
    __tablename__ = "campaign_recipients"

    id = Column(Integer, primary_key=True, autoincrement=True)
    campaign_id = Column(String(64), ForeignKey("campaigns.campaign_id"), nullable=False, index=True)
    recipient_email = Column(String(255), nullable=False, index=True)
    recipient_name = Column(String(255), default="", nullable=False)
    company_name = Column(String(255), default="", nullable=False)
    status = Column(String(32), default="queued", nullable=False)  # queued|pending|sent|failed|skipped
    error_message = Column(Text, default="", nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SendLog(Base):
    __tablename__ = "send_log"

    log_id = Column(String(64), primary_key=True, index=True)
    campaign_id = Column(String(64), nullable=False, index=True)
    staff_email = Column(String(255), nullable=False, index=True)
    sender_email = Column(String(255), default="", nullable=False, index=True)
    recipient_email = Column(String(255), nullable=False, index=True)
    subject = Column(String(500), default="", nullable=False)
    status = Column(String(32), default="pending", nullable=False)  # pending|sent|failed
    error_message = Column(Text, default="", nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, index=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)


class ActivityLog(Base):
    __tablename__ = "activity_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime(timezone=True), default=utcnow, index=True)
    actor_email = Column(String(255), nullable=False)
    actor_role = Column(String(32), default="staff", nullable=False)
    action_category = Column(String(64), nullable=False)
    action = Column(String(64), nullable=False)
    target_entity_id = Column(String(255), default="", nullable=False)
    details_json = Column(Text, default="{}", nullable=False)
    status = Column(String(32), default="success", nullable=False)


def init_db() -> None:
    Base.metadata.create_all(bind=engine)
    _upgrade_existing_database()


def _upgrade_existing_database() -> None:
    """Bring a database made by an earlier version up to date. Only ever adds; safe to run every time."""
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            existing = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name not in existing:
                    kind = column.type.compile(engine.dialect)  # every column added so far is text
                    conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {column.name} {kind} NOT NULL DEFAULT ''"))
        conn.execute(text("UPDATE send_log SET sender_email = staff_email WHERE sender_email = ''"))

        if engine.dialect.name == "postgresql":
            # Supabase publishes tables without row-level security through its public API.
            names = [t.name for t in Base.metadata.sorted_tables]
            unprotected = conn.execute(
                text("SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname = ANY(:n) AND NOT relrowsecurity"),
                {"n": names},
            ).scalars().all()
            for name in unprotected:
                conn.execute(text(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY"))

    db = SessionLocal()
    try:
        for staff in db.query(Staff).filter(Staff.smtp_app_password_enc != "").all():
            if not db.get(SenderAccount, staff.email):
                db.add(SenderAccount(email=staff.email, staff_email=staff.email, app_password_enc=staff.smtp_app_password_enc, is_approved=True))
            staff.smtp_app_password_enc = ""
        db.commit()
    finally:
        db.close()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
