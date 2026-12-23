"""Sign-in: scrypt password hashes, signed session cookies and one-time set-password links."""
import base64
import hashlib
import hmac
import os
import threading
import time
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.common import clean_email, log_activity, role_of
from app.config import get_settings
from app.database import Staff, get_db
from app.security import read_token, sign_token

settings = get_settings()
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))

COOKIE = "cleardispatch_session"
SESSION_SECONDS = 7 * 86400
SETUP_LINK_SECONDS = 7 * 86400
MIN_PASSWORD_LENGTH = 10
FAILURE_WINDOW = 15 * 60
# Few tries from one place, so a stranger can't lock someone out, and more in total to stop guessing from many places.
MAX_FAILURES_HERE, MAX_FAILURES_ANYWHERE = 10, 100
_failures = {}  # (email, address) or email -> times of recent failed sign-ins
_hashing = threading.BoundedSemaphore(4)  # each check takes 16 MB, so a flood of sign-ins can't use up the memory


# ---------------------------------------------------------------------------
# Passwords and tokens
# ---------------------------------------------------------------------------
def _scrypt(password: str, salt: bytes) -> bytes:
    with _hashing:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=5, maxmem=64 * 1024 * 1024)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    return "$".join(["scrypt", base64.b64encode(salt).decode(), base64.b64encode(_scrypt(password, salt)).decode()])


_DUMMY_HASH = hash_password(os.urandom(16).hex())


def verify_password(password: str, stored: str) -> bool:
    _, salt, expected = (stored or _DUMMY_HASH).split("$")
    matches = hmac.compare_digest(_scrypt(password, base64.b64decode(salt)), base64.b64decode(expected))
    return matches and bool(stored)


def _fingerprint(staff: Staff) -> str:
    """Changes with the password, so a new password ends old sessions and used links."""
    return hashlib.sha256(staff.password_hash.encode("utf-8")).hexdigest()[:20]


def _token_for(purpose: str, staff: Staff, seconds: int) -> str:
    return sign_token(purpose, {"email": staff.email, "fp": _fingerprint(staff)}, seconds)


def _staff_from_token(db: Session, purpose: str, token: Optional[str]) -> Optional[Staff]:
    payload = read_token(purpose, token or "")
    if not payload:
        return None
    staff = db.get(Staff, payload["email"])
    if not staff or not staff.is_active or not hmac.compare_digest(payload["fp"], _fingerprint(staff)):
        return None
    return staff


def make_setup_link(staff: Staff) -> str:
    """A link for choosing a new password. It stops working once used, or after 7 days."""
    return f"{settings.BASE_URL.rstrip('/')}/set-password?token={_token_for('set-password', staff, SETUP_LINK_SECONDS)}"


def _start_session(response: Response, staff: Staff) -> None:
    response.set_cookie(
        COOKIE,
        _token_for("session", staff, SESSION_SECONDS),
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.BASE_URL.startswith("https://"),
    )


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------
def require_staff(request: Request, db: Session = Depends(get_db)) -> Staff:
    staff = _staff_from_token(db, "session", request.cookies.get(COOKIE))
    if not staff:
        raise HTTPException(status_code=401, detail="Please sign in again.")
    return staff


def require_admin(staff: Staff = Depends(require_staff)) -> Staff:
    if not staff.is_admin:
        raise HTTPException(status_code=403, detail="Administrator access is required.")
    return staff


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
class LoginRequest(BaseModel):
    email: str
    password: str


class SetPasswordRequest(BaseModel):
    token: str
    password: str


def _page(request: Request, view: str, **values):
    context = {"view": view, "appName": settings.APP_NAME, "email": "", "token": "", "minLength": MIN_PASSWORD_LENGTH, **values}
    return templates.TemplateResponse(request, "login.html", context)


@router.get("/", response_class=HTMLResponse)
def index(request: Request, db: Session = Depends(get_db)):
    if not _staff_from_token(db, "session", request.cookies.get(COOKIE)):
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "index.html")


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return _page(request, "login")


@router.get("/set-password", response_class=HTMLResponse)
def set_password_page(request: Request, token: str = "", db: Session = Depends(get_db)):
    staff = _staff_from_token(db, "set-password", token)
    return _page(request, "set-password", email=staff.email, token=token) if staff else _page(request, "expired")


@router.post("/api/login")
def login(payload: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    email = clean_email(payload.email)
    since = time.time() - FAILURE_WINDOW
    here = (email, request.client.host if request.client else "")
    recent = {key: [t for t in _failures.get(key, []) if t > since] for key in (here, email)}
    if len(recent[here]) >= MAX_FAILURES_HERE or len(recent[email]) >= MAX_FAILURES_ANYWHERE:
        raise HTTPException(status_code=429, detail="Too many attempts. Wait 15 minutes and try again.")
    staff = db.get(Staff, email)
    correct = verify_password(payload.password[:1000], staff.password_hash if staff else "")
    if not correct or not staff.is_active:
        if len(_failures) > 10000:
            _failures.clear()
        for key, times in recent.items():
            _failures[key] = times + [time.time()]
        raise HTTPException(status_code=401, detail="That email or password isn't right.")
    _failures.pop(here, None)
    _failures.pop(email, None)
    _start_session(response, staff)
    log_activity(db, staff.email, role_of(staff), "session", "signed_in", staff.email)
    return {"ok": True}


@router.post("/api/set-password")
def set_password(payload: SetPasswordRequest, response: Response, db: Session = Depends(get_db)):
    staff = _staff_from_token(db, "set-password", payload.token)
    if not staff:
        raise HTTPException(status_code=400, detail="This link has expired or was already used. Ask your administrator for a new one.")
    if not MIN_PASSWORD_LENGTH <= len(payload.password) <= 1000:
        raise HTTPException(status_code=400, detail=f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    staff.password_hash = hash_password(payload.password)
    db.commit()
    for key in [k for k in _failures if k == staff.email or k[0] == staff.email]:
        _failures.pop(key, None)
    _start_session(response, staff)
    log_activity(db, staff.email, role_of(staff), "session", "password_set", staff.email)
    return {"ok": True}


@router.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}
