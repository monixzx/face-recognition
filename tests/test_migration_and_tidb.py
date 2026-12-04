"""Focused regression tests for TiDB/MySQL TLS config, Blob SSRF checks, and SQLite-to-MySQL migration."""

from __future__ import annotations

import hashlib
import sqlite3
import ssl
from datetime import date, datetime, time
from pathlib import Path

import pytest

from config import (
    _build_engine_options,
    normalize_database_url,
    redact_database_url,
)
from scripts.migrate_sqlite_to_mysql import (
    _coerce_value_for_column,
    compute_row_digest,
    compute_table_digest,
    create_sqlite_backup,
    inspect_sqlite_source,
    main as migrate_cli_main,
    open_sqlite_readonly,
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Pure-Python unit tests (runnable even without native C extensions)
# ---------------------------------------------------------------------------

def test_normalize_and_redact_tidb_database_url():
    raw = (
        "mysql://user.prefix:p%40ss%3A123%2Fabc@gateway01.us-east-1.prod.aws.tidbcloud.com:4000/"
        "srrlss_attendance?ssl-mode=REQUIRED&ssl_ca=/etc/ssl/cert.pem&ssl_verify_cert=true&ssl_verify_identity=true"
    )
    normalized = normalize_database_url(raw)
    assert normalized.startswith("mysql+pymysql://user.prefix:p%40ss%3A123%2Fabc@gateway01.us-east-1.prod.aws.tidbcloud.com:4000/srrlss_attendance")
    assert "charset=utf8mb4" in normalized
    assert "ssl-mode" not in normalized
    assert "ssl_ca" not in normalized
    assert "ssl_verify_cert" not in normalized

    redacted = redact_database_url(raw)
    assert "p%40ss%3A123%2Fabc" not in redacted
    assert "user.prefix:***@" in redacted
    assert "gateway01.us-east-1.prod.aws.tidbcloud.com:4000" in redacted

    assert redact_database_url("sqlite:///instance/attendance.db") == "sqlite:///instance/attendance.db"


def test_mysql_engine_options_enforce_strict_tls_for_tidb(monkeypatch, tmp_path):
    monkeypatch.delenv("MYSQL_SSL", raising=False)
    monkeypatch.delenv("MYSQL_SSL_CA", raising=False)

    raw_tidb = "mysql+pymysql://u:p@gateway01.ap-southeast-1.prod.aws.tidbcloud.com:4000/srrlss_attendance"
    opts = _build_engine_options(normalize_database_url(raw_tidb), raw_url=raw_tidb)
    assert opts["pool_pre_ping"] is True
    assert opts["connect_args"]["charset"] == "utf8mb4"
    ssl_ctx = opts["connect_args"].get("ssl")
    assert isinstance(ssl_ctx, ssl.SSLContext)
    assert ssl_ctx.verify_mode == ssl.CERT_REQUIRED
    assert ssl_ctx.check_hostname is True

    # Nonexistent explicit MYSQL_SSL_CA must fail loudly instead of silently downgrading TLS
    monkeypatch.setenv("MYSQL_SSL_CA", str(tmp_path / "missing-ca.pem"))
    with pytest.raises(RuntimeError, match="MYSQL_SSL_CA"):
        _build_engine_options(normalize_database_url(raw_tidb), raw_url=raw_tidb)

    # SQLite backend keeps lightweight options
    monkeypatch.delenv("MYSQL_SSL_CA", raising=False)
    assert _build_engine_options("sqlite:///instance/attendance.db") == {"pool_pre_ping": True}


def test_storage_service_blob_url_allowlist():
    from app.services.storage_service import _is_allowed_blob_url

    assert _is_allowed_blob_url("https://abc123.public.blob.vercel-storage.com/student-photos/x.jpg") is True
    assert _is_allowed_blob_url("https://blob.vercel-storage.com/student-photos/x.jpg") is True
    assert _is_allowed_blob_url("http://abc123.public.blob.vercel-storage.com/student-photos/x.jpg") is False
    assert _is_allowed_blob_url("https://evil.example.com/student-photos/x.jpg") is False
    assert _is_allowed_blob_url("https://169.254.169.254/latest/meta-data/") is False


def test_migration_value_coercion_and_sanitized_digests():
    assert _coerce_value_for_column(1, "BOOLEAN") is True
    assert _coerce_value_for_column(0, "BOOLEAN") is False
    assert _coerce_value_for_column("2026-12-04", "DATE") == date(2026, 12, 4)
    assert _coerce_value_for_column("2026-12-04 08:55:12", "DATETIME") == datetime(2026, 12, 4, 8, 55, 12)
    assert _coerce_value_for_column("08:55:12", "TIME") == time(8, 55, 12)
    assert _coerce_value_for_column(b"encrypted-blob", "LARGEBINARY") == b"encrypted-blob"
    assert _coerce_value_for_column(None, "DATETIME") is None

    row = {"id": 1, "gmail_encrypted": "gAAAAABsecret", "is_active": True}
    d1 = compute_row_digest(row, ("id", "gmail_encrypted", "is_active"))
    d2 = compute_row_digest({"id": 1, "gmail_encrypted": "gAAAAABsecret", "is_active": True}, ("id", "gmail_encrypted", "is_active"))
    assert d1 == d2
    assert "gAAAAABsecret" not in d1
    assert compute_table_digest({1: d1}) == compute_table_digest({1: d2})


def test_sqlite_readonly_inspection_and_atomic_backup(tmp_path):
    src_db = tmp_path / "sample.db"
    with sqlite3.connect(str(src_db)) as conn:
        conn.execute("CREATE TABLE admins (id INTEGER PRIMARY KEY, username VARCHAR(64) NOT NULL)")
        conn.execute("INSERT INTO admins (id, username) VALUES (1, 'admin')")
        conn.commit()

    before_hash = _sha256_file(src_db)
    backup_path = create_sqlite_backup(src_db, tmp_path / "backups")
    assert backup_path.is_file()

    ro_conn = open_sqlite_readonly(src_db)
    try:
        info = inspect_sqlite_source(ro_conn)
        assert info["integrity_check"] == ["ok"]
        assert info["foreign_key_violations_count"] == 0
        assert info["tables"]["admins"]["row_count"] == 1
        # Verify strictly read-only mode rejects writes
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("DELETE FROM admins")
    finally:
        ro_conn.close()

    # Original SQLite DB must be bit-for-bit untouched
    assert _sha256_file(src_db) == before_hash


def test_migration_cli_requires_explicit_args_and_blocks_sqlite_target(tmp_path):
    assert migrate_cli_main([]) == 2
    assert migrate_cli_main(["--source-sqlite", str(tmp_path / "a.db")]) == 2

    src_db = tmp_path / "src.db"
    sqlite3.connect(str(src_db)).close()
    # Refuses SQLite target unless --allow-sqlite-target is explicitly supplied
    rc = migrate_cli_main([
        "--source-sqlite", str(src_db),
        "--target-url", f"sqlite:///{(tmp_path / 'dst.db').as_posix()}",
    ])
    assert rc == 1


# ---------------------------------------------------------------------------
# Full SQLAlchemy / Cryptography / Flask integration tests
# (Require native extensions for cryptography & sqlalchemy)
# ---------------------------------------------------------------------------

def test_mysql_ddl_uses_mediumblob_and_proxyfix_and_full_migration_idempotency(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from sqlalchemy.dialects import mysql
    from sqlalchemy.schema import CreateTable
    from werkzeug.middleware.proxy_fix import ProxyFix

    from app import create_app
    from app.extensions import db
    from app.models import FaceTemplate, Student
    from app.services.seed_service import seed_demo_data
    from config import Config
    from scripts.migrate_sqlite_to_mysql import run_migration

    # 1) Verify MySQL DDL emits MEDIUMBLOB for FaceTemplate.encrypted_template
    ddl = str(CreateTable(FaceTemplate.__table__).compile(dialect=mysql.dialect()))
    assert "MEDIUMBLOB" in ddl.upper()

    # 2) Verify production app mounts ProxyFix and rejects placeholder secrets
    fernet_key = Fernet.generate_key().decode("utf-8")

    class PlaceholderSecretProd(Config):
        TESTING = False
        IS_VERCEL = True
        IS_PRODUCTION = True
        SQLALCHEMY_DATABASE_URI = "mysql+pymysql://u:p@gateway01.us-east-1.prod.aws.tidbcloud.com:4000/att?charset=utf8mb4"
        SECRET_KEY = "replace-with-a-strong-random-hex-secret-key"
        BIOMETRIC_ENCRYPTION_KEY = fernet_key

    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app(PlaceholderSecretProd)

    class ValidVercelProd(Config):
        TESTING = False
        IS_VERCEL = True
        IS_PRODUCTION = True
        SQLALCHEMY_DATABASE_URI = "mysql+pymysql://u:p@gateway01.us-east-1.prod.aws.tidbcloud.com:4000/att?charset=utf8mb4"
        SQLALCHEMY_ENGINE_OPTIONS = _build_engine_options(
            "mysql+pymysql://u:p@gateway01.us-east-1.prod.aws.tidbcloud.com:4000/att?charset=utf8mb4"
        )
        SECRET_KEY = "real-random-production-secret-key-hex"
        BIOMETRIC_ENCRYPTION_KEY = fernet_key

    vercel_app = create_app(ValidVercelProd)
    assert isinstance(vercel_app.wsgi_app, ProxyFix)

    # 3) Build a seeded source SQLite DB with encrypted student contacts & original Fernet key
    src_db = tmp_path / "source_attendance.db"
    dst_db = tmp_path / "target_migrated.db"
    key_file = tmp_path / ".biometric.key"
    key_file.write_text(fernet_key, encoding="utf-8")

    class SourceSeedConfig(Config):
        TESTING = False
        SKIP_STARTUP_MIGRATIONS = True
        IS_VERCEL = False
        IS_PRODUCTION = False
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{src_db.as_posix()}"
        SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}
        BIOMETRIC_ENCRYPTION_KEY = fernet_key

    src_app = create_app(SourceSeedConfig)
    with src_app.app_context():
        db.create_all()
        seed_demo_data(create_sample_records=True)
        expected_student_count = Student.query.count()
        expected_first_gmail = Student.query.order_by(Student.id.asc()).first().gmail

    src_hash_before = _sha256_file(src_db)
    monkeypatch.delenv("BIOMETRIC_ENCRYPTION_KEY", raising=False)

    # 4) Run migration (1st pass) -> must transfer all rows and pass validation
    report1 = run_migration(
        source_sqlite=src_db,
        target_url=f"sqlite:///{dst_db.as_posix()}",
        backup_dir=tmp_path / "backups",
        biometric_key_file=key_file,
        dry_run=False,
        allow_sqlite_target=True,
    )
    assert report1["validation_passed"] is True
    assert report1["biometric_key_check"]["status"] == "VERIFIED"
    assert report1["tables"]["students"]["inserted"] == expected_student_count
    assert report1["tables"]["students"]["digest_match"] is True
    assert report1["foreign_key_violations"] == []
    assert _sha256_file(src_db) == src_hash_before  # Source DB untouched!

    # 5) Run migration (2nd pass) -> must be 100% idempotent (0 inserted, all skipped)
    report2 = run_migration(
        source_sqlite=src_db,
        target_url=f"sqlite:///{dst_db.as_posix()}",
        backup_dir=tmp_path / "backups",
        biometric_key_file=key_file,
        dry_run=False,
        allow_sqlite_target=True,
    )
    assert report2["validation_passed"] is True
    assert report2["tables"]["students"]["inserted"] == 0
    assert report2["tables"]["students"]["skipped_identical"] == expected_student_count

    # 6) Verify migrated encrypted student data decrypts identically with original key
    class VerifyTargetConfig(Config):
        TESTING = False
        SKIP_STARTUP_MIGRATIONS = True
        IS_VERCEL = False
        IS_PRODUCTION = False
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{dst_db.as_posix()}"
        SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}
        BIOMETRIC_ENCRYPTION_KEY = fernet_key

    verify_app = create_app(VerifyTargetConfig)
    with verify_app.app_context():
        assert Student.query.count() == expected_student_count
        assert Student.query.order_by(Student.id.asc()).first().gmail == expected_first_gmail
