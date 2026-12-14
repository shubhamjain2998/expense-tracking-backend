"""User registration, login, logout, and ``/auth/me``.

JWTs (HS256) signed with ``SUPABASE_JWT_SECRET`` are set as ``httpOnly`` cookies
and also returned in the response body for legacy clients.
"""

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

import bcrypt
import jwt
from fastapi import BackgroundTasks, APIRouter, Depends, HTTPException, Response, status
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select, update, or_
from sqlalchemy.orm import Session

from app.auth import AUTH_COOKIE_NAME, get_current_user
from app.config import settings
from app.services.recovery import deliver_reset_link
from app.database import get_db
from app.models import ProcessedTransaction, User

PeriodMode = Literal["calendar", "fy"]

router = APIRouter(prefix="/auth", tags=["auth"])

_TOKEN_TTL_DAYS = 30
_COOKIE_MAX_AGE = _TOKEN_TTL_DAYS * 24 * 60 * 60


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def _verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class GoogleLoginRequest(BaseModel):
    # The ID token (JWT) returned by Google Identity Services on the frontend.
    credential: str = Field(min_length=1)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class MeResponse(BaseModel):
    id: uuid.UUID
    email: str
    # None means the user has not picked yet; the frontend prompts them on the
    # Budget empty state before they can create a budget.
    period_mode: Optional[PeriodMode] = None
    created_at: datetime
    has_password: bool


class PreferencesUpdate(BaseModel):
    period_mode: PeriodMode


def _make_token(user_id: str, session_version: int = 0) -> str:
    payload = {
        "sub": user_id,
        "session_version": session_version,
        "aud": "authenticated",
        "exp": datetime.now(timezone.utc) + timedelta(days=_TOKEN_TTL_DAYS),
    }
    return jwt.encode(payload, settings.supabase_jwt_secret, algorithm="HS256")


def _set_auth_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=_COOKIE_MAX_AGE,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        path="/",
    )


@router.post("/register", response_model=TokenResponse, status_code=201)
def register(body: RegisterRequest, response: Response, db: Session = Depends(get_db)):
    existing = db.execute(
        select(User).where(User.email == body.email.lower())
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Email already registered")

    user = User(
        email=body.email.lower(),
        password_hash=_hash_password(body.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token = _make_token(str(user.id), user.session_version)
    _set_auth_cookie(response, token)
    return TokenResponse(access_token=token)


@router.post("/login", response_model=TokenResponse)
def login(body: LoginRequest, response: Response, db: Session = Depends(get_db)):
    user = db.execute(
        select(User).where(User.email == body.email.lower())
    ).scalar_one_or_none()
    if (
        user is None
        or not user.password_hash
        or not _verify_password(body.password, user.password_hash)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    token = _make_token(str(user.id), user.session_version)
    _set_auth_cookie(response, token)
    return TokenResponse(access_token=token)


@router.post("/google", response_model=TokenResponse)
def google_login(
    body: GoogleLoginRequest, response: Response, db: Session = Depends(get_db)
):
    """Sign in (or sign up) with a Google ID token.

    Verifies the token against Google's public keys, then:
      1. If a user with the same ``google_sub`` exists, log them in.
      2. Else if a user with the same email exists, link Google to that
         account (set ``google_sub``) and log them in.
      3. Else create a new user with ``password_hash=None`` and log them in.
    """
    if not settings.google_client_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google sign-in is not configured",
        )

    try:
        claims = google_id_token.verify_oauth2_token(
            body.credential,
            google_requests.Request(),
            settings.google_client_id,
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Google credential",
        )

    google_sub = claims.get("sub")
    email = claims.get("email")
    email_verified = claims.get("email_verified", False)
    if not google_sub or not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google credential missing required claims",
        )
    if not email_verified:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google email is not verified",
        )

    email = email.lower()
    user = db.execute(
        select(User).where(User.google_sub == google_sub)
    ).scalar_one_or_none()
    if user is None:
        user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
        if user is not None:
            user.google_sub = google_sub
        else:
            user = User(email=email, password_hash=None, google_sub=google_sub)
            db.add(user)
        db.commit()
        db.refresh(user)

    token = _make_token(str(user.id), user.session_version)
    _set_auth_cookie(response, token)
    return TokenResponse(access_token=token)


@router.post("/logout", status_code=204)
def logout(response: Response):
    # Mirror the Set-Cookie attributes used at issue time so the browser
    # accepts the deletion instead of treating it as a new cookie.
    response.delete_cookie(
        key=AUTH_COOKIE_NAME,
        path="/",
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        httponly=True,
    )
    return None


@router.get("/me", response_model=MeResponse)
def me(
    user_id: uuid.UUID = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User no longer exists",
        )
    return MeResponse(
        id=user.id,
        email=user.email,
        period_mode=user.period_mode,
        created_at=user.created_at,
        has_password=user.password_hash is not None,
    )


@router.patch("/me/preferences", response_model=MeResponse)
def update_preferences(
    body: PreferencesUpdate,
    user_id: uuid.UUID = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User no longer exists",
        )
    user.period_mode = body.period_mode
    db.commit()
    db.refresh(user)
    return MeResponse(
        id=user.id,
        email=user.email,
        period_mode=user.period_mode,
        created_at=user.created_at,
        has_password=user.password_hash is not None,
    )


class StatsResponse(BaseModel):
    transaction_count: int
    total_spend: float


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


@router.patch("/me/password", status_code=204)
def change_password(
    body: ChangePasswordRequest,
    user_id: uuid.UUID = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found"
        )
    if user.password_hash is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Account uses Google Sign-In — password change is not available",
        )
    if not _verify_password(body.current_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current password is incorrect",
        )
    user.reset_digest = None
    user.password_hash = _hash_password(body.new_password)
    db.commit()
    return None


