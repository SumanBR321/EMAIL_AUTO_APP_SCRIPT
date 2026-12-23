"""Contacts, campaigns, sending and unsubscribe."""
import io
import threading
import time
from datetime import timedelta

from openpyxl import Workbook
from sqlalchemy import func

from app import database, main
from app.security import decrypt_secret, encrypt_secret, generate_unsub_token, verify_unsub_token
from app.smtp_sender import GmailUnreachable, SenderLimitReached, SenderRejected, build_email_html, build_message, render_merge_fields
from conftest import ADMIN, connect, make_campaign, wait_for


def test_encryption_and_unsub_tokens():
    enc = encrypt_secret("abcd efgh ijkl mnop")
    assert enc != "abcd efgh ijkl mnop"
    assert decrypt_secret(enc) == "abcd efgh ijkl mnop"
    res = verify_unsub_token(generate_unsub_token("Vendor@Example.com"))
    assert res["valid"] is True and res["email"] == "vendor@example.com"


def test_message_content():
    page = build_email_html("<p>Hello</p>", "Suman Tech", "100 Main St")
    assert "Suman Tech" in page and "100 Main St" in page
    subject = render_merge_fields("{{company}}\nnews", "", "AT&T", as_html=False)
    msg = build_message("me@gmail.com", "Me", "you@to.com", subject, page, "https://example.com/u")
    assert msg["Subject"] == "AT&T news"  # not "AT&amp;T", and no line break
    assert "Hello" in msg.get_body(("plain",)).get_content()
    assert "unsubscribe" not in msg.get_body(("html",)).get_content().lower() + msg.get_body(("plain",)).get_content().lower()
    assert msg["List-Unsubscribe"] == "<https://example.com/u>"  # Gmail's own link stays
    assert render_merge_fields("Hello {{name}}, <b>{{company}}</b>", "", "") == "Hello there, <b>your company</b>"
    assert render_merge_fields("{{name}}", "<script>", "") == "&lt;script&gt;"


def test_compose_page_keeps_merge_fields(boss):
    page = boss.get("/").text
    assert page.startswith("<!DOCTYPE html>")
    for token in ("{{name}}", "{{company}}"):
        assert f"insertSubjectToken('{token}')" in page and f"insertBodyToken('{token}')" in page


def test_bulk_save_search_and_eligible_filter(boss, db):
    saved = boss.post("/api/contacts/upsert", json=[
        {"email": "Search_One@bulk.com", "name": "Zed", "tags": "May list"},
        {"email": "search_one@bulk.com", "company": "100% Foods"},  # same person twice in one file
        {"email": "searchXone@bulk.com", "name": "Other"},
        {"email": "not-an-email"},
    ]).json()
    assert (saved["added"], saved["updated"], saved["invalid"]) == (2, 0, 1)
    boss.post("/api/contacts/upsert", json=[{"email": "search_one@bulk.com", "tags": "June list"}])

    def search(term, eligible=False):
        res = boss.get("/api/contacts", params={"search": term, "eligible_only": eligible}).json()
        return {c["email"] for c in res["contacts"]}

    assert search("SEARCH_ONE") == {"search_one@bulk.com"}  # "_" is a letter here, not a wildcard
    assert search("100%") == search("zed") == search("may list") == search("june list") == {"search_one@bulk.com"}
    contact = db.get(main.Contact, "search_one@bulk.com")
    assert contact.added_by == ADMIN
    contact.last_sent_at, contact.last_status = main.utcnow(), "sent"
    db.commit()
    assert search("@bulk.com", eligible=True) == {"searchxone@bulk.com"}
    contact.last_sent_at = main.utcnow() - timedelta(days=main.settings.WINDOW_DAYS + 1)
    db.commit()
    assert len(search("@bulk.com", eligible=True)) == 2


def test_excel_list_with_only_an_email_column(boss):
    book = Workbook()
    book.active.append(["nothing here"])
    sheet = book.create_sheet("People")
    for value in ("Email", "a@to.com", None, "b@to.com"):
        sheet.append([value])
    data = io.BytesIO()
    book.save(data)
    res = boss.post("/api/sheets/read", files={"file": ("list.xlsx", data.getvalue())})
    assert [r[0] for r in res.json()["rows"] if r and r[0]] == ["Email", "a@to.com", "b@to.com"]
    assert boss.post("/api/sheets/read", files={"file": ("list.xlsx", b"not excel")}).status_code == 400


