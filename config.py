"""Application configuration for Shree Ratna Rajya Laxmi Secondary School."""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
INSTANCE_DIR.mkdir(parents=True, exist_ok=True)

load_dotenv(BASE_DIR / ".env")


def _default_sqlite_uri() -> str:
    db_path = INSTANCE_DIR / "attendance.db"
    return f"sqlite:///{db_path.as_posix()}"


class Config:
    """Base configuration shared across environments."""

    SCHOOL_NAME = "Shree Ratna Rajya Laxmi Secondary School"
    APP_NAME = "Smart Face Recognition Attendance System"
    APP_SHORT_NAME = "Smart Attendance System"

    SECRET_KEY = os.environ.get("SECRET_KEY") or "dev-only-change-in-production-srrlss-key"
    BIOMETRIC_ENCRYPTION_KEY = os.environ.get("BIOMETRIC_ENCRYPTION_KEY", "")

    SQLALCHEMY_DATABASE_URI = os.environ.get("DATABASE_URL") or _default_sqlite_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
    }

    # Session & cookie security
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "false").lower() == "true"
    REMEMBER_COOKIE_HTTPONLY = True
    PERMANENT_SESSION_LIFETIME = 60 * 60 * 8  # 8 hours

    # Uploads
    UPLOAD_FOLDER = str(BASE_DIR / "app" / "static" / "uploads" / "photos")
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024  # 5 MB max upload
    ALLOWED_PHOTO_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}

    # Face recognition settings
    FACE_CONFIDENCE_AUTO_THRESHOLD = float(
        os.environ.get("FACE_CONFIDENCE_AUTO_THRESHOLD", "0.74")
    )
    FACE_CONFIDENCE_REVIEW_THRESHOLD = float(
        os.environ.get("FACE_CONFIDENCE_REVIEW_THRESHOLD", "0.58")
    )
    LATE_ARRIVAL_CUTOFF_TIME = os.environ.get("LATE_ARRIVAL_CUTOFF_TIME", "09:15")
    DATA_RETENTION_DAYS = int(os.environ.get("DATA_RETENTION_DAYS", "1095"))

    # CSRF
    WTF_CSRF_TIME_LIMIT = 3600


class TestingConfig(Config):
    """Isolated in-memory/temp configuration for automated tests."""

    TESTING = True
    WTF_CSRF_ENABLED = False
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
