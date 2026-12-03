"""Attendance report querying and Pandas/CSV export utilities."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime
from typing import Any, Dict, List, Mapping, Optional

from flask import has_request_context
import pandas as pd
from sqlalchemy.orm import joinedload

from app.models import Attendance, SchoolClass, Section, Student
from app.security import get_permitted_class_section_scope


CSV_COLUMNS = [
    "Student ID",
    "Student Name",
    "Class",
    "Section",
    "Date",
    "Check-in Time",
    "Attendance Status",
]


def _sanitize_csv_cell(value: str) -> str:
    """Prevent CSV formula injection in spreadsheet tools like Excel."""
    if value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def query_attendance_records(filters: Mapping[str, Optional[str]]) -> List[Attendance]:
    """Filter attendance records and return them arranged class-wise (Class -> Section -> Date -> Roll/ID)."""
    query = (
        Attendance.query.options(
            joinedload(Attendance.school_class),
            joinedload(Attendance.section),
            joinedload(Attendance.student),
        )
        .outerjoin(SchoolClass, Attendance.class_id == SchoolClass.id)
        .outerjoin(Section, Attendance.section_id == Section.id)
        .outerjoin(Student, Attendance.student_pk == Student.id)
    )

    if has_request_context():
        unrestricted, _, permitted_sections = get_permitted_class_section_scope()
        if not unrestricted:
            if not permitted_sections:
                return []
            query = query.filter(Attendance.section_id.in_(permitted_sections))

    exact_date = (filters.get("date") or "").strip()
    date_from = (filters.get("date_from") or "").strip()
    date_to = (filters.get("date_to") or "").strip()
    student_id = (filters.get("student_id") or "").strip()
    student_name = (filters.get("student_name") or "").strip()
    academic_session_id = (filters.get("academic_session_id") or "").strip()
    class_id = (filters.get("class_id") or "").strip()
    section_id = (filters.get("section_id") or "").strip()
    attendance_session_id = (filters.get("attendance_session_id") or "").strip()
    status = (filters.get("status") or "").strip()
    verification_method = (filters.get("verification_method") or "").strip()

    if exact_date:
        try:
            d = date.fromisoformat(exact_date)
            query = query.filter(Attendance.attendance_date == d)
        except ValueError:
            pass
    else:
        if date_from:
            try:
                query = query.filter(Attendance.attendance_date >= date.fromisoformat(date_from))
            except ValueError:
                pass
        if date_to:
            try:
                query = query.filter(Attendance.attendance_date <= date.fromisoformat(date_to))
            except ValueError:
                pass

    if student_id:
        query = query.filter(Attendance.student_code.ilike(f"%{student_id}%"))

    if student_name:
        query = query.filter(Attendance.student_name.ilike(f"%{student_name}%"))

    if academic_session_id.isdigit():
        query = query.filter(Attendance.academic_session_id == int(academic_session_id))

    if class_id.isdigit():
        query = query.filter(Attendance.class_id == int(class_id))

    if section_id.isdigit():
        query = query.filter(Attendance.section_id == int(section_id))

    if attendance_session_id.isdigit():
        query = query.filter(Attendance.attendance_session_id == int(attendance_session_id))

    if status in ("Present", "Absent", "Late", "Excused"):
        query = query.filter(Attendance.status == status)

    if verification_method == "face":
        query = query.filter(Attendance.verification_method.in_(["face_auto", "face_manual_verified"]))
    elif verification_method == "manual":
        query = query.filter(
            Attendance.verification_method.in_(["manual_entry", "manual_corrected", "session_close_auto"])
        )
    elif verification_method in (
        "face_auto",
        "face_manual_verified",
        "manual_entry",
        "manual_corrected",
        "session_close_auto",
    ):
        query = query.filter(Attendance.verification_method == verification_method)

    return query.order_by(
        SchoolClass.numeric_level.asc(),
        SchoolClass.name.asc(),
        Section.name.asc(),
        Attendance.attendance_date.desc(),
        Student.roll_number.asc(),
        Attendance.student_code.asc(),
    ).all()


def group_attendance_by_class(records: List[Attendance]) -> List[Dict[str, Any]]:
    """Group attendance records class-wise with per-class summary statistics."""
    groups_map: Dict[int, Dict[str, Any]] = {}
    for rec in records:
        cid = rec.class_id
        if cid not in groups_map:
            cls = rec.school_class
            groups_map[cid] = {
                "class_id": cid,
                "class_name": cls.name if cls else f"Class #{cid}",
                "numeric_level": cls.numeric_level if cls else 9999,
                "records": [],
                "total": 0,
                "present": 0,
                "late": 0,
                "absent": 0,
                "rate": 0.0,
            }
        grp = groups_map[cid]
        grp["records"].append(rec)
        grp["total"] += 1
        if rec.status == "Present":
            grp["present"] += 1
        elif rec.status == "Late":
            grp["late"] += 1
        else:
            grp["absent"] += 1

    groups = sorted(groups_map.values(), key=lambda g: (g["numeric_level"], g["class_name"]))
    for grp in groups:
        tot = grp["total"]
        grp["rate"] = round(((grp["present"] + grp["late"]) / tot) * 100, 1) if tot > 0 else 0.0
    return groups


def build_attendance_dataframe(records: List[Attendance]) -> pd.DataFrame:
    """Build a structured Pandas DataFrame arranged class-wise matching the CSV export schema."""
    ordered_records = sorted(
        records,
        key=lambda rec: (
            rec.school_class.numeric_level if rec.school_class else 9999,
            rec.school_class.name if rec.school_class else "",
            rec.section.name if rec.section else "",
            -(rec.attendance_date.toordinal() if rec.attendance_date else 0),
            rec.student.roll_number if rec.student else 999999,
            rec.student_code,
        ),
    )
    rows = []
    for rec in ordered_records:
        class_name = rec.school_class.name if rec.school_class else ""
        section_name = rec.section.name if rec.section else ""
        date_str = rec.attendance_date.strftime("%Y-%m-%d") if rec.attendance_date else ""
        time_str = rec.check_in_time.strftime("%H:%M:%S") if rec.check_in_time else "-"
        rows.append({
            "Student ID": _sanitize_csv_cell(rec.student_code),
            "Student Name": _sanitize_csv_cell(rec.student_name),
            "Class": _sanitize_csv_cell(class_name),
            "Section": _sanitize_csv_cell(section_name),
            "Date": date_str,
            "Check-in Time": time_str,
            "Attendance Status": rec.status,
        })

    if not rows:
        return pd.DataFrame(columns=CSV_COLUMNS)
    return pd.DataFrame(rows, columns=CSV_COLUMNS)


def export_attendance_csv(records: List[Attendance], school_name: str) -> bytes:
    """Serialize filtered attendance DataFrame to UTF-8 CSV bytes with proper quoting."""
    df = build_attendance_dataframe(records)
    output = io.StringIO()
    # Write clean CSV using standard csv module quoting via Pandas
    df.to_csv(output, index=False, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    return output.getvalue().encode("utf-8-sig")