def test_unsubscribe_page_and_gmail_one_click(anonymous, boss):
    boss.post("/api/contacts/upsert", json=[{"email": "a@vendor.com"}, {"email": "b@vendor.com"}, {"email": "c@vendor.com"}])
    token = generate_unsub_token("a@vendor.com")
    assert "Confirm Unsubscribe" in anonymous.get("/unsubscribe", params={"token": token}).text
    assert "Unsubscribed" in anonymous.post("/unsubscribe", data={"token": token}).text
    one_click = anonymous.post("/unsubscribe", params={"token": generate_unsub_token("b@vendor.com")}, data={"List-Unsubscribe": "One-Click"})
    assert "Unsubscribed" in one_click.text
    eligible = boss.get("/api/contacts", params={"eligible_only": True}).json()["contacts"]
    assert [c["email"] for c in eligible] == ["c@vendor.com"]


def test_repeated_start_and_quick_resume_never_send_twice(boss, gmail, monkeypatch):
    connect(boss, ADMIN)
    # Gmail holds the first email until the pausing is over, so the campaign can't finish too early.
    gmail_answers, send = threading.Event(), gmail.send
    monkeypatch.setattr(gmail, "send", lambda self, msg: gmail_answers.wait(10) and send(self, msg))
    first, second = make_campaign(boss, "a", 6), make_campaign(boss, "b", 1)
    url = f"/api/campaigns/{first}"
    assert boss.post(f"{url}/pause").status_code == 409  # not sending yet
    assert boss.post(f"{url}/start").status_code == 200
    assert boss.post(f"{url}/start").status_code == 409
    assert boss.post(f"/api/campaigns/{second}/start").status_code == 409  # one at a time
    assert boss.get("/api/campaigns/current").json()["campaign_id"] == first
    for _ in range(3):
        assert boss.post(f"{url}/pause").status_code == 200
        assert boss.post(f"{url}/start").status_code == 200
    gmail_answers.set()
    wait_for(boss, first, "completed")
    assert sorted(to for _, to, _ in gmail.sent) == [f"a{i}@to.com" for i in range(6)]
    assert boss.post(f"{url}/start").status_code == 409
    assert boss.post(f"{url}/stop").status_code == 409


def test_campaign_left_active_by_a_restart_can_be_resumed(boss, db, gmail):
    connect(boss, ADMIN)
    campaign_id = make_campaign(boss, "r", 2)
    db.get(main.Campaign, campaign_id).status = "active"
    db.commit()
    assert boss.get(f"/api/campaigns/{campaign_id}/status").json()["interrupted"] is True
    assert boss.post(f"/api/campaigns/{campaign_id}/start").status_code == 200
    wait_for(boss, campaign_id, "completed")
    assert len(gmail.sent) == 2


def test_empty_campaign_cannot_be_started(boss):
    connect(boss, ADMIN)
    assert boss.post(f"/api/campaigns/{make_campaign(boss, 'none', 0)}/start").status_code == 400


def test_sending_moves_to_the_next_account_at_the_limit(boss, gmail, monkeypatch):
    monkeypatch.setattr(main.settings, "DAILY_LIMIT", 3)
    accounts = [ADMIN, "two@gmail.com", "three@gmail.com"]
    connect(boss, *accounts)
    assert boss.get("/api/context").json()["dailyCapacity"] == 9
    campaign_id = make_campaign(boss, "x", 11)
    boss.post(f"/api/campaigns/{campaign_id}/start")
    result = wait_for(boss, campaign_id, "paused")
    assert [sender for sender, _, _ in gmail.sent] == [a for a in accounts for _ in range(3)]
    assert result["sent_count"] == 9 and result["failed_count"] == 0 and "limit" in result["note"]

    connect(boss, "four@gmail.com")  # more room, so the rest goes out
    boss.post(f"/api/campaigns/{campaign_id}/start")
    wait_for(boss, campaign_id, "completed")
    assert len({to for _, to, _ in gmail.sent}) == len(gmail.sent) == 11


def test_a_bad_account_is_skipped_without_failing_recipients(boss, gmail):
    connect(boss, ADMIN, "two@gmail.com", "three@gmail.com")
    gmail.behaviour = {ADMIN: SenderRejected("535 bad password"), "two@gmail.com": SenderLimitReached("5.4.5 quota", hours=24)}
    campaign_id = make_campaign(boss, "y", 3)
    boss.post(f"/api/campaigns/{campaign_id}/start")
    result = wait_for(boss, campaign_id, "completed")
    assert (result["sent_count"], result["failed_count"]) == (3, 0)
    assert {sender for sender, _, _ in gmail.sent} == {"three@gmail.com"}
    assert [s["status"] for s in result["senders"]] == ["rejected", "limit", "ready"]


