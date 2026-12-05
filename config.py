"""Application configuration for Shree Ratna Rajya Laxmi Secondary School."""

from __future__ import annotations

import os
import ssl
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from dotenv import load_dotenv

try:
    import certifi
except ImportError:  # pragma: no cover - optional fallback to OS CA bundle
    certifi = None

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

_MYSQL_SSL_QUERY_KEYS = {
    "ssl",
    "ssl_ca",
    "ssl-ca",
    "ssl_mode",
    "ssl-mode",
    "ssl_verify_cert",
    "ssl-verify-cert",
    "ssl_verify_identity",
    "ssl-verify-identity",
    "tls",
}


def redact_database_url(raw_url: str) -> str:
    """Return a log-safe database URL with any embedded password masked."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("sqlite:"):
        return cleaned
    parts = urlsplit(cleaned)
    if not parts.netloc or "@" not in parts.netloc:
        return cleaned
    userinfo, hostinfo = parts.netloc.rsplit("@", 1)
    if ":" in userinfo:
        user, _ = userinfo.split(":", 1)
        safe_netloc = f"{user}:***@{hostinfo}"
    else:
        safe_netloc = f"***@{hostinfo}"
    return urlunsplit((parts.scheme, safe_netloc, parts.path, parts.query, ""))


def _extract_mysql_ssl_hints(raw_url: str) -> tuple[bool, str, bool]:
    """
    Inspect a raw MySQL/TiDB URL for TLS requirements without decoding credentials.
    Returns (requires_tls, url_ca_path, explicit_disable).
    """
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return False, "", False

    parts = urlsplit(cleaned)
    hostname = (parts.hostname or "").lower()
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)

    requires_tls = hostname.endswith(".tidbcloud.com")
    explicit_disable = False
    url_ca_path = ""

    for key, val in query_pairs:
        k = key.lower()
        v = (val or "").strip()
        vl = v.lower()
        if k in ("ssl_ca", "ssl-ca") and v:
            url_ca_path = v
            requires_tls = True
        elif k in ("ssl_mode", "ssl-mode"):
            if vl in ("disabled", "false", "0", "off"):
                explicit_disable = True
            elif vl:
                requires_tls = True
        elif k in ("ssl", "tls", "ssl_verify_cert", "ssl-verify-cert", "ssl_verify_identity", "ssl-verify-identity"):
            if vl in ("false", "0", "off", "disabled"):
                explicit_disable = True
            elif vl in ("true", "1", "on", "required", "verify_ca", "verify_identity", ""):
                requires_tls = True

    return requires_tls, url_ca_path, explicit_disable


def normalize_database_url(raw_url: str) -> str:
    """
    Normalize provider MySQL/TiDB URLs for SQLAlchemy + PyMySQL:
    - Rewrites mysql:// -> mysql+pymysql://
    - Preserves URL-encoded credentials verbatim (never unquotes/re-encodes netloc)
    - Removes SSL query keys handled via connect_args SSLContext (avoids PyMySQL TypeError)
    - Ensures charset=utf8mb4 for MySQL/TiDB connections
    """
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("mysql://"):
        cleaned = "mysql+pymysql://" + cleaned[len("mysql://"):]
    if not cleaned.startswith("mysql"):
        return cleaned

    parts = urlsplit(cleaned)
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _MYSQL_SSL_QUERY_KEYS
    ]
    if not any(k.lower() == "charset" for k, _ in filtered_query):
        filtered_query.append(("charset", "utf8mb4"))

    return urlunsplit((
        parts.scheme,
        parts.netloc,
        parts.path,
        urlencode(filtered_query),
        "",
    ))


def _default_sqlite_uri() -> str:
    INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
    db_path = INSTANCE_DIR / "attendance.db"
    return f"sqlite:///{db_path.as_posix()}"


def _resolve_raw_database_url() -> str:
    return (os.environ.get("DATABASE_URL") or "").strip()


def _resolve_database_uri() -> str:
    configured = normalize_database_url(_resolve_raw_database_url())
    if configured:
        return configured
    if IS_PRODUCTION:
        # Never silently fall back to SQLite in production or serverless environments
        return ""
    return _default_sqlite_uri()


def _create_mysql_ssl_context(ca_path: str = "", strict_ca_path: bool = False) -> ssl.SSLContext:
    """Create a strict TLS SSLContext with hostname and certificate verification."""
    resolved_ca: str | None = None
    cleaned_ca = (ca_path or "").strip()
    if cleaned_ca:
        if Path(cleaned_ca).is_file():
            resolved_ca = cleaned_ca
        elif strict_ca_path:
            raise RuntimeError(
                f"Configured MYSQL_SSL_CA certificate file does not exist: {cleaned_ca}"
            )

    if resolved_ca is None and certifi is not None:
        certifi_ca = certifi.where()
        if certifi_ca and Path(certifi_ca).is_file():
            resolved_ca = certifi_ca

    ctx = ssl.create_default_context(cafile=resolved_ca)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def _build_engine_options(db_uri: str, raw_url: str = "") -> dict:
    """Configure SQLAlchemy engine pooling and TLS safely for SQLite vs MySQL/TiDB."""
    if db_uri.startswith("mysql"):
        connect_args: dict = {
            "connect_timeout": 10,
            "charset": "utf8mb4",
        }
        source_url = raw_url or db_uri
        url_requires_tls, url_ca_path, url_explicit_disable = _extract_mysql_ssl_hints(source_url)
        env_ssl_ca = (os.environ.get("MYSQL_SSL_CA") or "").strip()
        env_ssl_flag = (os.environ.get("MYSQL_SSL") or "").strip().lower()

        if env_ssl_ca:
            connect_args["ssl"] = _create_mysql_ssl_context(env_ssl_ca, strict_ca_path=True)
        elif env_ssl_flag == "true" or url_requires_tls or (
            IS_PRODUCTION and env_ssl_flag != "false" and not url_explicit_disable
        ):
            connect_args["ssl"] = _create_mysql_ssl_context(url_ca_path, strict_ca_path=False)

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
    SQLALCHEMY_ENGINE_OPTIONS = _build_engine_options(
        SQLALCHEMY_DATABASE_URI, raw_url=_resolve_raw_database_url()
    )

    # Session & cookie security
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = (
        os.environ.get("SESSION_COOKIE_SECURE", "true" if IS_PRODUCTION else "false").lower()
        == "true"
    )
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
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
    APP_TIMEZONE = os.environ.get("APP_TIMEZONE", "Asia/Kathmandu")
    STANDARD_SECTIONS = ("A", "B", "C")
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
