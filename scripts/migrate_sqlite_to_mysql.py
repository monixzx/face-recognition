#!/usr/bin/env python3
"""Safe, repeatable, read-only-source SQLite to MySQL/TiDB migration utility.

Features:
- Requires explicit source SQLite path and destination database URL.
- Opens the source SQLite database strictly in read-only URI mode (?mode=ro).
- Creates an atomic backup of the source SQLite database before migration.
- Inspects source tables, columns, indexes, and foreign-key integrity.
- Initializes destination schema via the actual application SQLAlchemy models
  and additive migration service (without altering source data or auto-seeding).
- Transfers all application rows in strict topological foreign-key order while
  preserving primary keys, relationships, timestamps, nullable values, and
  encrypted biometric/contact blobs verbatim.
- Verifies biometric encryption key presence/compatibility without ever
  generating a replacement key or exposing key material/student PII.
- Idempotent on retries: existing destination primary keys are checked against
  source row digests; identical rows are skipped safely, conflicts abort.
- Resets MySQL/TiDB AUTO_INCREMENT counters to MAX(id) + 1 per table.
- Validates per-table row counts, foreign-key integrity, and SHA-256 record
  digests after migration, producing a sanitized JSON report.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import (  # noqa: E402
    Config,
    _build_engine_options,
    normalize_database_url,
    redact_database_url,
)

# Strict topological order respecting all ForeignKey constraints in app/models.py
MIGRATION_TABLE_ORDER: Tuple[str, ...] = (
    "admins",
    "teachers",
    "academic_sessions",
    "classes",
    "sections",
    "teacher_section_assignments",
    "students",
    "face_templates",
    "attendance_sessions",
    "attendance",
    "audit_logs",
)

# Explicit foreign-key relationships (child_table, child_col, parent_table, parent_col)
FOREIGN_KEY_CHECKS: Tuple[Tuple[str, str, str, str], ...] = (
    ("classes", "academic_session_id", "academic_sessions", "id"),
    ("sections", "class_id", "classes", "id"),
    ("sections", "class_teacher_id", "teachers", "id"),
    ("teacher_section_assignments", "teacher_id", "teachers", "id"),
    ("teacher_section_assignments", "section_id", "sections", "id"),
    ("students", "class_id", "classes", "id"),
    ("students", "section_id", "sections", "id"),
    ("students", "academic_session_id", "academic_sessions", "id"),
    ("face_templates", "student_pk", "students", "id"),
    ("attendance_sessions", "class_id", "classes", "id"),
    ("attendance_sessions", "section_id", "sections", "id"),
    ("attendance_sessions", "academic_session_id", "academic_sessions", "id"),
    ("attendance", "student_pk", "students", "id"),
    ("attendance", "class_id", "classes", "id"),
    ("attendance", "section_id", "sections", "id"),
    ("attendance", "academic_session_id", "academic_sessions", "id"),
    ("attendance", "attendance_session_id", "attendance_sessions", "id"),
)


def create_sqlite_backup(source_path: Path, backup_dir: Path) -> Path:
    """Create an atomic timestamped backup of the source SQLite database without modifying it."""
    if not source_path.is_file():
        raise FileNotFoundError(f"Source SQLite database not found: {source_path}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dest_path = backup_dir / f"{source_path.stem}_pre_mysql_migration_{stamp}{source_path.suffix}"

    src_uri = f"file:{source_path.resolve().as_posix()}?mode=ro"
    with sqlite3.connect(src_uri, uri=True) as src_conn:
        with sqlite3.connect(str(dest_path)) as dst_conn:
            src_conn.backup(dst_conn)
    return dest_path


def open_sqlite_readonly(source_path: Path) -> sqlite3.Connection:
    """Open SQLite strictly in read-only URI mode so the source DB can never be modified."""
    if not source_path.is_file():
        raise FileNotFoundError(f"Source SQLite database not found: {source_path}")
    src_uri = f"file:{source_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(src_uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def inspect_sqlite_source(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Inspect source SQLite integrity, foreign keys, tables, schemas, and sanitized stats."""
    cur = conn.cursor()
    integrity = [r[0] for r in cur.execute("PRAGMA integrity_check").fetchall()]
    fk_violations = [tuple(r) for r in cur.execute("PRAGMA foreign_key_check").fetchall()]
    tables = [
        r[0]
        for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]

    table_info: Dict[str, Any] = {}
    for tbl in tables:
        cnt = int(cur.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
        cols = [
            {
                "name": r[1],
                "type": r[2],
                "notnull": bool(r[3]),
                "pk": bool(r[5]),
            }
            for r in cur.execute(f'PRAGMA table_info("{tbl}")').fetchall()
        ]
        indexes = [
            {"name": r[1], "unique": bool(r[2])}
            for r in cur.execute(f'PRAGMA index_list("{tbl}")').fetchall()
        ]
        fks = [
            {"table": r[2], "from": r[3], "to": r[4]}
            for r in cur.execute(f'PRAGMA foreign_key_list("{tbl}")').fetchall()
        ]
        table_info[tbl] = {
            "row_count": cnt,
            "columns": cols,
            "indexes": indexes,
            "foreign_keys": fks,
        }

    photo_stats = {"total_with_photo": 0, "local_disk_photos": 0, "cloud_blob_photos": 0}
    encrypted_stats = {"students_with_gmail_encrypted": 0, "students_with_phone_encrypted": 0, "face_templates_count": 0}
    if "students" in tables:
        photo_stats["total_with_photo"] = int(
            cur.execute(
                "SELECT COUNT(*) FROM students WHERE photo_filename IS NOT NULL AND photo_filename != ''"
            ).fetchone()[0]
        )
        photo_stats["cloud_blob_photos"] = int(
            cur.execute("SELECT COUNT(*) FROM students WHERE photo_filename LIKE 'blob:%'").fetchone()[0]
        )
        photo_stats["local_disk_photos"] = photo_stats["total_with_photo"] - photo_stats["cloud_blob_photos"]
        encrypted_stats["students_with_gmail_encrypted"] = int(
            cur.execute(
                "SELECT COUNT(*) FROM students WHERE gmail_encrypted IS NOT NULL AND gmail_encrypted != ''"
            ).fetchone()[0]
        )
        encrypted_stats["students_with_phone_encrypted"] = int(
            cur.execute(
                "SELECT COUNT(*) FROM students WHERE phone_encrypted IS NOT NULL AND phone_encrypted != ''"
            ).fetchone()[0]
        )
    if "face_templates" in tables:
        encrypted_stats["face_templates_count"] = table_info["face_templates"]["row_count"]

    return {
        "integrity_check": integrity,
        "foreign_key_violations_count": len(fk_violations),
        "tables": table_info,
        "photo_stats": photo_stats,
        "encrypted_stats": encrypted_stats,
    }


def _coerce_value_for_column(value: Any, col_type_name: str) -> Any:
    """Coerce raw SQLite column values into native Python types expected by SQLAlchemy/PyMySQL."""
    if value is None:
        return None

    upper = col_type_name.upper()
    if "BOOL" in upper:
        return bool(int(value)) if isinstance(value, (int, str)) else bool(value)

    if upper == "DATE" or (upper.startswith("DATE") and "TIME" not in upper):
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if isinstance(value, datetime):
            return value.date()
        return date.fromisoformat(str(value)[:10])

    if "DATETIME" in upper or "TIMESTAMP" in upper:
        if isinstance(value, datetime):
            return value.replace(tzinfo=None)
        raw_s = str(value).strip().replace("T", " ")
        if raw_s.endswith("Z"):
            raw_s = raw_s[:-1]
        return datetime.fromisoformat(raw_s).replace(tzinfo=None)

    if upper == "TIME":
        if isinstance(value, time):
            return value.replace(tzinfo=None)
        return time.fromisoformat(str(value).strip())

    if "BLOB" in upper or "BINARY" in upper:
        if isinstance(value, memoryview):
            return value.tobytes()
        if isinstance(value, bytearray):
            return bytes(value)
        if isinstance(value, bytes):
            return value
        return str(value).encode("utf-8")

    if "INT" in upper:
        return int(value)

    if "FLOAT" in upper or "REAL" in upper or "DOUBLE" in upper:
        return float(value)

    return str(value)


def _canonical_cell_repr(value: Any) -> str:
    """Produce a deterministic, type-normalized representation for SHA-256 parity comparison."""
    if value is None:
        return "<NULL>"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, bytes):
        return "bytes:" + hashlib.sha256(value).hexdigest()
    if isinstance(value, memoryview):
        return "bytes:" + hashlib.sha256(value.tobytes()).hexdigest()
    if isinstance(value, datetime):
        return value.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.replace(tzinfo=None).isoformat(timespec="seconds")
    if isinstance(value, float):
        return f"{value:.6f}"
    return str(value)


