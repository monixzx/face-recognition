"""Safe, non-destructive incremental database migrations for SQLite and MySQL."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from flask import current_app
from sqlalchemy import inspect, text

from app.extensions import db
from app.models import Attendance, AttendanceSession, SchoolClass, Section, TeacherSectionAssignment
from app.services.seed_service import ensure_class_sections
from app.timezone import get_app_today

REQUIRED_INDEXES: List[Tuple[str, str, Tuple[str, ...]]] = [
    ("ix_classes_session_active_level", "classes", ("academic_session_id", "is_active", "numeric_level")),
    ("ix_sections_class_active", "sections", ("class_id", "is_active")),
    ("ix_students_class_section_active", "students", ("class_id", "section_id", "is_active")),
    ("ix_students_session_active", "students", ("academic_session_id", "is_active")),
    ("ix_students_class_sec_roll_name", "students", ("class_id", "section_id", "roll_number", "full_name")),
    ("ix_att_sessions_date_status", "attendance_sessions", ("session_date", "status")),
    ("ix_att_sessions_session_class_sec", "attendance_sessions", ("academic_session_id", "class_id", "section_id")),
    (
        "ix_attendance_session_date_class_sec",
        "attendance",
        ("academic_session_id", "attendance_date", "class_id", "section_id"),
    ),
    ("ix_attendance_att_session_id", "attendance", ("attendance_session_id",)),
    ("ix_attendance_method", "attendance", ("verification_method",)),
    ("ix_tsa_teacher", "teacher_section_assignments", ("teacher_id",)),
    ("ix_tsa_section", "teacher_section_assignments", ("section_id",)),
]


def backup_sqlite_database() -> Optional[str]:
    """Create an atomic timestamped SQLite backup before running schema migrations."""
    if current_app.config.get("IS_VERCEL"):
        return None
    uri = str(current_app.config.get("SQLALCHEMY_DATABASE_URI") or "")
    if not uri.startswith("sqlite:///") or ":memory:" in uri:
        return None

    raw_path = uri.replace("sqlite:///", "", 1)
    src_path = Path(raw_path)
    if not src_path.exists():
        return None

    backup_dir = Path(current_app.instance_path) / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dst_path = backup_dir / f"{src_path.stem}_backup_{stamp}{src_path.suffix}"

    with sqlite3.connect(str(src_path)) as src_conn:
        with sqlite3.connect(str(dst_path)) as dst_conn:
            src_conn.backup(dst_conn)

    return str(dst_path)


def _needs_schema_updates() -> bool:
    """Detect whether any additive column or index migration is needed."""
    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())
    for tbl in ("admins", "teachers"):
        if tbl in existing_tables:
            cols = {c["name"] for c in inspector.get_columns(tbl)}
            if "theme_preference" not in cols:
                return True

    if "teacher_section_assignments" not in existing_tables:
        return True

    if "attendance" in existing_tables:
        att_cols = {c["name"] for c in inspector.get_columns("attendance")}
        for col in ("check_out_time", "check_out_by_role", "check_out_by_name"):
            if col not in att_cols:
                return True

    for idx_name, tbl_name, _ in REQUIRED_INDEXES:
        if tbl_name in existing_tables:
            idx_names = {idx["name"] for idx in inspector.get_indexes(tbl_name) if idx.get("name")}
            if idx_name not in idx_names:
                return True
    return False


def backfill_attendance_sessions() -> Tuple[int, int]:
    """
    Safely link existing Attendance rows that have NULL attendance_session_id
    to an AttendanceSession for (session_date, class_id, section_id).
    Does not alter student statuses, timestamps, or already-linked sessions.
    """
    orphan_records = (
        Attendance.query.filter(Attendance.attendance_session_id.is_(None))
        .order_by(Attendance.attendance_date.asc(), Attendance.class_id.asc(), Attendance.section_id.asc())
        .all()
    )
    if not orphan_records:
        return 0, 0

    today = get_app_today()
    cutoff = str(current_app.config.get("LATE_ARRIVAL_CUTOFF_TIME", "09:15"))
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    sessions_created = 0
    records_linked = 0
    session_cache: Dict[Tuple[date, int, int], AttendanceSession] = {}

    for rec in orphan_records:
        key = (rec.attendance_date, rec.class_id, rec.section_id)
        att_sess = session_cache.get(key)
        if att_sess is None:
            att_sess = AttendanceSession.query.filter_by(
                session_date=rec.attendance_date,
                class_id=rec.class_id,
                section_id=rec.section_id,
            ).first()
            if att_sess is None:
                is_past = rec.attendance_date < today
                att_sess = AttendanceSession(
                    session_date=rec.attendance_date,
                    class_id=rec.class_id,
                    section_id=rec.section_id,
                    academic_session_id=rec.academic_session_id,
                    status="closed" if is_past else "open",
                    late_cutoff_time=cutoff,
                    opened_by_role="system",
                    opened_by_name="Historical Sync",
                    opened_at=rec.created_at or now_utc,
                    closed_by_role="system" if is_past else None,
                    closed_by_name="Historical Sync" if is_past else None,
                    closed_at=(rec.updated_at or now_utc) if is_past else None,
                )
                db.session.add(att_sess)
                db.session.flush()
                sessions_created += 1
            session_cache[key] = att_sess

        rec.attendance_session_id = att_sess.id
        records_linked += 1

    db.session.commit()
    return sessions_created, records_linked


def run_safe_migrations(create_backup: bool = True, backfill_sessions: bool = True) -> Dict[str, Any]:
    """
    Apply idempotent, non-destructive schema upgrades across SQLite and MySQL:
    - Backup SQLite file if schema changes are pending
    - Create any missing tables
    - Add theme_preference column on admins/teachers if absent
    - Add composite/query indexes if absent
    - Link unlinked attendance records to AttendanceSession rows
    """
    backup_path: Optional[str] = None
    needs_ddl = _needs_schema_updates()

    if create_backup and needs_ddl:
        backup_path = backup_sqlite_database()

    db.create_all()

    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())
    columns_added: List[str] = []
    indexes_added: List[str] = []

    for tbl in ("admins", "teachers"):
        if tbl in existing_tables:
            cols = {c["name"] for c in inspector.get_columns(tbl)}
            if "theme_preference" not in cols:
                db.session.execute(
                    text(
                        f"ALTER TABLE {tbl} ADD COLUMN theme_preference VARCHAR(16) NOT NULL DEFAULT 'system'"
                    )
                )
                columns_added.append(f"{tbl}.theme_preference")

    if "attendance" in existing_tables:
        att_cols = {c["name"] for c in inspector.get_columns("attendance")}
        if "check_out_time" not in att_cols:
            db.session.execute(text("ALTER TABLE attendance ADD COLUMN check_out_time TIME NULL"))
            columns_added.append("attendance.check_out_time")
        if "check_out_by_role" not in att_cols:
            db.session.execute(text("ALTER TABLE attendance ADD COLUMN check_out_by_role VARCHAR(20) NULL"))
            columns_added.append("attendance.check_out_by_role")
        if "check_out_by_name" not in att_cols:
            db.session.execute(text("ALTER TABLE attendance ADD COLUMN check_out_by_name VARCHAR(120) NULL"))
            columns_added.append("attendance.check_out_by_name")

    for idx_name, tbl_name, idx_cols in REQUIRED_INDEXES:
        if tbl_name in existing_tables:
            idx_names = {idx["name"] for idx in inspector.get_indexes(tbl_name) if idx.get("name")}
            if idx_name not in idx_names:
                cols_sql = ", ".join(idx_cols)
                db.session.execute(text(f"CREATE INDEX {idx_name} ON {tbl_name} ({cols_sql})"))
                indexes_added.append(idx_name)

    db.session.commit()

    # Backfill teacher_section_assignments from Section.class_teacher_id safely
    assignments_added = 0
    existing_pairs = {
        (row.teacher_id, row.section_id)
        for row in TeacherSectionAssignment.query.all()
    }
    for sec in Section.query.filter(Section.class_teacher_id.isnot(None)).all():
        pair = (sec.class_teacher_id, sec.id)
        if pair not in existing_pairs:
            db.session.add(TeacherSectionAssignment(teacher_id=sec.class_teacher_id, section_id=sec.id))
            existing_pairs.add(pair)
            assignments_added += 1

    # Ensure existing active classes have standard Sections A, B, C
    sections_added = 0
    for cls in SchoolClass.query.filter_by(is_active=True).all():
        sections_added += ensure_class_sections(cls)

    if assignments_added or sections_added:
        db.session.commit()

    sessions_created = 0
    records_linked = 0
    if backfill_sessions:
        sessions_created, records_linked = backfill_attendance_sessions()

    return {
        "backup_path": backup_path,
        "columns_added": columns_added,
        "indexes_added": indexes_added,
        "assignments_added": assignments_added,
        "sections_added": sections_added,
        "sessions_created": sessions_created,
        "records_linked": records_linked,
    }
