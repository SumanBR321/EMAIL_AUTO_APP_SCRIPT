"""Gmail SMTP sender with HTML formatting, styled Unsubscribe button, and attachments."""
import html
import mimetypes
import smtplib
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import List


def render_merge_fields(template: str, name: str, company: str) -> str:
    safe_name = html.escape(name or "")
    safe_company = html.escape(company or "Partner")
    return (
        template.replace("{{name}}", safe_name)
        .replace("{{company}}", safe_company)
    )


def build_email_html(body_html: str, agency_name: str, postal_address: str, unsub_url: str) -> str:
    """Wrap campaign HTML body with a clean compliance footer and styled Unsubscribe button."""
    safe_agency = html.escape(agency_name)
    safe_addr = html.escape(postal_address)
    footer = f"""
    <div style="margin-top:32px;padding-top:20px;border-top:1px solid #E4E4E4;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;font-size:12px;line-height:1.6;color:#878687;">
      <p style="margin:0 0 12px 0;">
        You received this notice regarding your vendor partnership with <strong style="color:#181818;">{safe_agency}</strong>.<br>
        {safe_addr}
      </p>
      <a href="{unsub_url}"
         style="display:inline-block;padding:9px 18px;background-color:#E2653B;color:#FFFFFF;text-decoration:none;border-radius:9999px;font-size:12px;font-weight:600;">
        Unsubscribe
      </a>
    </div>
    """
    return f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;font-size:14px;line-height:1.6;color:#181818;">
  {body_html}
  {footer}
</body>
</html>"""


def send_via_gmail_smtp(
    sender_email: str,
    sender_name: str,
    app_password: str,
    recipient_email: str,
    subject: str,
    html_body: str,
    unsub_url: str,
    attachment_paths: List[str] = None,
    reply_to: str = "",
) -> None:
    """Send an HTML email with optional attachments via Gmail SMTP (port 465 SSL)."""
    msg = EmailMessage()
    msg["From"] = formataddr((sender_name or sender_email, sender_email))
    msg["To"] = recipient_email
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["List-Unsubscribe"] = f"<{unsub_url}>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"

    msg.set_content("Please view this email in an HTML-compatible email client.")
    msg.add_alternative(html_body, subtype="html")

    for path_str in attachment_paths or []:
        p = Path(path_str)
        if not p.exists() or not p.is_file():
            continue
        mime_type, _ = mimetypes.guess_type(str(p))
        maintype, subtype = (mime_type or "application/octet-stream").split("/", 1)
        # Strip stored uuid prefix if present (stored as "<uuid>__<original_name>")
        orig_name = p.name.split("__", 1)[-1] if "__" in p.name else p.name
        with p.open("rb") as f:
            msg.add_attachment(f.read(), maintype=maintype, subtype=subtype, filename=orig_name)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(sender_email, app_password)
        server.send_message(msg)
