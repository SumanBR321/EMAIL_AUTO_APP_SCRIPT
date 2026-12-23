"""Every test runs on a throwaway SQLite database, and nothing ever reaches Gmail."""
import os
import sys
import tempfile
import time
from pathlib import Path

_folder = Path(tempfile.mkdtemp(prefix="cleardispatch-tests-"))
os.environ.update(
    DATABASE_URL=f"sqlite:///{(_folder / 'test.db').as_posix()}",
    UPLOAD_DIR=str(_folder / "uploads"),
    BASE_URL="http://localhost:8000",
    SECRET_KEY="test-secret",
    ENCRYPTION_KEY="test-encryption",
    ADMIN_EMAIL="boss@company.com",
    DAILY_LIMIT="500",
    WINDOW_DAYS="30",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi.testclient import TestClient

from app import database, main, smtp_sender
from app.auth import make_setup_link

PASSWORD = "correct horse battery"
ADMIN = "boss@company.com"


class FakeGmail:
    """Stands in for GmailSession. `behaviour` maps a sender to an exception to raise."""

    sent, behaviour = [], {}

    def __init__(self, email, app_password):
        self.email = email

    def connect(self):
        if self.email in self.behaviour:
            raise self.behaviour[self.email]

    def send(self, msg):
        self.connect()
        time.sleep(0.02)
        self.sent.append((self.email, msg["To"], msg))

    def close(self):
        pass


@pytest.fixture(autouse=True)
def gmail(monkeypatch):
    FakeGmail.sent, FakeGmail.behaviour = [], {}
    monkeypatch.setattr(main, "GmailSession", FakeGmail)
    monkeypatch.setattr(smtp_sender, "GmailSession", FakeGmail)
    monkeypatch.setattr(main.settings, "SEND_DELAY_SECONDS", 0.02)
    return FakeGmail


@pytest.fixture(autouse=True)
def fresh_database():
    assert str(_folder.name) in str(database.engine.url), "Tests must never touch a real database"
    database.Base.metadata.drop_all(database.engine)
    main.auth._failures.clear()
    main._workers.clear()


@pytest.fixture
def anonymous():
    with TestClient(main.app) as client:
        yield client


@pytest.fixture
def db(anonymous):
    with main.SessionLocal() as session:
        yield session


def token_of(link):
    return link.split("token=", 1)[1]


@pytest.fixture
def boss(anonymous, db):
    """Signed in as the administrator."""
    client = TestClient(main.app)
    link = make_setup_link(db.get(main.Staff, ADMIN))
    assert client.post("/api/set-password", json={"token": token_of(link), "password": PASSWORD}).status_code == 200
    return client


@pytest.fixture
def add_staff(boss):
    def add(email):
        link = boss.post("/api/admin/people", json={"email": email, "display_name": email}).json()["setup_link"]
        client = TestClient(main.app)
        assert client.post("/api/set-password", json={"token": token_of(link), "password": PASSWORD}).status_code == 200
        return client

    return add


def connect(client, *emails):
    for email in emails:
        res = client.post("/api/senders", json={"email": email, "app_password": "abcd efgh ijkl mnop"})
        assert res.status_code == 200, res.text


def make_campaign(client, prefix, count, **extra):
    body = {"subject": "Hi", "body_html": "<p>Hi</p>", "contacts": [{"email": f"{prefix}{i}@to.com"} for i in range(count)], **extra}
    res = client.post("/api/campaigns/preview", json=body)
    assert res.status_code == 200, res.text
    return res.json()["campaign_id"]


def wait_for(client, campaign_id, status):
    for _ in range(200):
        data = client.get(f"/api/campaigns/{campaign_id}/status").json()
        if data["status"] == status:
            main._workers[campaign_id].join(5)
            return client.get(f"/api/campaigns/{campaign_id}/status").json()
        time.sleep(0.03)
    raise AssertionError(f"campaign is {data['status']}, never became {status}")