def compute_row_digest(row_dict: Dict[str, Any], column_names: Sequence[str]) -> str:
    """Compute a sanitized SHA-256 digest of a single normalized row (no plaintext PII leaked)."""
    h = hashlib.sha256()
    for col in column_names:
        h.update(col.encode("utf-8"))
        h.update(b"=")
        h.update(_canonical_cell_repr(row_dict.get(col)).encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()


def compute_table_digest(rows_by_id: Dict[int, str]) -> str:
    """Compute a deterministic SHA-256 digest over all rows in a table sorted by primary key."""
    h = hashlib.sha256()
    for pk in sorted(rows_by_id.keys()):
        h.update(f"{pk}:{rows_by_id[pk]}\n".encode("utf-8"))
    return h.hexdigest()


def verify_biometric_key_compatibility(
    conn: sqlite3.Connection,
    key_file: Optional[Path],
    env_key: str,
) -> Dict[str, Any]:
    """
    Verify biometric encryption key presence and decryptability of existing encrypted columns
    without ever generating a new key or printing key material or decrypted plaintext.
    """
    raw_key: Optional[bytes] = None
    key_source = "none"

    if env_key.strip():
        raw_key = env_key.strip().encode("utf-8")
        key_source = "BIOMETRIC_ENCRYPTION_KEY_env"
    elif key_file and key_file.is_file():
        raw_key = key_file.read_bytes().strip()
        key_source = str(key_file)

    cur = conn.cursor()
    enc_count = 0
    if cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='students'").fetchone():
        enc_count += int(
            cur.execute(
                "SELECT COUNT(*) FROM students WHERE (gmail_encrypted IS NOT NULL AND gmail_encrypted != '') "
                "OR (phone_encrypted IS NOT NULL AND phone_encrypted != '')"
            ).fetchone()[0]
        )
    if cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='face_templates'").fetchone():
        enc_count += int(cur.execute("SELECT COUNT(*) FROM face_templates").fetchone()[0])

    if raw_key is None:
        return {
            "status": "MISSING_KEY" if enc_count > 0 else "NO_ENCRYPTED_DATA",
            "key_source": key_source,
            "encrypted_records_detected": enc_count,
            "verified_decryptions": 0,
            "failed_decryptions": 0,
        }

    from cryptography.fernet import Fernet, InvalidToken

    try:
        fernet = Fernet(raw_key)
    except (ValueError, TypeError) as exc:
        raise RuntimeError(
            f"Biometric encryption key from {key_source} is not a valid 32-byte urlsafe base64 Fernet key."
        ) from exc

    verified = 0
    failed = 0
    if cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='students'").fetchone():
        for row in cur.execute("SELECT gmail_encrypted, phone_encrypted FROM students").fetchall():
            for cipher in (row[0], row[1]):
                if not cipher:
                    continue
                try:
                    fernet.decrypt(str(cipher).encode("utf-8"))
                    verified += 1
                except (InvalidToken, ValueError, TypeError):
                    failed += 1

    if cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='face_templates'").fetchone():
        for row in cur.execute("SELECT encrypted_template, template_hash FROM face_templates").fetchall():
            blob = bytes(row[0]) if isinstance(row[0], (bytes, bytearray, memoryview)) else str(row[0]).encode("utf-8")
            expected_hash = str(row[1])
            try:
                raw_payload = fernet.decrypt(blob)
                if hashlib.sha256(raw_payload).hexdigest() == expected_hash:
                    verified += 1
                else:
                    failed += 1
            except (InvalidToken, ValueError, TypeError):
                failed += 1

    return {
        "status": "VERIFIED" if failed == 0 else "DECRYPTION_MISMATCH",
        "key_source": key_source,
        "encrypted_records_detected": enc_count,
        "verified_decryptions": verified,
        "failed_decryptions": failed,
    }


def _build_target_flask_app(target_raw_url: str, biometric_key_placeholder: str = ""):
    """Instantiate Flask app bound strictly to the destination database (no auto-seeding)."""
    from app import create_app

    normalized_url = normalize_database_url(target_raw_url)
    engine_options = _build_engine_options(normalized_url, raw_url=target_raw_url)

    class _MigrationTargetConfig(Config):
        TESTING = False
        SKIP_STARTUP_MIGRATIONS = True
        IS_VERCEL = False
        IS_PRODUCTION = False
        SQLALCHEMY_DATABASE_URI = normalized_url
        SQLALCHEMY_ENGINE_OPTIONS = engine_options
        BIOMETRIC_ENCRYPTION_KEY = biometric_key_placeholder

    return create_app(_MigrationTargetConfig)


def _reset_mysql_auto_increment(connection, table_name: str) -> Optional[int]:
    """Reset MySQL/TiDB AUTO_INCREMENT counter to MAX(id) + 1."""
    from sqlalchemy import text

    max_id = connection.execute(text(f"SELECT COALESCE(MAX(id), 0) FROM `{table_name}`")).scalar()
    next_id = int(max_id or 0) + 1
    connection.execute(text(f"ALTER TABLE `{table_name}` AUTO_INCREMENT = {next_id}"))
    return next_id


def _verify_destination_foreign_keys(connection, existing_tables: set[str]) -> List[Dict[str, Any]]:
    """Verify every foreign-key column in destination resolves to a valid parent primary key."""
    from sqlalchemy import text

    violations: List[Dict[str, Any]] = []
    for child_tbl, child_col, parent_tbl, parent_col in FOREIGN_KEY_CHECKS:
        if child_tbl not in existing_tables or parent_tbl not in existing_tables:
            continue
        sql = text(
            f"SELECT COUNT(*) FROM {child_tbl} c "
            f"LEFT JOIN {parent_tbl} p ON c.{child_col} = p.{parent_col} "
            f"WHERE c.{child_col} IS NOT NULL AND p.{parent_col} IS NULL"
        )
        orphan_count = int(connection.execute(sql).scalar() or 0)
        if orphan_count > 0:
            violations.append({
                "child_table": child_tbl,
                "child_column": child_col,
                "parent_table": parent_tbl,
                "parent_column": parent_col,
                "orphan_rows": orphan_count,
            })
    return violations


def run_migration(
    source_sqlite: Path,
    target_url: str,
    backup_dir: Path,
    biometric_key_file: Optional[Path] = None,
    dry_run: bool = False,
    allow_sqlite_target: bool = False,
    skip_key_check: bool = False,
) -> Dict[str, Any]:
    """Execute the full backup -> inspect -> schema -> transfer -> verify pipeline."""
    from sqlalchemy import inspect as sa_inspect, select

    normalized_target = normalize_database_url(target_url)
    if not normalized_target:
        raise ValueError("Destination database URL is required.")
    if normalized_target.startswith("sqlite:") and not allow_sqlite_target:
        raise ValueError(
            "Destination URL points to SQLite. Pass a MySQL/TiDB URL (mysql+pymysql://...), "
            "or explicitly pass --allow-sqlite-target for local dry-run/regression tests."
        )
    if not source_sqlite.is_file():
        raise FileNotFoundError(f"Source SQLite database does not exist: {source_sqlite}")

    report: Dict[str, Any] = {
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "dry_run": dry_run,
        "source_sqlite": str(source_sqlite.resolve()),
        "target_database": redact_database_url(normalized_target),
        "backup_path": None,
        "source_inspection": None,
        "biometric_key_check": None,
        "tables": {},
        "foreign_key_violations": [],
        "validation_passed": False,
        "warnings": [],
    }

    # 1. Create atomic backup of source SQLite BEFORE touching anything
    if not dry_run:
        backup_path = create_sqlite_backup(source_sqlite, backup_dir)
        report["backup_path"] = str(backup_path)

    # 2. Open source SQLite strictly READ-ONLY and inspect integrity + schema
    src_conn = open_sqlite_readonly(source_sqlite)
    try:
        src_inspection = inspect_sqlite_source(src_conn)
        report["source_inspection"] = {
            "integrity_check": src_inspection["integrity_check"],
            "foreign_key_violations_count": src_inspection["foreign_key_violations_count"],
            "table_row_counts": {t: info["row_count"] for t, info in src_inspection["tables"].items()},
            "photo_stats": src_inspection["photo_stats"],
            "encrypted_stats": src_inspection["encrypted_stats"],
        }

        if src_inspection["integrity_check"] != ["ok"]:
            raise RuntimeError(f"Source SQLite PRAGMA integrity_check failed: {src_inspection['integrity_check']}")
        if src_inspection["foreign_key_violations_count"] > 0:
            raise RuntimeError(
                f"Source SQLite has {src_inspection['foreign_key_violations_count']} foreign-key violation(s). "
                "Resolve source integrity issues before migrating."
            )

        if src_inspection["photo_stats"]["local_disk_photos"] > 0:
            report["warnings"].append(
                f"{src_inspection['photo_stats']['local_disk_photos']} student record(s) reference local disk photos "
                "instead of Vercel Blob ('blob:...'). Upload those photos to persistent object storage before cutover."
            )

        # 3. Verify biometric key compatibility without generating any replacement key
        if not skip_key_check:
            key_check = verify_biometric_key_compatibility(
                src_conn,
                key_file=biometric_key_file,
                env_key=os.environ.get("BIOMETRIC_ENCRYPTION_KEY", ""),
            )
            report["biometric_key_check"] = key_check
            if key_check["status"] == "MISSING_KEY":
                raise RuntimeError(
                    "Encrypted student/biometric records exist in SQLite, but no biometric key was found. "
                    "Provide --biometric-key-file instance/.biometric.key or BIOMETRIC_ENCRYPTION_KEY."
                )
            if key_check["status"] == "DECRYPTION_MISMATCH":
                raise RuntimeError(
                    f"Biometric key check failed for {key_check['failed_decryptions']} encrypted value(s). "
                    "Ensure you are using the exact original instance/.biometric.key."
                )
        else:
            report["biometric_key_check"] = {"status": "SKIPPED_BY_FLAG"}

        # 4. Initialize destination schema using the real application models & additive migrations
        target_app = _build_target_flask_app(target_url)
        from app.extensions import db
        from app.services.migration_service import run_safe_migrations

        with target_app.app_context():
            is_mysql = db.engine.dialect.name == "mysql"

            if not dry_run:
                db.create_all()
                run_safe_migrations(create_backup=False, backfill_sessions=False)

            dest_inspector = sa_inspect(db.engine)
            dest_tables = set(dest_inspector.get_table_names())
            metadata_tables = db.metadata.tables

            # Validate all source tables are known to application metadata
            unknown_src_tables = set(src_inspection["tables"].keys()) - set(MIGRATION_TABLE_ORDER)
            if unknown_src_tables:
                report["warnings"].append(
                    f"Source SQLite contains extra table(s) outside app models (not migrated): {sorted(unknown_src_tables)}"
                )

            # 5. Transfer each table in strict FK order inside explicit transactions
            src_cur = src_conn.cursor()
            for tbl_name in MIGRATION_TABLE_ORDER:
                if tbl_name not in metadata_tables:
                    raise RuntimeError(f"Expected application model table '{tbl_name}' missing from SQLAlchemy metadata.")

                sa_table = metadata_tables[tbl_name]
                model_col_names = [col.name for col in sa_table.columns]
                col_type_map = {col.name: str(col.type) for col in sa_table.columns}

                if tbl_name not in src_inspection["tables"]:
                    report["tables"][tbl_name] = {
                        "source_count": 0,
                        "inserted": 0,
                        "skipped_identical": 0,
                        "destination_count": 0,
                        "digest_match": True,
                        "auto_increment_next": None,
                    }
                    continue

                src_col_names = [c["name"] for c in src_inspection["tables"][tbl_name]["columns"]]
                common_cols = [c for c in model_col_names if c in src_col_names]
                missing_in_src = [c for c in model_col_names if c not in src_col_names]

                quoted_cols = ", ".join(f'"{c}"' for c in common_cols)
                src_rows_raw = src_cur.execute(f'SELECT {quoted_cols} FROM "{tbl_name}" ORDER BY id ASC').fetchall()

                normalized_src_rows: List[Dict[str, Any]] = []
                src_digests_by_id: Dict[int, str] = {}
                for raw in src_rows_raw:
                    row_dict: Dict[str, Any] = {}
                    for col_name in common_cols:
                        row_dict[col_name] = _coerce_value_for_column(raw[col_name], col_type_map[col_name])
                    for missing_col in missing_in_src:
                        col_obj = sa_table.columns[missing_col]
                        if col_obj.default is not None and not callable(col_obj.default.arg):
                            row_dict[missing_col] = col_obj.default.arg
                        else:
                            row_dict[missing_col] = None
                    pk_val = int(row_dict["id"])
                    normalized_src_rows.append(row_dict)
                    src_digests_by_id[pk_val] = compute_row_digest(row_dict, model_col_names)

                if dry_run:
                    report["tables"][tbl_name] = {
                        "source_count": len(normalized_src_rows),
                        "inserted": 0,
                        "skipped_identical": 0,
                        "destination_count": None,
                        "source_digest": compute_table_digest(src_digests_by_id),
                        "digest_match": None,
                        "auto_increment_next": None,
                    }
                    continue

                if tbl_name not in dest_tables:
                    raise RuntimeError(f"Destination table '{tbl_name}' was not created during schema initialization.")

                inserted = 0
                skipped_identical = 0
                with db.engine.begin() as dest_conn:
                    existing_rows = dest_conn.execute(select(sa_table)).mappings().all()
                    existing_digests_by_id: Dict[int, str] = {}
                    for erow in existing_rows:
                        erow_dict = {col: erow[col] for col in model_col_names}
                        existing_digests_by_id[int(erow_dict["id"])] = compute_row_digest(erow_dict, model_col_names)

                    to_insert: List[Dict[str, Any]] = []
                    for row_dict in normalized_src_rows:
                        pk_val = int(row_dict["id"])
                        if pk_val in existing_digests_by_id:
                            if existing_digests_by_id[pk_val] == src_digests_by_id[pk_val]:
                                skipped_identical += 1
                                continue
                            raise RuntimeError(
                                f"Conflict detected in destination table '{tbl_name}' for id={pk_val}: "
                                "existing destination row differs from source SQLite row. Aborting safely."
                            )
                        to_insert.append(row_dict)

                    if to_insert:
                        batch_size = 200
                        for i in range(0, len(to_insert), batch_size):
                            dest_conn.execute(sa_table.insert(), to_insert[i: i + batch_size])
                        inserted = len(to_insert)

                    next_ai: Optional[int] = None
                    if is_mysql:
                        next_ai = _reset_mysql_auto_increment(dest_conn, tbl_name)

                # 6. Post-write verification for this table: row count + digest parity
                with db.engine.connect() as verify_conn:
                    dest_rows_after = verify_conn.execute(select(sa_table)).mappings().all()
                    dest_digests_by_id: Dict[int, str] = {}
                    for drow in dest_rows_after:
                        drow_dict = {col: drow[col] for col in model_col_names}
                        dest_digests_by_id[int(drow_dict["id"])] = compute_row_digest(drow_dict, model_col_names)

                src_digest = compute_table_digest(src_digests_by_id)
                # Compare every source PK digest in destination + exact row count
                missing_pks = set(src_digests_by_id.keys()) - set(dest_digests_by_id.keys())
                mismatched_pks = [
                    pk for pk, dg in src_digests_by_id.items() if dest_digests_by_id.get(pk) != dg
                ]
                exact_count_match = len(dest_digests_by_id) == len(src_digests_by_id)
                digest_match = (
                    not missing_pks
                    and not mismatched_pks
                    and exact_count_match
                    and compute_table_digest(dest_digests_by_id) == src_digest
                )

                report["tables"][tbl_name] = {
                    "source_count": len(src_digests_by_id),
                    "inserted": inserted,
                    "skipped_identical": skipped_identical,
                    "destination_count": len(dest_digests_by_id),
                    "source_digest": src_digest,
                    "destination_digest": compute_table_digest(dest_digests_by_id),
                    "exact_count_match": exact_count_match,
                    "digest_match": digest_match,
                    "auto_increment_next": next_ai,
                }

                if not digest_match:
                    raise RuntimeError(
                        f"Post-migration validation FAILED for table '{tbl_name}': "
                        f"source_count={len(src_digests_by_id)}, dest_count={len(dest_digests_by_id)}, "
                        f"missing_pks={len(missing_pks)}, mismatched_pks={len(mismatched_pks)}."
                    )

            # 7. Cross-table foreign-key integrity validation in destination
            if not dry_run:
                with db.engine.connect() as verify_conn:
                    fk_violations = _verify_destination_foreign_keys(verify_conn, dest_tables)
                report["foreign_key_violations"] = fk_violations
                if fk_violations:
                    raise RuntimeError(f"Destination foreign-key validation FAILED: {fk_violations}")

            report["validation_passed"] = True
            report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
            return report
    finally:
        src_conn.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely migrate local SQLite attendance database to MySQL / TiDB Cloud without modifying SQLite."
    )
    parser.add_argument(
        "--source-sqlite",
        default=os.environ.get("SOURCE_SQLITE_PATH", ""),
        help="Path to source SQLite database (e.g. instance/attendance.db). Required.",
    )
    parser.add_argument(
        "--target-url",
        default=os.environ.get("TARGET_DATABASE_URL", ""),
        help="Destination MySQL/TiDB URL (or set TARGET_DATABASE_URL env var). Required.",
    )
    parser.add_argument(
        "--backup-dir",
        default=str(PROJECT_ROOT / "instance" / "backups"),
        help="Directory for atomic pre-migration SQLite backup (default: instance/backups).",
    )
    parser.add_argument(
        "--biometric-key-file",
        default=str(PROJECT_ROOT / "instance" / ".biometric.key"),
        help="Path to existing local Fernet key file for compatibility verification (never overwritten).",
    )
    parser.add_argument(
        "--report-path",
        default="",
        help="Optional path to save the sanitized JSON migration report.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect source SQLite, verify biometric key compatibility, and compute digests without writing to destination.",
    )
    parser.add_argument(
        "--allow-sqlite-target",
        action="store_true",
        help="Allow SQLite destination URL (for local automated testing only).",
    )
    parser.add_argument(
        "--skip-key-check",
        action="store_true",
        help="Skip Fernet decryption verification (only use when source has no encrypted fields).",
    )

    args = parser.parse_args(argv)
    if not args.source_sqlite:
        print("ERROR: --source-sqlite (or SOURCE_SQLITE_PATH) is required.", file=sys.stderr)
        return 2
    if not args.target_url:
        print("ERROR: --target-url (or TARGET_DATABASE_URL) is required.", file=sys.stderr)
        return 2

    source_path = Path(args.source_sqlite)
    backup_dir = Path(args.backup_dir)
    key_file = Path(args.biometric_key_file) if args.biometric_key_file else None

    try:
        report = run_migration(
            source_sqlite=source_path,
            target_url=args.target_url,
            backup_dir=backup_dir,
            biometric_key_file=key_file,
            dry_run=args.dry_run,
            allow_sqlite_target=args.allow_sqlite_target,
            skip_key_check=args.skip_key_check,
        )
    except Exception as exc:
        print(f"MIGRATION FAILED: {exc}", file=sys.stderr)
        return 1

    report_json = json.dumps(report, indent=2)
    if args.report_path:
        report_file = Path(args.report_path)
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(report_json, encoding="utf-8")
    elif not args.dry_run:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        default_report = backup_dir / f"migration_report_{stamp}.json"
        default_report.parent.mkdir(parents=True, exist_ok=True)
        default_report.write_text(report_json, encoding="utf-8")
        print(f"Sanitized migration report saved to: {default_report}")

    print(report_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
