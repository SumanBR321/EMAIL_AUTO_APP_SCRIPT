"""Builds emails and sends them through Gmail SMTP."""
import html
import mimetypes
import smtplib
import time
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import List

from app.common import html_to_text


def render_merge_fields(template: str, name: str, company: str, as_html: bool = True) -> str:
    """Fill in {{name}} and {{company}}. Email-only lists have neither, so both have a neutral stand-in."""
    name, company = name or "there", company or "your company"
    if as_html:
        name, company = html.escape(name), html.escape(company)
    return template.replace("{{name}}", name).replace("{{company}}", company)


def build_email_html(body_html: str, agency_name: str, postal_address: str) -> str:
    """Wrap the email body and add the sender's company name and address underneath."""
    safe_agency = html.escape(agency_name)
    safe_addr = html.escape(postal_address)
    footer = f"""
    <div style="margin-top:32px;padding-top:20px;border-top:1px solid #E4E4E4;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;font-size:12px;line-height:1.6;color:#6B6A6B;">
      <p style="margin:0;">
        You received this notice regarding your vendor partnership with <strong style="color:#181818;">{safe_agency}</strong>.<br>
        {safe_addr}
      </p>
    </div>
    """
    return f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;font-size:14px;line-height:1.6;color:#181818;">
  {body_html}
  {footer}
</body>
</html>"""


class SenderRejected(Exception):
    """Gmail refused the App Password. Nothing was sent."""


class SenderLimitReached(Exception):
    """Gmail won't take more from this account for a while. Nothing was sent."""

    def __init__(self, message: str, hours: int):
        super().__init__(message)
        self.hours = hours


class GmailUnreachable(Exception):
    """Couldn't connect to Gmail at all. Nothing was sent."""


def build_message(
    sender_email: str,
    sender_name: str,
    recipient_email: str,
    subject: str,
    html_body: str,
    unsub_url: str,
    attachments: List[Path] = (),
    reply_to: str = "",
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((" ".join((sender_name or sender_email).split()), sender_email))
    msg["To"] = recipient_email
    msg["Subject"] = " ".join(subject.split())  # a line break would be an invalid header
    if reply_to:
        msg["Reply-To"] = reply_to
    # Mail apps such as Gmail use these to show their own Unsubscribe link beside the sender.
    msg["List-Unsubscribe"] = f"<{unsub_url}>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content(html_to_text(html_body) + "\n")
    msg.add_alternative(html_body, subtype="html")

    for path in attachments:
        mime_type, _ = mimetypes.guess_type(str(path))
        maintype, subtype = (mime_type or "application/octet-stream").split("/", 1)
        # Stored as "<random id>__<original name>"
        msg.add_attachment(path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name.split("__", 1)[-1])
    return msg


def _is_over_limit(exc: Exception) -> bool:
    message = str(exc).lower()
    return "5.4.5" in message or "sending quota" in message or "sending limit" in message


class GmailSession:
    """A signed-in Gmail connection, reused between emails so Gmail doesn't see a new login for each one."""

    MAX_PER_CONNECTION = 50
    CHECK_AFTER_IDLE_SECONDS = 10

    def __init__(self, email: str, app_password: str):
        self.email, self.app_password = email, app_password
        self.server, self.count, self.last_used = None, 0, 0.0

    def connect(self) -> None:
        self.close()
        try:
            server = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30)
        except OSError as exc:  # includes smtplib's own errors
            raise GmailUnreachable(str(exc)) from exc
        try:
            server.login(self.email, self.app_password)
        except smtplib.SMTPAuthenticationError as exc:
            server.close()
            if exc.smtp_code == 454:  # too many recent logins
                raise SenderLimitReached(str(exc), hours=1) from exc
            raise SenderRejected(str(exc)) from exc
        except OSError as exc:
            server.close()
            raise GmailUnreachable(str(exc)) from exc
        self.server, self.count, self.last_used = server, 0, time.monotonic()

    def _is_alive(self) -> bool:
        if self.server is None:
            return False
        if time.monotonic() - self.last_used < self.CHECK_AFTER_IDLE_SECONDS:
            return True  # used a moment ago, so asking again would only slow things down
        try:
            return self.server.noop()[0] == 250
        except OSError:
            return False

    def send(self, msg: EmailMessage) -> None:
        if self.count >= self.MAX_PER_CONNECTION or not self._is_alive():
            self.connect()
        self.count += 1
        try:
            self.server.send_message(msg)
        except smtplib.SMTPException as exc:
            if _is_over_limit(exc):
                raise SenderLimitReached(str(exc), hours=24) from exc
            self.close()  # start the next email on a clean connection
            raise
        self.last_used = time.monotonic()

    def close(self) -> None:
        if self.server:
            try:
                self.server.quit()
            except OSError:
                pass
        self.server = None
