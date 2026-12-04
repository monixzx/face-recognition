"""Application configuration for Shree Ratna Rajya Laxmi Secondary School."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
IS_VERCEL = os.environ.get("VERCEL") == "1" or bool(os.environ.get("VERCEL_ENV"))
IS_PRODUCTION = (
    IS_VERCEL
    or os.environ.get("FLASK_ENV", "").lower() == "production"
    or os.environ.get("APP_ENV", "").lower() == "production"
)

if not IS_VERCEL:
    load_dotenv(BASE_DIR / ".env")

INSTANCE_DIR = (
    Path(tempfile.gettempdir()) / "srrlss_instance"
    if IS_VERCEL
    else BASE_DIR / "instance"
)


def normalize_database_url(raw_url: str) -> str:
    """Normalize provider MySQL URLs (mysql:// -> mysql+pymysql://)."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("mysql://"):
        return "mysql+pymysql://" + cleaned[len("mysql://"):]
    return cleaned


def _default_sqlite_uri() -> str:
    INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
    db_path = INSTANCE_DIR / "attendance.db"
    return f"sqlite:///{db_path.as_posix()}"


def _resolve_database_uri() -> str:
    configured = normalize_database_url(os.environ.get("DATABASE_URL", ""))
    if configured:
        return configured
    if IS_PRODUCTION:
        # Never silently fall back to SQLite in production or serverless environments
        return ""
    return _default_sqlite_uri()


def _build_engine_options(db_uri: str) -> dict:
    """Configure SQLAlchemy engine pooling safely for SQLite vs serverless/traditional MySQL."""
    if db_uri.startswith("mysql"):
        connect_args: dict = {"connect_timeout": 10}
        ssl_ca = (os.environ.get("MYSQL_SSL_CA") or "").strip()
        if ssl_ca:
            connect_args["ssl"] = {"ca": ssl_ca}
        elif os.environ.get("MYSQL_SSL", "").lower() == "true":
            connect_args["ssl"] = {}

        return {
            "pool_pre_ping": True,
            "pool_recycle": 240 if IS_VERCEL else 300,
            "pool_size": 2 if IS_VERCEL else 5,
            "max_overflow": 3 if IS_VERCEL else 10,
            "pool_timeout": 10,
            "connect_args": connect_args,
        }
    return {"pool_pre_ping": True}


class Config:
    """Base configuration shared across environments."""

    SCHOOL_NAME = "Shree Ratna Rajya Laxmi Secondary School"
    APP_NAME = "Smart Face Recognition Attendance System"
    APP_SHORT_NAME = "Smart Attendance System"

    IS_VERCEL = IS_VERCEL
    IS_PRODUCTION = IS_PRODUCTION
    INSTANCE_DIR = str(INSTANCE_DIR)

    SECRET_KEY = os.environ.get("SECRET_KEY") or "dev-only-change-in-production-srrlss-key"
    BIOMETRIC_ENCRYPTION_KEY = os.environ.get("BIOMETRIC_ENCRYPTION_KEY", "")

    SQLALCHEMY_DATABASE_URI = _resolve_database_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = _build_engine_options(SQLALCHEMY_DATABASE_URI)

    # Session & cookie security
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = (
        os.environ.get("SESSION_COOKIE_SECURE", "true" if IS_PRODUCTION else "false").lower()
        == "true"
    )
    REMEMBER_COOKIE_HTTPONLY = True
    PERMANENT_SESSION_LIFETIME = 60 * 60 * 8  # 8 hours

    # Storage & Uploads
    BLOB_READ_WRITE_TOKEN = os.environ.get("BLOB_READ_WRITE_TOKEN", "").strip()
    UPLOAD_FOLDER = (
        str(Path(tempfile.gettempdir()) / "srrlss_uploads")
        if IS_VERCEL
        else str(BASE_DIR / "app" / "static" / "uploads" / "photos")
    )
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
    IS_VERCEL = False
    IS_PRODUCTION = False
    WTF_CSRF_ENABLED = False
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}
    SECRET_KEY = "test-secret-key"
    SESSION_COOKIE_SECURE = False
