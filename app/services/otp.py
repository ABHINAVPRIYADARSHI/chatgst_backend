import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import HTTPException, status
from sqlalchemy import delete, desc, func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import log_service
from app.models import OtpVerification
from app.services.notifier import normalize_phone, send_email_otp, send_sms_otp

VERIFICATION_TOKEN_EXPIRE_MINUTES = 10
OTP_EXPIRE_MINUTES = 5
RESEND_COOLDOWN_SECONDS = 60
MAX_REQUESTS_PER_WINDOW = 3
RATE_LIMIT_WINDOW_MINUTES = 15
ALGO = "HS256"


def detect_and_normalize_identifier(identifier: str) -> tuple[str, str]:
    """Detects whether identifier is 'email' or 'phone', and normalizes it.

    Returns:
        (clean_identifier, identifier_type) where identifier_type is 'email' or 'phone'
    """
    cleaned = identifier.strip()
    if "@" in cleaned:
        # Simple email validation
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", cleaned):
            raise HTTPException(status_code=400, detail="Invalid email address format.")
        return cleaned.lower(), "email"

    # Treat as phone number
    try:
        normalized_phone = normalize_phone(cleaned)
        return normalized_phone, "phone"
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def generate_otp() -> str:
    """Generates a 6-digit numeric OTP."""
    return "".join(secrets.choice("0123456789") for _ in range(6))


def hash_otp(otp: str, salt: str) -> str:
    """Computes SHA-256 hash of (salt + otp)."""
    return hashlib.sha256((salt + otp).encode("utf-8")).hexdigest()


def create_verification_token(identifier: str, purpose: str) -> str:
    """Creates a short-lived signed token proving verification of the identifier."""
    s = get_settings()
    exp = datetime.now(timezone.utc) + timedelta(minutes=VERIFICATION_TOKEN_EXPIRE_MINUTES)
    return jwt.encode(
        {"sub": identifier, "purpose": purpose, "type": "verification_proof", "exp": exp},
        s.SECRET_KEY,
        algorithm=ALGO,
    )


def verify_verification_token(token: str, expected_identifier: str, expected_purpose: str) -> bool:
    """Validates the verification token."""
    s = get_settings()
    try:
        payload = jwt.decode(token, s.SECRET_KEY, algorithms=[ALGO])
        if payload.get("type") != "verification_proof":
            return False
        if payload.get("sub") != expected_identifier:
            return False
        if payload.get("purpose") != expected_purpose:
            return False
        return True
    except (jwt.PyJWTError, KeyError):
        return False


@log_service("chatgst.services.otp")
async def request_otp_dispatch(raw_identifier: str, purpose: str, db: Session) -> dict:
    """Enforces cooldown & rate limit, generates OTP, persists hash, and dispatches via SMS/Email."""
    identifier, id_type = detect_and_normalize_identifier(raw_identifier)
    now = datetime.now(timezone.utc)

    # 1. Check cooldown (60 seconds)
    last_otp = db.scalar(
        select(OtpVerification)
        .where(OtpVerification.identifier == identifier, OtpVerification.purpose == purpose)
        .order_by(desc(OtpVerification.created_at))
        .limit(1)
    )
    if last_otp and last_otp.created_at:
        elapsed = (now - last_otp.created_at).total_seconds()
        if elapsed < RESEND_COOLDOWN_SECONDS:
            remaining = int(RESEND_COOLDOWN_SECONDS - elapsed)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Please wait {remaining} seconds before requesting a new code.",
            )

    # 2. Check rolling window rate limit (max 3 per 15 minutes)
    window_start = now - timedelta(minutes=RATE_LIMIT_WINDOW_MINUTES)
    count = db.scalar(
        select(func.count())
        .select_from(OtpVerification)
        .where(OtpVerification.identifier == identifier, OtpVerification.created_at >= window_start)
    )
    if count >= MAX_REQUESTS_PER_WINDOW:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many OTP requests. Please try again after {RATE_LIMIT_WINDOW_MINUTES} minutes.",
        )

    # 3. Generate & store OTP
    otp_code = generate_otp()
    salt = secrets.token_hex(16)
    hashed = hash_otp(otp_code, salt)
    expires_at = now + timedelta(minutes=OTP_EXPIRE_MINUTES)

    # Invalidate previous unused OTPs for this identifier and purpose
    db.execute(
        delete(OtpVerification).where(
            OtpVerification.identifier == identifier,
            OtpVerification.purpose == purpose,
        )
    )

    otp_record = OtpVerification(
        identifier=identifier,
        purpose=purpose,
        otp_hash=hashed,
        salt=salt,
        attempts=0,
        max_attempts=5,
        expires_at=expires_at,
    )
    db.add(otp_record)
    db.commit()

    # 4. Dispatch via provider
    sent = False
    if id_type == "phone":
        sent = await send_sms_otp(identifier, otp_code, purpose)
    else:
        sent = await send_email_otp(identifier, otp_code)

    if not sent:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to deliver verification code to {identifier}. Please verify and try again.",
        )

    return {
        "message": f"Verification code sent to {identifier}.",
        "identifier": identifier,
        "identifier_type": id_type,
        "cooldown_seconds": RESEND_COOLDOWN_SECONDS,
        "expires_in_seconds": OTP_EXPIRE_MINUTES * 60,
    }


@log_service("chatgst.services.otp")
def verify_otp_submission(raw_identifier: str, purpose: str, code: str, db: Session) -> str:
    """Verifies submitted OTP code and returns an ephemeral verification token."""
    identifier, _ = detect_and_normalize_identifier(raw_identifier)
    now = datetime.now(timezone.utc)
    code = code.strip()

    otp_record = db.scalar(
        select(OtpVerification)
        .where(OtpVerification.identifier == identifier, OtpVerification.purpose == purpose)
        .order_by(desc(OtpVerification.created_at))
        .limit(1)
    )

    if not otp_record:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No active verification code found. Please request a new code.",
        )

    if otp_record.attempts >= otp_record.max_attempts:
        db.delete(otp_record)
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Too many failed attempts. This code has been invalidated. Please request a new code.",
        )

    if otp_record.expires_at < now:
        db.delete(otp_record)
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification code has expired. Please request a new code.",
        )

    expected_hash = hash_otp(code, otp_record.salt)
    if not hmac.compare_digest(otp_record.otp_hash, expected_hash):
        otp_record.attempts += 1
        db.commit()
        remaining_attempts = max(0, otp_record.max_attempts - otp_record.attempts)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid verification code. {remaining_attempts} attempts remaining.",
        )

    # Success: delete the used record and return verification token
    db.delete(otp_record)
    db.commit()

    return create_verification_token(identifier, purpose)
