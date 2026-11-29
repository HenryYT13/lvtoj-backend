from datetime import datetime, timedelta
import hashlib
import io
import json
import logging
import secrets
from typing import List, Optional, Tuple

import pyotp
import qrcode
import qrcode.image.svg
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .models import TwoFactorCode, User

logger = logging.getLogger("LVTOJ.2FA")


def _hash_code(code: str) -> str:
    """Hash a verification or backup code with SHA-256."""
    return hashlib.sha256(code.strip().upper().encode("utf-8")).hexdigest()


def generate_totp_setup(username: str) -> Tuple[str, str, str]:
    """Generate a random base32 TOTP secret, otpauth provisioning URL, and SVG QR code."""
    secret = pyotp.random_base32()
    totp = pyotp.TOTP(secret)
    provisioning_uri = totp.provisioning_uri(name=username, issuer_name="LVTOJ")

    qr = qrcode.QRCode(
        version=1,
        box_size=10,
        border=2,
        image_factory=qrcode.image.svg.SvgPathImage,
    )
    qr.add_data(provisioning_uri)
    qr.make(fit=True)
    img = qr.make_image()

    buf = io.BytesIO()
    img.save(buf)
    svg_str = buf.getvalue().decode("utf-8")
    return secret, provisioning_uri, svg_str


def verify_totp_code(secret: str, code: str) -> bool:
    """Verify a 6-digit TOTP code against a secret with 30s clock drift tolerance."""
    if not secret or not code:
        return False
    try:
        clean_code = str(code).strip().replace(" ", "").replace("-", "")
        totp = pyotp.TOTP(secret)
        return bool(totp.verify(clean_code, valid_window=1))
    except Exception as e:
        logger.warning(f"[TOTP verify error] {e}")
        return False


def generate_backup_codes(count: int = 8) -> Tuple[List[str], str]:
    """Generate random single-use backup recovery codes.
    
    Returns (plain_codes, json_encoded_hashes).
    """
    plain_codes: List[str] = []
    hashed_codes: List[str] = []
    for _ in range(count):
        # 8-character alphanumeric code, formatted as XXXX-XXXX for readability
        part1 = secrets.token_hex(2).upper()
        part2 = secrets.token_hex(2).upper()
        plain = f"{part1}-{part2}"
        plain_codes.append(plain)
        hashed_codes.append(_hash_code(plain.replace("-", "")))
    return plain_codes, json.dumps(hashed_codes)


def verify_and_consume_backup_code(user: User, code: str, db: Session) -> bool:
    """Verify an emergency backup code and consume it if valid."""
    raw = getattr(user, "two_factor_backup_codes", None)
    if not raw:
        return False
    try:
        stored_hashes = json.loads(raw)
        if not isinstance(stored_hashes, list) or not stored_hashes:
            return False
    except Exception:
        return False

    clean_code = code.strip().replace("-", "").replace(" ", "").upper()
    target_hash = _hash_code(clean_code)

    if target_hash in stored_hashes:
        stored_hashes.remove(target_hash)
        user.two_factor_backup_codes = json.dumps(stored_hashes)
        db.commit()
        logger.info(f"[2FA] Consumed 1 backup code for user_id={user.id}. Remaining: {len(stored_hashes)}")
        return True
    return False


def get_remaining_backup_codes_count(user: User) -> int:
    """Return count of remaining unused backup codes."""
    raw = getattr(user, "two_factor_backup_codes", None)
    if not raw:
        return 0
    try:
        stored = json.loads(raw)
        return len(stored) if isinstance(stored, list) else 0
    except Exception:
        return 0


def generate_and_save_otp(user_id: int, db: Session, channel: str = "zalo", expire_minutes: int = 5) -> str:
    """Generate a 6-digit numeric OTP and save to DB."""
    # Delete any existing unexpired codes for this user and channel
    db.execute(delete(TwoFactorCode).where(TwoFactorCode.user_id == user_id, TwoFactorCode.channel == channel))

    # Generate 6 digits (100000 - 999999)
    plain_code = f"{secrets.randbelow(900000) + 100000}"
    code_hash = _hash_code(plain_code)
    expires_at = datetime.utcnow() + timedelta(minutes=expire_minutes)

    db.add(TwoFactorCode(user_id=user_id, code_hash=code_hash, channel=channel, expires_at=expires_at))
    db.commit()
    return plain_code


def verify_and_consume_otp(user_id: int, code: str, db: Session, channel: Optional[str] = None) -> bool:
    """Verify numeric OTP and delete it if valid."""
    clean_code = str(code).strip().replace(" ", "").replace("-", "")
    target_hash = _hash_code(clean_code)
    now = datetime.utcnow()

    query = select(TwoFactorCode).where(
        TwoFactorCode.user_id == user_id,
        TwoFactorCode.code_hash == target_hash,
        TwoFactorCode.expires_at > now,
    )
    if channel:
        query = query.where(TwoFactorCode.channel == channel)

    record = db.scalar(query)
    if record:
        db.delete(record)
        db.commit()
        return True
    return False
