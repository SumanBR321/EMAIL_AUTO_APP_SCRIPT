"""Tests for smtp_web_app (500/day quota, saved contacts, attachments, HTML unsubscribe, encryption)."""
import os
import sys
import time
from pathlib import Path

os.environ["DATABASE_URL"] = "sqlite:///./test_smtp_web_app.db"
Path("test_smtp_web_app.db").unlink(missing_ok=True)  # start clean on every run
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi.testclient import TestClient
from app import main
from app.main import app
from app.security import decrypt_secret, encrypt_secret, generate_unsub_token, verify_unsub_token
from app.smtp_sender import build_email_html


def test_encryption_and_unsub_tokens():
    enc = encrypt_secret("abcd efgh ijkl mnop")
    assert enc != "abcd efgh ijkl mnop"
    assert decrypt_secret(enc) == "abcd efgh ijkl mnop"

    tok = generate_unsub_token("Vendor@Example.com")
    res = verify_unsub_token(tok)
    assert res["valid"] is True
    assert res["email"] == "vendor@example.com"


def test_html_builder_contains_unsub_button():
    html_out = build_email_html("<p>Hello</p>", "Suman Tech", "100 Main St", "https://example.com/unsub?token=abc")
    assert "Unsubscribe" in html_out
    assert "https://example.com/unsub?token=abc" in html_out
    assert "#B8441D" in html_out


def test_compose_page_keeps_merge_fields():
    with TestClient(app) as client:
        page = client.get("/").text
    assert page.startswith("<!DOCTYPE html>")
    assert "Hello {{name}}," in page
    assert "Partnership update with {{company}}" in page
    for token in ("{{name}}", "{{company}}"):
        assert f"insertSubjectToken('{token}')" in page
        assert f"insertBodyToken('{token}')" in page


def test_api_flow_contacts_preview_and_unsubscribe():
    with TestClient(app) as client:
        ctx = client.get("/api/context").json()
        assert ctx["dailyLimit"] == 500
        assert ctx["remainingQuota"] == 500

        # Save contacts
        r1 = client.post("/api/contacts/upsert", json=[
            {"email": "a@vendor.com", "name": "Alice", "company": "Acme"},
            {"email": "b@vendor.com", "name": "Bob", "company": "Beta"},
        ])
        assert r1.status_code == 200
        assert r1.json()["added"] == 2

        # List saved contacts
        r2 = client.get("/api/contacts?eligible_only=true")
        assert len(r2.json()["contacts"]) == 2

        # Preview campaign
        r3 = client.post("/api/campaigns/preview", json={
            "name": "Test Camp",
            "subject": "Hi {{name}}",
            "body_html": "<p>Hello <b>{{company}}</b></p>",
            "contacts": [{"email": "a@vendor.com", "name": "Alice", "company": "Acme"}],
        })
        assert r3.status_code == 200
        assert r3.json()["sendable"] == 1

        # Two-step unsubscribe suppresses contact
        tok = generate_unsub_token("a@vendor.com")
        g = client.get(f"/unsubscribe?token={tok}")
        assert g.status_code == 200
        assert "Confirm Unsubscribe" in g.text

        p = client.post("/unsubscribe", data={"token": tok})
        assert p.status_code == 200
        assert "Unsubscribed" in p.text

        r4 = client.get("/api/contacts?eligible_only=true")
        emails = [c["email"] for c in r4.json()["contacts"]]
        assert "a@vendor.com" not in emails
        assert "b@vendor.com" in emails


