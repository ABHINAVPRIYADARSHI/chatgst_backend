from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_db
from app.limiter import limiter
from app.models import User
from app.schemas import (
    ForgotPasswordIn,
    LinkContactIn,
    LoginOtpIn,
    LoginPasswordIn,
    RegisterIn,
    RegisterWithOtpIn,
    SendOtpIn,
    TokenOut,
    UserOut,
    UserUpdate,
    VerifyOtpIn,
)
from app.services.auth import create_token, current_user, hash_password, verify_password
from app.services.otp import (
    detect_and_normalize_identifier,
    request_otp_dispatch,
    verify_otp_submission,
    verify_verification_token,
)

router = APIRouter(prefix="/auth", tags=["auth"])


def find_user_by_identifier(raw_identifier: str, db: Session) -> tuple[User | None, str, str]:
    """Finds user by either email or phone number.

    Returns:
        (user, normalized_identifier, identifier_type)
    """
    clean_id, id_type = detect_and_normalize_identifier(raw_identifier)
    if id_type == "email":
        user = db.scalar(select(User).where(func.lower(User.email) == clean_id))
    else:
        user = db.scalar(select(User).where(User.phone_number == clean_id))
    return user, clean_id, id_type


@router.post("/otp/send")
@limiter.limit("10/minute")
async def send_otp(request: Request, body: SendOtpIn, db: Session = Depends(get_db)):
    """Dispatches a 6-digit OTP code to the provided Email or Phone via Resend or OTP Flow."""
    user, clean_id, id_type = find_user_by_identifier(body.identifier, db)

    if body.purpose == "register":
        if user:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"An account with this {id_type} already exists. Please sign in.",
            )
    elif body.purpose in ("login", "reset_password"):
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No account found with this {id_type}.",
            )
        if not user.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is disabled.")

    return await request_otp_dispatch(clean_id, body.purpose, db)


@router.post("/otp/verify")
@limiter.limit("15/minute")
def verify_otp(request: Request, body: VerifyOtpIn, db: Session = Depends(get_db)):
    """Validates the OTP code and returns an ephemeral verification proof token."""
    verification_token = verify_otp_submission(body.identifier, body.purpose, body.code, db)
    return {
        "verified": True,
        "verification_token": verification_token,
        "identifier": body.identifier,
        "purpose": body.purpose,
    }


@router.post("/register", response_model=TokenOut, status_code=201)
@limiter.limit("10/minute")
def register(request: Request, body: RegisterWithOtpIn, db: Session = Depends(get_db)):
    """Creates a new user account with validated verification token and mandatory password."""
    clean_id, id_type = detect_and_normalize_identifier(body.identifier)

    # Verify proof token
    if not verify_verification_token(body.verification_token, clean_id, "register"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token. Please verify your OTP again.",
        )

    # Check first user admin status
    is_first_user = db.scalar(select(func.count()).select_from(User)) == 0

    user_kwargs = {
        "password_hash": hash_password(body.password),
        "full_name": (body.full_name.strip() if body.full_name else None),
        "is_admin": is_first_user,
    }

    if id_type == "email":
        user_kwargs["email"] = clean_id
        user_kwargs["is_email_verified"] = True
    else:
        user_kwargs["phone_number"] = clean_id
        user_kwargs["is_phone_verified"] = True

    new_user = User(**user_kwargs)
    db.add(new_user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Account already registered.")

    return TokenOut(access_token=create_token(new_user.id))


@router.post("/login/password", response_model=TokenOut)
@limiter.limit("20/minute")
def login_with_password(request: Request, body: LoginPasswordIn, db: Session = Depends(get_db)):
    """Authenticates via Email or Mobile + Password."""
    user, _, _ = find_user_by_identifier(body.identifier, db)
    if not user or not verify_password(body.password, user.password_hash) or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect credentials or account disabled.")
    return TokenOut(access_token=create_token(user.id))


@router.post("/login/otp", response_model=TokenOut)
@limiter.limit("15/minute")
def login_with_otp(request: Request, body: LoginOtpIn, db: Session = Depends(get_db)):
    """Authenticates directly with a verified OTP code sent to Email or Mobile."""
    user, clean_id, id_type = find_user_by_identifier(body.identifier, db)
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No active account found for this {id_type}.")

    # Verify OTP
    verify_otp_submission(clean_id, "login", body.code, db)

    # Mark verified if not already
    if id_type == "email" and not user.is_email_verified:
        user.is_email_verified = True
        db.commit()
    elif id_type == "phone" and not user.is_phone_verified:
        user.is_phone_verified = True
        db.commit()

    return TokenOut(access_token=create_token(user.id))


@router.post("/forgot-password")
@limiter.limit("10/minute")
def forgot_password(request: Request, body: ForgotPasswordIn, db: Session = Depends(get_db)):
    """Resets password after verifying reset_password token."""
    user, clean_id, id_type = find_user_by_identifier(body.identifier, db)
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No account found with this {id_type}.")

    if not verify_verification_token(body.verification_token, clean_id, "reset_password"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired reset token. Please verify your OTP again.",
        )

    user.password_hash = hash_password(body.new_password)
    db.commit()
    return {"message": "Password reset successfully. You can now log in with your new password."}


@router.post("/login", response_model=TokenOut)
@limiter.limit("20/minute")
def login_oauth2(request: Request, form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    """Standard OAuth2 form login (supports email or mobile as username)."""
    user, _, _ = find_user_by_identifier(form.username, db)
    if not user or not verify_password(form.password, user.password_hash) or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect email/mobile or password")
    return TokenOut(access_token=create_token(user.id))


@router.post("/me/link-contact", response_model=UserOut)
def link_contact(
    body: LinkContactIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Links and verifies a secondary email or mobile number to the logged-in user."""
    clean_id, id_type = detect_and_normalize_identifier(body.identifier)
    if not verify_verification_token(body.verification_token, clean_id, "link_contact"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token.",
        )

    # Check if identifier is already attached to another user
    existing_user, _, _ = find_user_by_identifier(clean_id, db)
    if existing_user and existing_user.id != user.id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This {id_type} is already linked to another account.",
        )

    if id_type == "email":
        user.email = clean_id
        user.is_email_verified = True
    else:
        user.phone_number = clean_id
        user.is_phone_verified = True

    db.commit()
    db.refresh(user)
    return user


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(current_user)):
    return user


@router.put("/me", response_model=UserOut)
def update_me(body: UserUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if body.full_name is not None:
        user.full_name = body.full_name.strip() or None
    db.commit()
    db.refresh(user)
    return user
