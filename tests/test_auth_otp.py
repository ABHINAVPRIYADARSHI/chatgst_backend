import hashlib
import sys
import os
sys.path.insert(0, os.path.abspath("."))
import time
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, delete

from app.main import app
from app.db import get_db
from app.models import User, OtpVerification
from app.services.notifier import normalize_phone

client = TestClient(app)
V1 = "/api/v1"


def test_phone_normalization():
    assert normalize_phone("9876543210") == "+919876543210"
    assert normalize_phone("+919876543210") == "+919876543210"
    assert normalize_phone("09876543210") == "+919876543210"
    assert normalize_phone("+91 98765 43210") == "+919876543210"

    with pytest.raises(ValueError):
        normalize_phone("1234567890")  # does not start with 6,7,8,9
    with pytest.raises(ValueError):
        normalize_phone("98765")  # too short


def test_otp_flow_mobile_registration_and_login():
    db = next(get_db())
    test_mobile = "9988776655"
    normalized_mobile = "+919988776655"

    # Cleanup any previous test data
    db.execute(delete(User).where(User.phone_number == normalized_mobile))
    db.execute(delete(OtpVerification).where(OtpVerification.identifier == normalized_mobile))
    db.commit()

    # 1. Send OTP for registration
    send_res = client.post(f"{V1}/auth/otp/send", json={"identifier": test_mobile, "purpose": "register"})
    assert send_res.status_code == 200, send_res.text
    data = send_res.json()
    assert data["cooldown_seconds"] == 60
    assert data["identifier"] == normalized_mobile

    # 2. Resend within cooldown triggers 429
    resend_res = client.post(f"{V1}/auth/otp/send", json={"identifier": test_mobile, "purpose": "register"})
    assert resend_res.status_code == 429

    # 3. Retrieve the generated OTP from DB to simulate user receiving SMS
    otp_record = db.scalar(
        select(OtpVerification)
        .where(OtpVerification.identifier == normalized_mobile, OtpVerification.purpose == "register")
    )
    assert otp_record is not None

    # Brute-force simulation: verify code that doesn't match
    bad_verify = client.post(f"{V1}/auth/otp/verify", json={
        "identifier": test_mobile,
        "purpose": "register",
        "code": "000000"
    })
    assert bad_verify.status_code == 400
    assert "Invalid verification code" in bad_verify.json()["detail"]

    # In test, find the actual code by matching against hash
    found_code = None
    for candidate in range(100000, 1000000):
        c_str = str(candidate)
        h = hashlib.sha256((otp_record.salt + c_str).encode("utf-8")).hexdigest()
        if h == otp_record.otp_hash:
            found_code = c_str
            break

    assert found_code is not None, "Failed to match test OTP code"

    # 4. Verify correct OTP code
    good_verify = client.post(f"{V1}/auth/otp/verify", json={
        "identifier": test_mobile,
        "purpose": "register",
        "code": found_code
    })
    assert good_verify.status_code == 200
    v_token = good_verify.json()["verification_token"]
    assert v_token is not None

    # 5. Complete Registration with verified token
    reg_res = client.post(f"{V1}/auth/register", json={
        "identifier": test_mobile,
        "password": "StrongPassword123!",
        "verification_token": v_token,
        "full_name": "Test GST Advocate"
    })
    assert reg_res.status_code == 201
    auth_token = reg_res.json()["access_token"]
    assert auth_token is not None

    # 6. Check /me
    me_res = client.get(f"{V1}/auth/me", headers={"Authorization": f"Bearer {auth_token}"})
    assert me_res.status_code == 200
    user_info = me_res.json()
    assert user_info["phone_number"] == normalized_mobile
    assert user_info["is_phone_verified"] is True
    assert user_info["full_name"] == "Test GST Advocate"

    # 7. Login with Password
    login_pwd_res = client.post(f"{V1}/auth/login/password", json={
        "identifier": test_mobile,
        "password": "StrongPassword123!"
    })
    assert login_pwd_res.status_code == 200
    assert "access_token" in login_pwd_res.json()

    # Wrong password fails
    wrong_pwd_res = client.post(f"{V1}/auth/login/password", json={
        "identifier": test_mobile,
        "password": "WrongPassword!"
    })
    assert wrong_pwd_res.status_code == 401

    # Cleanup test user
    db.execute(delete(User).where(User.phone_number == normalized_mobile))
    db.commit()
    print("ALL AUTH OTP TESTS PASSED SUCCESSFULLY!")


def test_otp_flow_email_registration_and_login():
    db = next(get_db())
    test_email = "delivered@resend.dev"

    # Cleanup
    db.execute(delete(User).where(User.email == test_email))
    db.execute(delete(OtpVerification).where(OtpVerification.identifier == test_email))
    db.commit()

    # 1. Send OTP for registration
    send_res = client.post(f"{V1}/auth/otp/send", json={"identifier": test_email, "purpose": "register"})
    assert send_res.status_code == 200
    assert send_res.json()["identifier_type"] == "email"

    # 2. Get code from DB
    otp_record = db.scalar(
        select(OtpVerification)
        .where(OtpVerification.identifier == test_email, OtpVerification.purpose == "register")
    )
    assert otp_record is not None

    found_code = None
    for candidate in range(0, 1000000):
        c_str = f"{candidate:06d}"
        h = hashlib.sha256((otp_record.salt + c_str).encode("utf-8")).hexdigest()
        if h == otp_record.otp_hash:
            found_code = c_str
            break

    assert found_code is not None

    # 3. Verify OTP
    verify_res = client.post(f"{V1}/auth/otp/verify", json={
        "identifier": test_email,
        "purpose": "register",
        "code": found_code
    })
    assert verify_res.status_code == 200
    v_token = verify_res.json()["verification_token"]

    # 4. Register
    reg_res = client.post(f"{V1}/auth/register", json={
        "identifier": test_email,
        "password": "EmailPassword123!",
        "verification_token": v_token,
        "full_name": "Sharma & Associates"
    })
    assert reg_res.status_code == 201

    # 5. Send login OTP
    login_send = client.post(f"{V1}/auth/otp/send", json={"identifier": test_email, "purpose": "login"})
    assert login_send.status_code == 200

    login_record = db.scalar(
        select(OtpVerification)
        .where(OtpVerification.identifier == test_email, OtpVerification.purpose == "login")
    )
    for candidate in range(0, 1000000):
        c_str = f"{candidate:06d}"
        if hashlib.sha256((login_record.salt + c_str).encode("utf-8")).hexdigest() == login_record.otp_hash:
            found_code = c_str
            break

    # 6. Login via OTP
    login_otp_res = client.post(f"{V1}/auth/login/otp", json={
        "identifier": test_email,
        "code": found_code
    })
    assert login_otp_res.status_code == 200
    assert "access_token" in login_otp_res.json()

    # Cleanup
    db.execute(delete(User).where(User.email == test_email))
    db.commit()
    print("EMAIL REGISTRATION AND OTP LOGIN TEST PASSED!")


if __name__ == "__main__":
    print("Testing phone normalization...")
    test_phone_normalization()
    print("Testing OTP generation, verification, registration, and login (Mobile)...")
    test_otp_flow_mobile_registration_and_login()
    print("Testing OTP generation, verification, registration, and login (Email)...")
    test_otp_flow_email_registration_and_login()
    print("SUCCESS: 100% End-to-end tests completed!")