def test_bulk_save_search_and_eligible_filter():
    with TestClient(app) as client:
        saved = client.post("/api/contacts/upsert", json=[
            {"email": "Search_One@bulk.com", "name": "Zed"},
            {"email": "search_one@bulk.com", "company": "100% Foods"},  # same person twice in one file
            {"email": "searchXone@bulk.com", "name": "Other"},
            {"email": "not-an-email"},
        ]).json()
        assert (saved["added"], saved["updated"], saved["invalid"]) == (2, 0, 1)

        def search(term, eligible=False):
            res = client.get("/api/contacts", params={"search": term, "eligible_only": eligible}).json()
            return {c["email"] for c in res["contacts"]}

        assert search("SEARCH_ONE") == {"search_one@bulk.com"}  # "_" is a letter here, not a wildcard
        assert search("100%") == {"search_one@bulk.com"}
        assert search("zed") == {"search_one@bulk.com"}

        db = main.SessionLocal()
        contact = db.get(main.Contact, "search_one@bulk.com")
        contact.last_sent_at, contact.last_status = main.utcnow(), "sent"
        db.commit()
        assert search("@bulk.com", eligible=True) == {"searchxone@bulk.com"}
        contact.last_sent_at = main.utcnow() - main.timedelta(days=main.settings.WINDOW_DAYS + 1)
        db.commit()
        db.close()
        assert len(search("@bulk.com", eligible=True)) == 2


@pytest.fixture
def sending(monkeypatch):
    """A client whose emails are recorded instead of sent."""
    sent = []

    def fake_send(**kwargs):
        time.sleep(0.05)
        sent.append(kwargs["recipient_email"])

    monkeypatch.setattr(main, "send_via_gmail_smtp", fake_send)
    monkeypatch.setattr(main.settings, "SEND_DELAY_SECONDS", 0.05)
    with TestClient(app) as client:
        client.post("/api/profile", json={"app_password": "a" * 16})
        yield client, sent


def make_campaign(client, prefix, count):
    contacts = [{"email": f"{prefix}{i}@send.com"} for i in range(count)]
    body = {"subject": "Hi", "body_html": "<p>Hi</p>", "contacts": contacts}
    return client.post("/api/campaigns/preview", json=body).json()["campaign_id"]


def wait_for(client, campaign_id, status):
    for _ in range(100):
        if client.get(f"/api/campaigns/{campaign_id}/status").json()["status"] == status:
            return
        time.sleep(0.05)
    raise AssertionError(f"campaign never became {status}")


def test_repeated_start_and_quick_resume_never_send_twice(sending):
    client, sent = sending
    first, second = make_campaign(client, "a", 6), make_campaign(client, "b", 1)
    url = f"/api/campaigns/{first}"
    assert client.post(f"{url}/pause").status_code == 409  # not sending yet
    assert client.post(f"{url}/start").status_code == 200
    assert client.post(f"{url}/start").status_code == 409
    assert client.post(f"/api/campaigns/{second}/start").status_code == 409  # one at a time
    assert client.get("/api/campaigns/current").json()["campaign_id"] == first
    for _ in range(3):
        assert client.post(f"{url}/pause").status_code == 200
        assert client.post(f"{url}/start").status_code == 200
    wait_for(client, first, "completed")
    main._workers[first].join(5)
    assert sorted(sent) == [f"a{i}@send.com" for i in range(6)]
    assert client.post(f"{url}/start").status_code == 409
    assert client.post(f"{url}/stop").status_code == 409
    assert client.get("/api/campaigns/current").json()["campaign_id"] is None


def test_campaign_left_active_by_a_restart_can_be_resumed(sending):
    client, sent = sending
    campaign_id = make_campaign(client, "r", 2)
    db = main.SessionLocal()
    db.get(main.Campaign, campaign_id).status = "active"
    db.commit()
    db.close()
    assert client.get(f"/api/campaigns/{campaign_id}/status").json()["interrupted"] is True
    assert client.post(f"/api/campaigns/{campaign_id}/start").status_code == 200
    wait_for(client, campaign_id, "completed")
    assert sorted(sent) == ["r0@send.com", "r1@send.com"]


def test_empty_campaign_cannot_be_started(sending):
    client, _ = sending
    campaign_id = make_campaign(client, "none", 0)
    assert client.post(f"/api/campaigns/{campaign_id}/start").status_code == 400
