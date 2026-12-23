"""SQLAlchemy database models & session setup (SQLite or PostgreSQL/Supabase)."""
from datetime import datetime, timezone
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, create_engine
from sqlalchemy.engine import make_url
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
engine = create_engine(settings.DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)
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
    smtp_app_password_enc = Column(Text, default="", nullable=False)
    reply_to = Column(String(255), default="", nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)


class Contact(Base):
    __tablename__ = "contacts"

    email = Column(String(255), primary_key=True, index=True)
    name = Column(String(255), default="", nullable=False)
    company = Column(String(255), default="", nullable=False)
    tags = Column(String(255), default="", nullable=False)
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


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
