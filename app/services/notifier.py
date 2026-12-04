import logging
import re
import httpx
from app.core.config import get_settings
from app.core.logging import log_service

logger = logging.getLogger("chatgst.services.notifier")


def normalize_phone(phone: str) -> str:
    """Normalizes phone number to standard Indian 10-digit format (or with +91 prefix)."""
    digits = re.sub(r"\D", "", phone)
    if digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    if len(digits) != 10 or digits[0] not in "6789":
        raise ValueError("Invalid Indian mobile number. Must be 10 digits starting with 6, 7, 8, or 9.")
    return f"+91{digits}"


def get_10_digit_phone(normalized_phone: str) -> str:
    """Extracts 10-digit number from normalized +91XXXXXXXXXX."""
    digits = re.sub(r"\D", "", normalized_phone)
    if digits.startswith("91") and len(digits) == 12:
        return digits[2:]
    return digits


@log_service("chatgst.services.notifier")
async def send_sms_otp(phone: str, otp: str, purpose: str = "login") -> bool:
    """Sends OTP via SMS using OTP Flow (otpflow.in - Zero DLT / No KYC) or dev mock."""
    settings = get_settings()
    normalized = normalize_phone(phone)
    phone_10_digit = get_10_digit_phone(normalized)

    # 1. OTP Flow (https://otpflow.in - No DLT / No KYC required)
    if settings.OTPFLOW_API_KEY:
        auth_header = settings.OTPFLOW_API_KEY.strip()
        if not auth_header.lower().startswith("bearer "):
            auth_header = f"Bearer {auth_header}"

        url = "https://otpflow.in/send-otp"
        headers = {
            "Authorization": auth_header,
            "Content-Type": "application/json",
        }
        payload = {
            "number": phone_10_digit,
            "purpose": purpose or "login",
            "ttl": 5,
            "otp": str(otp),
        }

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, headers=headers, json=payload)
                data = resp.json()
                if resp.status_code in (200, 201) and (data.get("success") is True or "otp_id" in data):
                    logger.info(f"OTP Flow SMS sent successfully to {normalized} (cost: {data.get('cost')})")
                    return True
                else:
                    logger.error(f"OTP Flow error for {normalized}: {data}")
                    if not settings.is_prod:
                        print(f"\n{'='*50}\n[OTP FLOW GATEWAY FALLBACK]\nOTP Flow returned: {data}\nUse this OTP for testing: {otp}\n{'='*50}", flush=True)
                        return True
                    return False
        except Exception as e:
            logger.error(f"Failed to send SMS via OTP Flow: {e}")
            if not settings.is_prod:
                print(f"\n{'='*50}\n[DEV SMS OTP EXCEPTION FALLBACK] Code for {normalized}: {otp}\n{'='*50}", flush=True)
                return True
            return False

    # 2. Fallback: Dev stdout logging
    if not settings.is_prod:
        logger.warning("[DEV SMS OTP] Mobile: %s | Code: %s", normalized, otp)
        print(f"\n{'='*50}\n[DEV SMS OTP] Mobile: {normalized} | Code: {otp}\n{'='*50}", flush=True)
        return True
    logger.error("SMS OTP not sent in production: OTPFLOW_API_KEY is not configured")
    return False


@log_service("chatgst.services.notifier")
async def send_email_otp(email: str, otp: str) -> bool:
    """Sends OTP via Resend API. Falls back to stdout logging if API key is not configured."""
    settings = get_settings()
    clean_email = email.strip().lower()

    if not settings.RESEND_API_KEY:
        if not settings.is_prod:
            logger.warning("[DEV EMAIL OTP] Email: %s | Code: %s", clean_email, otp)
            print(f"\n{'='*50}\n[DEV EMAIL OTP] Email: {clean_email} | Code: {otp}\n{'='*50}", flush=True)
            return True
        logger.error("Email OTP not sent in production: RESEND_API_KEY is not configured")
        return False

    url = "https://api.resend.com/emails"
    headers = {
        "Authorization": f"Bearer {settings.RESEND_API_KEY}",
        "Content-Type": "application/json",
    }

    html_content = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0b0f19; color: #f3f4f6; padding: 24px; }}
    .card {{ max-width: 440px; margin: 0 auto; background: #111827; border: 1px solid #1f2937; border-radius: 12px; padding: 32px; box-shadow: 0 4px 20px rgba(0,0,0,0.5); }}
    .badge {{ display: inline-block; padding: 4px 10px; background: rgba(59, 130, 246, 0.15); color: #60a5fa; border-radius: 6px; font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.5px; }}
    .code-box {{ margin: 24px 0; padding: 18px; background: #1f2937; border-radius: 8px; text-align: center; font-size: 32px; font-weight: 700; letter-spacing: 8px; color: #38bdf8; font-family: monospace; border: 1px dashed #374151; }}
    .muted {{ color: #9ca3af; font-size: 13px; line-height: 1.5; }}
    .footer {{ margin-top: 24px; border-top: 1px solid #1f2937; padding-top: 16px; font-size: 12px; color: #6b7280; text-align: center; }}
  </style>
</head>
<body>
  <div class="card">
    <span class="badge">ChatGST Security</span>
    <h2 style="margin: 16px 0 8px; color: #ffffff;">Verification Code</h2>
    <p class="muted">Use the following one-time password (OTP) to verify your ChatGST account. This code is valid for 5 minutes.</p>
    <div class="code-box">{otp}</div>
    <p class="muted">If you did not request this verification code, please disregard this email.</p>
    <div class="footer">
      ChatGST &bull; GST Law & Tax AI Assistant
    </div>
  </div>
</body>
</html>"""

    payload = {
        "from": settings.EMAIL_FROM,
        "to": [clean_email],
        "subject": f"{otp} is your ChatGST verification code",
        "html": html_content,
        "text": f"Your ChatGST verification code is: {otp}. This code is valid for 5 minutes.",
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code in (200, 201):
                logger.info(f"Resend OTP sent successfully to {clean_email}")
                return True
            else:
                logger.error(f"Resend error for {clean_email} ({resp.status_code}): {resp.text}")
                if not settings.is_prod:
                    print(f"\n{'='*50}\n[RESEND GATEWAY ERROR FALLBACK]\nResend returned: {resp.text}\nUse this OTP for testing: {otp}\n{'='*50}", flush=True)
                    return True
                return False
    except Exception as e:
        logger.error(f"Failed to send email via Resend: {e}")
        if not settings.is_prod:
            print(f"\n{'='*50}\n[DEV EMAIL OTP EXCEPTION FALLBACK] Code for {clean_email}: {otp}\n{'='*50}", flush=True)
            return True
        return False
