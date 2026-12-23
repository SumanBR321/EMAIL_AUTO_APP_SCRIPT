"""Sign-in, permissions, administrator tools and downloads."""
import csv
import io
import re

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import create_engine, inspect, text

from app import database, main
from app.config import Settings, check_secrets
from app.security import generate_unsub_token, sign_token
from conftest import ADMIN, PASSWORD, connect, make_campaign, token_of, wait_for

PUBLIC = {"/login", "/set-password", "/api/login", "/api/set-password", "/api/logout", "/unsubscribe"}


def all_routes():
    """Every method and path the app answers, found by reading the source so new routes are covered too."""
    found = set()
    for module, prefix in ((main, ""), (main.auth, ""), (main.senders, ""), (main.admin, "/api/admin")):
        source = open(module.__file__, encoding="utf-8").read()
        found |= {(m.upper(), prefix + p) for m, p in re.findall(r'@(?:app|router)\.(get|post)\("([^"]+)"', source)}
    return found


def test_everything_private_needs_a_sign_in(anonymous, add_staff):
    staff = add_staff("ann@company.com")
    routes = all_routes()
    assert len(routes) > 25
    for method, path in routes:
        url = path.replace("{campaign_id}", "x").replace("{name}", "contacts")
        if path == "/":
            assert anonymous.get("/", follow_redirects=False).headers["location"] == "/login"
        elif path not in PUBLIC:
            assert anonymous.request(method, url, json={}, headers={"X-Staff-Email": ADMIN}).status_code == 401, path
        if path.startswith("/api/admin"):
            assert staff.request(method, url, json={}).status_code == 403, path
    for path in ("/docs", "/openapi.json"):
        assert anonymous.get(path).status_code == 404


def test_sign_in_and_lockout(boss, anonymous):
    def sign_in(email, password):
        return TestClient(main.app).post("/api/login", json={"email": email, "password": password}).status_code

    assert sign_in(ADMIN.upper(), PASSWORD) == 200
    assert sign_in("nobody@company.com", PASSWORD) == 401
    assert [sign_in(ADMIN, "wrong") for _ in range(11)] == [401] * 10 + [429]
    assert sign_in(ADMIN, PASSWORD) == 429
    elsewhere = TestClient(main.app, client=("203.0.113.5", 50000))  # a stranger's guesses don't lock out the real person
    assert elsewhere.post("/api/login", json={"email": ADMIN, "password": PASSWORD}).status_code == 200
    cookie = boss.cookies.get(main.auth.COOKIE)
    assert cookie and boss.get("/api/context").status_code == 200
    boss.post("/api/logout")
    assert boss.get("/api/context").status_code == 401


def test_forged_and_reused_tokens_are_refused(boss, db):
    client = TestClient(main.app)
    staff = db.get(main.Staff, ADMIN)
    link = main.auth.make_setup_link(staff)
    for token in (generate_unsub_token(ADMIN), token_of(link), sign_token("session", {"email": ADMIN, "fp": "guess"}, 60), "a.b", "é.é"):
        client.cookies.clear()
        res = client.get("/api/context", headers={"Cookie": f"{main.auth.COOKIE}={token}".encode("utf-8")})
        assert res.status_code == 401
    body = {"token": token_of(link), "password": "a brand new password"}
    assert client.post("/api/set-password", json={**body, "password": "short"}).status_code == 400
    assert client.post("/api/set-password", json=body).status_code == 200
    assert client.post("/api/set-password", json=body).status_code == 400  # works once
    assert boss.get("/api/context").status_code == 401  # the old session ended with the old password


def test_removing_access_signs_out_and_pauses(boss, add_staff, gmail):
    staff = add_staff("ann@company.com")
    connect(staff, "ann@company.com")
    campaign_id = make_campaign(staff, "q", 100)
    staff.post(f"/api/campaigns/{campaign_id}/start")
    assert boss.post("/api/admin/people/update", json={"email": "ann@company.com", "is_active": False}).status_code == 200
    assert staff.get("/api/context").status_code == 401
    assert wait_for(boss, campaign_id, "paused")["note"] == "This person no longer has access."
    assert len(gmail.sent) < 100
    assert boss.post("/api/admin/people/update", json={"email": ADMIN, "is_active": False}).status_code == 400


def test_added_accounts_become_requests_for_the_administrator(boss, add_staff, gmail):
    ann, bob = add_staff("ann@company.com"), add_staff("bob@company.com")
    connect(ann, "extra@gmail.com")
    campaign_id = make_campaign(ann, "w", 1)
    res = ann.post(f"/api/campaigns/{campaign_id}/start")
    assert res.status_code == 400 and "waiting" in res.json()["detail"]
    assert bob.post("/api/senders", json={"email": "extra@gmail.com", "app_password": "a" * 16}).status_code == 409
    connect(ann, "ann@company.com")  # her own sign-in address needs no approval
    connect(bob, "bobs@gmail.com")
    waiting = boss.get("/api/admin/requests").json()["requests"]
    assert [(r["email"], r["staff_email"]) for r in waiting] == [("extra@gmail.com", "ann@company.com"), ("bobs@gmail.com", "bob@company.com")]
    ann.post("/api/senders/remove", json={"email": "ann@company.com"})
    decided = boss.post("/api/admin/senders/decide", json={"emails": [r["email"] for r in waiting], "allow": True})
    assert decided.json()["changed"] == 2 and boss.get("/api/admin/requests").json()["requests"] == []
    ann.post(f"/api/campaigns/{campaign_id}/start")
    wait_for(ann, campaign_id, "completed")
    assert gmail.sent[0][0] == "extra@gmail.com"

    # Once blocked, removing it and adding it back doesn't get around that or ask again.
    boss.post("/api/admin/senders/decide", json={"emails": ["extra@gmail.com"], "allow": False})
    ann.post("/api/senders/remove", json={"email": "extra@gmail.com"})
    assert ann.post("/api/senders", json={"email": "extra@gmail.com", "app_password": "a" * 16}).status_code == 403
    assert boss.get("/api/admin/requests").json()["requests"] == []
    connect(boss, "boss.two@gmail.com")  # administrators' own accounts work straight away
    assert boss.get("/api/context").json()["dailyCapacity"] == 500