def test_a_lost_connection_pauses_and_keeps_the_queue(boss, gmail):
    connect(boss, ADMIN)
    campaign_id = make_campaign(boss, "z", 3)
    gmail.behaviour = {ADMIN: GmailUnreachable("timed out")}
    boss.post(f"/api/campaigns/{campaign_id}/start")
    result = wait_for(boss, campaign_id, "paused")
    assert "couldn't reach Gmail" in result["note"] and result["failed_count"] == 0
    gmail.behaviour = {}
    boss.post(f"/api/campaigns/{campaign_id}/start")
    assert wait_for(boss, campaign_id, "completed")["sent_count"] == 3


def test_two_people_with_the_same_list_never_email_someone_twice(boss, add_staff, gmail):
    staff = add_staff("ann@company.com")
    connect(boss, ADMIN)
    connect(staff, "ann@company.com")
    mine, theirs = make_campaign(boss, "same", 3), make_campaign(staff, "same", 3)
    boss.post(f"/api/campaigns/{mine}/start")
    wait_for(boss, mine, "completed")
    staff.post(f"/api/campaigns/{theirs}/start")
    assert wait_for(staff, theirs, "completed")["sent_count"] == 0
    assert len(gmail.sent) == 3


def recipients(db, campaign_id):
    db.expire_all()
    return [r.status for r in db.query(main.CampaignRecipient).filter_by(campaign_id=campaign_id).order_by(main.CampaignRecipient.id)]


def test_limit_reached_partway_loses_nobody_and_repeats_nobody(boss, db, gmail, monkeypatch):
    connect(boss, ADMIN, "two@gmail.com")
    real_send = gmail.send

    def send(self, msg):
        if self.email == ADMIN and len(gmail.sent) >= 4:
            raise SenderLimitReached("5.4.5 quota", hours=24)
        real_send(self, msg)

    monkeypatch.setattr(gmail, "send", send)
    campaign_id = make_campaign(boss, "m", 10)
    boss.post(f"/api/campaigns/{campaign_id}/start")
    result = wait_for(boss, campaign_id, "completed")
    assert [to for _, to, _ in gmail.sent] == [f"m{i}@to.com" for i in range(10)]
    assert [sender for sender, _, _ in gmail.sent] == [ADMIN] * 4 + ["two@gmail.com"] * 6
    assert result["sent_count"] == 10 and set(recipients(db, campaign_id)) == {"sent"}
    assert {(s, n) for s, n in db.query(database.SendLog.sender_email, func.count()).group_by(database.SendLog.sender_email)} == {(ADMIN, 4), ("two@gmail.com", 6)}


def test_one_refused_address_is_recorded_and_the_rest_still_go(boss, db, gmail, monkeypatch):
    connect(boss, ADMIN)
    real_send = gmail.send

    def send(self, msg):
        if msg["To"] == "p1@to.com":
            raise RuntimeError("550 no such user")
        real_send(self, msg)

    monkeypatch.setattr(gmail, "send", send)
    campaign_id = make_campaign(boss, "p", 4)
    boss.post(f"/api/campaigns/{campaign_id}/start")
    result = wait_for(boss, campaign_id, "completed")
    assert (result["sent_count"], result["failed_count"]) == (3, 1)
    assert recipients(db, campaign_id) == ["sent", "failed", "sent", "sent"]
    assert db.get(main.Contact, "p1@to.com").last_sent_at is None


def test_pausing_leaves_nobody_half_sent(boss, db, gmail):
    connect(boss, ADMIN)
    campaign_id = make_campaign(boss, "h", 60)
    boss.post(f"/api/campaigns/{campaign_id}/start")
    while len(gmail.sent) < 5:
        time.sleep(0.01)
    boss.post(f"/api/campaigns/{campaign_id}/pause")
    result = wait_for(boss, campaign_id, "paused")
    statuses = recipients(db, campaign_id)
    assert set(statuses) == {"sent", "queued"} and statuses.count("sent") == len(gmail.sent) == result["sent_count"] < 60
    boss.post(f"/api/campaigns/{campaign_id}/start")
    wait_for(boss, campaign_id, "completed")
    assert len({to for _, to, _ in gmail.sent}) == len(gmail.sent) == 60


def test_two_people_sending_the_same_list_at_once_never_email_someone_twice(boss, add_staff, gmail):
    staff = add_staff("ann@company.com")
    connect(boss, ADMIN)
    connect(staff, "ann@company.com")
    mine, theirs = make_campaign(boss, "same", 40), make_campaign(staff, "same", 40)
    boss.post(f"/api/campaigns/{mine}/start")
    staff.post(f"/api/campaigns/{theirs}/start")
    sent = wait_for(boss, mine, "completed")["sent_count"] + wait_for(staff, theirs, "completed")["sent_count"]
    assert sent == len(gmail.sent) == len({to for _, to, _ in gmail.sent}) == 40


