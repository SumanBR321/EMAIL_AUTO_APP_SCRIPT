"""Tests for smtp_web_app (500/day quota, saved contacts, attachments, HTML unsubscribe, encryption)."""
import os
import sys
from pathlib import Path

os.environ["DATABASE_URL"] = "sqlite:///./test_smtp_web_app.db"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient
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
    assert "#E2653B" in html_out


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