def test_people_cannot_touch_each_others_campaigns(boss, add_staff):
    ann, bob = add_staff("ann@company.com"), add_staff("bob@company.com")
    campaign_id = make_campaign(ann, "o", 1)
    assert bob.get(f"/api/campaigns/{campaign_id}/status").status_code == 404
    for action in ("start", "pause", "stop"):
        assert bob.post(f"/api/campaigns/{campaign_id}/{action}").status_code == 404
    assert boss.get(f"/api/campaigns/{campaign_id}/status").status_code == 200


def test_only_uploaded_files_can_be_attached(boss, gmail):
    connect(boss, ADMIN)
    body = {"subject": "Hi", "body_html": "Hi", "contacts": [{"email": "f@to.com"}]}
    for bad in (".env", "../.env", "..\\.env", main.__file__, "x__y/../../.env", "missing__file.pdf"):
        assert boss.post("/api/campaigns/preview", json={**body, "attachments": [bad]}).status_code == 400, bad
    file = boss.post("/api/attachments/upload", files={"files": ("..\\..\\offer.txt", b"hello")}).json()["files"][0]
    campaign_id = make_campaign(boss, "f", 1, attachments=[file["id"]])
    boss.post(f"/api/campaigns/{campaign_id}/start")
    wait_for(boss, campaign_id, "completed")
    attached = list(gmail.sent[0][2].iter_attachments())
    assert [a.get_filename() for a in attached] == ["offer.txt"]


def test_admin_tables_and_downloads(boss, db):
    connect(boss, ADMIN)
    boss.post("/api/contacts/upsert", json=[{"email": "evil@to.com", "name": '=HYPERLINK("http://x")', "company": "Ünï\x07"}])
    campaign_id = make_campaign(boss, "t", 2, body_html="<p>Dear <b>partner</b></p><p>Bye</p>")
    boss.post(f"/api/campaigns/{campaign_id}/start")
    wait_for(boss, campaign_id, "completed")

    for name in main.admin.DATASETS:
        assert boss.get(f"/api/admin/data/{name}", params={"search": "to.com"}).status_code == 200, name
    emails = boss.get("/api/admin/data/emails", params={"search": campaign_id}).json()
    assert len(emails["rows"]) == 2 and emails["rows"][0]["sender_email"] == ADMIN
    detail = boss.get(f"/api/admin/campaigns/{campaign_id}").json()
    assert "<b>partner</b>" in detail["body_html"]

    book = load_workbook(io.BytesIO(boss.get("/api/admin/export/all.xlsx").content))
    assert book.sheetnames == [d.title for d in main.admin.DATASETS.values()]
    campaigns = list(book["Campaigns"].values)
    assert campaigns[1][campaigns[0].index("Email content")] == "Dear partner\nBye"
    contacts = list(csv.DictReader(io.StringIO(boss.get("/api/admin/export/contacts.csv").content.decode("utf-8-sig"))))
    evil = next(c for c in contacts if c["Email"] == "evil@to.com")
    assert evil["Name"].startswith("'=") and evil["Company"] == "Ünï"

    everything = " ".join(str(v) for sheet in book for row in sheet.values for v in row)
    sender, staff = db.get(main.SenderAccount, ADMIN), db.get(main.Staff, ADMIN)
    assert sender.app_password_enc and sender.app_password_enc not in everything and staff.password_hash not in everything


def test_older_database_is_upgraded_in_place(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    new = {"staff": ["password_hash"], "contacts": ["added_by"], "campaigns": ["status_note"], "send_log": ["sender_email"]}
    database.Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE sender_accounts"))
        conn.execute(text("DROP INDEX ix_send_log_sender_email"))
        for table, columns in new.items():
            for column in columns:
                conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
        conn.execute(text("INSERT INTO staff (email, display_name, is_active, is_admin, smtp_app_password_enc, reply_to) VALUES ('old@x.com', 'Old', 1, 1, 'secret', '')"))
        conn.execute(text("INSERT INTO send_log (log_id, campaign_id, staff_email, recipient_email, subject, status, error_message) VALUES ('1', 'c', 'old@x.com', 'r@x.com', '', 'sent', '')"))
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", database.sessionmaker(bind=engine))
    for _ in range(2):  # safe to repeat
        database.init_db()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT sender_email FROM send_log")).scalar() == "old@x.com"
        assert conn.execute(text("SELECT app_password_enc, is_approved FROM sender_accounts")).all() == [("secret", 1)]
        assert conn.execute(text("SELECT password_hash, smtp_app_password_enc FROM staff")).all() == [("", "")]
    assert "status_note" in {c["name"] for c in inspect(engine).get_columns("campaigns")}


def test_example_keys_are_refused_on_a_public_address():
    keys = {"SECRET_KEY": "k" * 32, "ENCRYPTION_KEY": "e" * 32}
    check_secrets(Settings(BASE_URL="https://send.example.com", **keys))
    check_secrets(Settings(BASE_URL="http://localhost:8000", SECRET_KEY="dev-x", ENCRYPTION_KEY="dev-x"))
    with pytest.raises(RuntimeError):
        check_secrets(Settings(BASE_URL="https://send.example.com", **{**keys, "SECRET_KEY": "change-me-to-a-32-char-random-secret"}))