def test_someone_whose_email_failed_can_still_be_emailed(boss, gmail, monkeypatch):
    connect(boss, ADMIN)
    send = gmail.send

    def refuse(self, msg):
        raise ValueError("refused")

    monkeypatch.setattr(gmail, "send", refuse)
    first = make_campaign(boss, "f", 2)
    boss.post(f"/api/campaigns/{first}/start")
    assert wait_for(boss, first, "completed")["failed_count"] == 2
    monkeypatch.setattr(gmail, "send", send)
    second = make_campaign(boss, "f", 2)
    boss.post(f"/api/campaigns/{second}/start")
    assert wait_for(boss, second, "completed")["sent_count"] == 2


def test_unreadable_app_password_pauses_instead_of_failing_everyone(boss, db, gmail):
    connect(boss, ADMIN)
    campaign_id = make_campaign(boss, "k", 3)
    db.get(main.SenderAccount, ADMIN).app_password_enc = "saved with another key"
    db.commit()
    boss.post(f"/api/campaigns/{campaign_id}/start")
    result = wait_for(boss, campaign_id, "paused")
    assert result["failed_count"] == 0 and "App Password" in result["note"]
    assert recipients(db, campaign_id) == ["queued"] * 3
    connect(boss, ADMIN)
    boss.post(f"/api/campaigns/{campaign_id}/start")
    assert wait_for(boss, campaign_id, "completed")["sent_count"] == 3


def test_one_unwritable_email_does_not_block_the_rest(boss, db, gmail):
    connect(boss, ADMIN)
    campaign_id = make_campaign(boss, "w", 3)
    row = db.query(main.CampaignRecipient).filter_by(campaign_id=campaign_id).first()
    row.recipient_email = "a@[x.com"  # saved by an earlier version; no longer accepted
    db.commit()
    boss.post(f"/api/campaigns/{campaign_id}/start")
    result = wait_for(boss, campaign_id, "completed")
    assert (result["sent_count"], result["failed_count"]) == (2, 1)


def test_only_usable_addresses_are_accepted():
    for good in ("a@x.com", "First.Last+tag@mail.example.co.in", "o'brien@x.org", "a_b-c@x-y.com"):
        assert main.clean_email(good) == good.lower()
    for bad in ("a@[x.com", "a:b@x.com", "a..b@x.com", "a@x", "a@x.com.", "a b@x.com", "\x00a@x.com", "a@x.com\x00", "@x.com", ""):
        assert main.clean_email(bad) == "", bad


def test_long_and_odd_text_is_made_to_fit(boss, db):
    contact = {"email": "long@to.com", "name": "n\x00" * 400, "company": "c" * 400}
    body = {"name": "t" * 400, "subject": "Hi\x00", "body_html": "<p>\x00</p>", "contacts": [contact]}
    campaign_id = boss.post("/api/campaigns/preview", json=body).json()["campaign_id"]
    campaign = db.get(main.Campaign, campaign_id)
    row = db.query(main.CampaignRecipient).filter_by(campaign_id=campaign_id).one()
    assert (len(campaign.name), campaign.subject, campaign.body_html) == (255, "Hi", "<p></p>")
    assert (row.recipient_name, len(row.company_name)) == ("n" * 255, 255)
    assert boss.post("/api/campaigns/preview", json={**body, "subject": "s" * 501}).status_code == 400


def test_attachment_names_fit_on_any_disk(boss):
    name = "\u0915" * 200 + "<?>.pdf"
    saved = boss.post("/api/attachments/upload", files={"files": (name, b"x")}).json()["files"][0]
    assert len(saved["id"].encode()) <= 255 and saved["id"].endswith("___.pdf")
    assert main.stored_attachment(saved["id"]).read_bytes() == b"x"


def test_oversized_requests_are_turned_away(anonymous):
    big = b"x" * (main.MAX_REQUEST_MB * 1024 * 1024 + 1)
    assert anonymous.post("/api/login", content=big).status_code == 413
    chunks = (big[i : i + 1_000_000] for i in range(0, len(big), 1_000_000))  # sent without saying how long it is
    assert anonymous.post("/api/login", content=chunks, headers={"Content-Type": "application/json"}).status_code == 413


def test_pages_only_allow_their_own_scripts_and_connections(anonymous):
    policy = anonymous.get("/login").headers["Content-Security-Policy"]
    assert "default-src 'self'" in policy and "frame-ancestors 'none'" in policy