@router.get("/me/stats", response_model=StatsResponse)
def me_stats(
    user_id: uuid.UUID = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.execute(
        select(
            func.count(ProcessedTransaction.id),
            func.sum(ProcessedTransaction.effective_amount).filter(
                ProcessedTransaction.txn_type.in_(["expense", "refund"])
            ),
        ).where(ProcessedTransaction.user_id == user_id)
    ).one()

    count, spend = row
    return StatsResponse(
        transaction_count=int(count or 0),
        total_spend=float(spend or 0),
    )


class RecoveryRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=32, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


@router.post("/forgot-password", status_code=202)
def request_recovery(
    body: RecoveryRequest, background: BackgroundTasks, db: Session = Depends(get_db)
):
    if not settings.smtp_host or not settings.smtp_from:
        raise HTTPException(
            status_code=503,
            detail="Password email is unavailable. Use your linked Google account or contact the Kosh administrator.",
        )
    now = datetime.now(timezone.utc)
    secret = secrets.token_urlsafe(32)
    # Same response for unknown accounts, OAuth-only users and recent requests.
    # The conditional update serializes simultaneous requests for one account.
    address = db.execute(
        update(User)
        .where(
            User.email == body.email.lower(),
            User.password_hash.is_not(None),
            or_(
                User.reset_requested_at.is_(None),
                User.reset_requested_at < now - timedelta(minutes=2),
            ),
        )
        .values(
            reset_digest=hashlib.sha256(secret.encode()).hexdigest(),
            reset_requested_at=now,
        )
        .returning(User.email)
    ).scalar_one_or_none()
    db.commit()
    if address:
        background.add_task(deliver_reset_link, address, secret)
    return {
        "message": "If you have a password account, check your email for a reset link."
    }


@router.post("/reset-password", status_code=204)
def reset_password(body: ResetPasswordRequest, db: Session = Depends(get_db)):
    if len(body.new_password.encode()) > 72:
        raise HTTPException(
            status_code=422, detail="Password exceeds the 72-byte limit."
        )
    valid = (
        User.reset_digest == hashlib.sha256(body.token.encode()).hexdigest(),
        User.reset_requested_at >= datetime.now(timezone.utc) - timedelta(minutes=15),
    )
    invalid = HTTPException(
        status_code=400, detail="This link has expired or was used. Request a new link."
    )
    if not db.scalar(select(User.id).where(*valid)):
        raise invalid
    result = db.execute(
        update(User)
        .where(*valid)
        .values(
            reset_digest=None,
            reset_requested_at=None,
            password_hash=_hash_password(body.new_password),
            session_version=User.session_version + 1,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        raise invalid
    db.commit()
