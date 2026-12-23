"""Print a set-password link: python -m app.setup_link you@example.com

Use it to sign in for the first time, or if an administrator is locked out.
If there is no administrator yet, the address given becomes one.
"""
import sys

from app.auth import make_setup_link
from app.common import clean_email
from app.database import SessionLocal, SenderAccount, Staff, init_db


def main() -> None:
    email = clean_email(sys.argv[1] if len(sys.argv) == 2 else "")
    if not email:
        sys.exit("Usage: python -m app.setup_link you@example.com")
    init_db()
    db = SessionLocal()
    try:
        staff = db.get(Staff, email)
        if not staff and not db.query(Staff).filter(Staff.is_admin.is_(True)).first():
            staff = Staff(email=email, display_name=email.split("@")[0], is_admin=True)
            db.add(staff)
            if not db.get(SenderAccount, email):
                db.add(SenderAccount(email=email, staff_email=email, is_approved=True))
            db.commit()
        if not staff or not staff.is_active:
            sys.exit(f"{email} doesn't have access. An administrator can add it on the Admin page.")
        print(f"\nOpen this link to choose a password for {email}. It works once and expires in 7 days:\n\n{make_setup_link(staff)}\n")
    finally:
        db.close()


if __name__ == "__main__":
    main()
