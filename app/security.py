"""Security helpers: field/biometric encryption, role decorators, and audit logging."""

from __future__ import annotations

import base64
import hashlib
import os
from functools import wraps
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from flask import abort, current_app, flash, has_request_context, redirect, request, url_for
from flask_login import current_user


def _resolve_fernet_key() -> bytes:
    """Resolve or persistently derive a valid 32-byte urlsafe base64 Fernet key."""
    env_key = (current_app.config.get("BIOMETRIC_ENCRYPTION_KEY") or "").strip()
    if env_key:
        try:
            Fernet(env_key.encode("utf-8"))
            return env_key.encode("utf-8")
        except (ValueError, TypeError) as exc:
            if current_app.config.get("IS_PRODUCTION") or current_app.config.get("IS_VERCEL"):
                raise RuntimeError("Invalid BIOMETRIC_ENCRYPTION_KEY format in production.") from exc

    # In testing or first local run, derive/persist key without touching read-only deployment dirs
    if current_app.config.get("TESTING"):
        digest = hashlib.sha256(
            current_app.config["SECRET_KEY"].encode("utf-8")
        ).digest()
        return base64.urlsafe_b64encode(digest)

    if current_app.config.get("IS_PRODUCTION") or current_app.config.get("IS_VERCEL"):
        raise RuntimeError(
            "BIOMETRIC_ENCRYPTION_KEY environment variable is required in production/serverless mode."
        )

    key_file = Path(current_app.instance_path) / ".biometric.key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    if key_file.exists():
        stored = key_file.read_bytes().strip()
        try:
            Fernet(stored)
            return stored
        except (ValueError, TypeError):
            pass

    generated = Fernet.generate_key()
    key_file.write_bytes(generated)
    try:
        os.chmod(key_file, 0o600)
    except OSError:
        pass
    return generated


def get_fernet() -> Fernet:
    """Return a Fernet cipher instance for encrypting sensitive biometric/PII fields."""
    return Fernet(_resolve_fernet_key())


def encrypt_text(plain: Optional[str]) -> Optional[str]:
    """Encrypt optional plaintext string; returns None if empty."""
    if plain is None:
        return None
    cleaned = plain.strip()
    if not cleaned:
        return None
    token = get_fernet().encrypt(cleaned.encode("utf-8"))
    return token.decode("utf-8")


def decrypt_text(cipher: Optional[str]) -> str:
    """Decrypt optional encrypted text; returns empty string on missing/invalid data."""
    if not cipher:
        return ""
    try:
        plain = get_fernet().decrypt(cipher.encode("utf-8"))
        return plain.decode("utf-8")
    except (InvalidToken, ValueError, TypeError):
        return ""


def encrypt_bytes(payload: bytes) -> bytes:
    """Encrypt raw bytes (such as serialized biometric templates)."""
    return get_fernet().encrypt(payload)


def decrypt_bytes(token: bytes) -> bytes:
    """Decrypt encrypted bytes back to original payload."""
    return get_fernet().decrypt(token)


def mask_email(email: str) -> str:
    """Mask email address for privacy in UI tables."""
    if not email or "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        masked = local[0] + "*"
    else:
        masked = local[:2] + "*" * min(4, len(local) - 2)
    return f"{masked}@{domain}"


def mask_phone(phone: str) -> str:
    """Mask phone number leaving only last 4 digits visible."""
    if not phone:
        return ""
    digits = phone.strip()
    if len(digits) <= 4:
        return "*" * len(digits)
    return "*" * (len(digits) - 4) + digits[-4:]


def admin_required(view_func):
    """Restrict access strictly to authenticated Administrators."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            return redirect(url_for("auth.login", next=request.path))
        if getattr(current_user, "role", None) != "admin":
            flash("Administrator privileges are required to access this page.", "danger")
            abort(403)
        return view_func(*args, **kwargs)

    return wrapped


def staff_required(view_func):
    """Restrict access to authenticated Administrators or active Teachers."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            return redirect(url_for("auth.login", next=request.path))
        if getattr(current_user, "role", None) not in ("admin", "teacher"):
            abort(403)
        if not getattr(current_user, "is_active", False):
            flash("Your account is deactivated. Please contact the school administrator.", "danger")
            abort(403)
        return view_func(*args, **kwargs)

    return wrapped


def student_registration_required(view_func):
    """Allow Administrators or Teachers explicitly authorized by an Administrator."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            return redirect(url_for("auth.login", next=request.path))
        role = getattr(current_user, "role", None)
        if role == "admin":
            return view_func(*args, **kwargs)
        if role == "teacher" and getattr(current_user, "can_register_students", False):
            return view_func(*args, **kwargs)
        flash(
            "Administrator authorization is required to register or edit student records.",
            "warning",
        )
        abort(403)

    return wrapped


def record_audit(
    action: str,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    details: Optional[str] = None,
    actor_role: Optional[str] = None,
    actor_id: Optional[int] = None,
    actor_username: Optional[str] = None,
) -> None:
    """Persist an administrative/security audit log entry in the current DB transaction."""
    from app.extensions import db
    from app.models import AuditLog

    if actor_role is None and has_request_context() and getattr(current_user, "is_authenticated", False):
        actor_role = getattr(current_user, "role", "unknown")
        actor_id = getattr(current_user, "id", None)
        actor_username = getattr(current_user, "username", "unknown")

    entry = AuditLog(
        actor_role=actor_role or "system",
        actor_id=actor_id,
        actor_username=actor_username or "system",
        action=action,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        details=details,
        ip_address=request.remote_addr if has_request_context() else None,
    )
    db.session.add(entry)


def get_permitted_class_section_scope(user=None) -> tuple[bool, set[int], set[int]]:
    """
    Determine class and section visibility for the current staff user.
    Returns (is_unrestricted, permitted_class_ids, permitted_section_ids).
    Administrators are unrestricted; teachers with assigned sections are strictly
    scoped to those classes/sections.
    """
    from app.models import Section

    target_user = user or current_user
    if not target_user or not getattr(target_user, "is_authenticated", False):
        return False, set(), set()

    role = getattr(target_user, "role", None)
    if role == "admin":
        return True, set(), set()

    if role == "teacher":
        assigned = Section.query.filter_by(class_teacher_id=target_user.id, is_active=True).all()
        if assigned:
            return False, {s.class_id for s in assigned}, {s.id for s in assigned}
        return True, set(), set()

    return False, set(), set()


def can_access_class_section(
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
    user=None,
) -> bool:
    """Verify whether the current staff user is permitted to access the given class/section."""
    unrestricted, class_ids, section_ids = get_permitted_class_section_scope(user=user)
    if unrestricted:
        return True
    if section_id is not None:
        if section_id not in section_ids:
            return False
    if class_id is not None:
        if class_id not in class_ids:
            return False
    return True
