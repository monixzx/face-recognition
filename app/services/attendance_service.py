"""Attendance session management, marking rules, and analytics queries."""

from __future__ import annotations

import calendar
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from flask import current_app
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models import (
    AcademicSession,
    Attendance,
    AttendanceSession,
    AuditLog,
    SchoolClass,
    Section,
    Student,
    Teacher,
)
from app.security import get_permitted_class_section_scope, record_audit
from app.timezone import get_app_now, get_app_today

VALID_ATTENDANCE_STATUSES = ("Present", "Absent", "Late", "Excused")


def _parse_cutoff_time(cutoff_str: str) -> time:
    try:
        parts = cutoff_str.strip().split(":")
        return time(int(parts[0]), int(parts[1]))
    except Exception:
        return time(9, 15)


def _generate_attendance_code(att_date: date, student_pk: int) -> str:
    stamp = att_date.strftime("%Y%m%d")
    return f"ATT-{stamp}-{student_pk:04d}"


def get_current_academic_session() -> Optional[AcademicSession]:
    """Return the active current academic session."""
    session = AcademicSession.query.filter_by(is_current=True, is_active=True).first()
    if session is None:
        session = AcademicSession.query.filter_by(is_active=True).order_by(AcademicSession.id.desc()).first()
    return session


def get_or_create_daily_session(
    session_date: date,
    class_id: int,
    section_id: int,
    actor_role: str,
    actor_name: str,
) -> AttendanceSession:
    """Retrieve or open the daily roll-call session for a class and section."""
    existing = AttendanceSession.query.filter_by(
        session_date=session_date,
        class_id=class_id,
        section_id=section_id,
    ).first()
    if existing:
        return existing

    school_class = db.session.get(SchoolClass, class_id)
    if school_class is None:
        raise ValueError("Selected class does not exist.")

    cutoff = current_app.config.get("LATE_ARRIVAL_CUTOFF_TIME", "09:15")
    new_session = AttendanceSession(
        session_date=session_date,
        class_id=class_id,
        section_id=section_id,
        academic_session_id=school_class.academic_session_id,
        status="open",
        late_cutoff_time=cutoff,
        opened_by_role=actor_role,
        opened_by_name=actor_name,
    )
    try:
        with db.session.begin_nested():
            db.session.add(new_session)
            db.session.flush()
        return new_session
    except IntegrityError:
        existing = AttendanceSession.query.filter_by(
            session_date=session_date,
            class_id=class_id,
            section_id=section_id,
        ).first()
        if existing is not None:
            return existing
        raise


def mark_student_attendance(
    student: Student,
    att_date: date,
    actor_role: str,
    actor_name: str,
    verification_method: str,
    explicit_status: Optional[str] = None,
    confidence_score: Optional[float] = None,
    check_in_dt: Optional[datetime] = None,
    explicit_check_in_time: Optional[time] = None,
    explicit_check_out_time: Optional[time] = None,
    remarks: Optional[str] = None,
    allow_update: bool = False,
) -> Tuple[bool, str, Optional[Attendance]]:
    """
    Create or (if allow_update=True for manual correction) update a student's daily attendance.
    Enforces one record per student per daily session and prevents duplicate auto entries.
    """
    if not student.is_active:
        return False, f"Student {student.full_name} is inactive.", None

    existing = Attendance.query.filter_by(
        student_pk=student.id,
        attendance_date=att_date,
        academic_session_id=student.academic_session_id,
    ).first()

    if existing and not allow_update:
        if existing.check_out_time is not None:
            return (
                False,
                f"Attendance Session Completed — {student.full_name} ({student.student_id}) has already checked in and checked out today.",
                existing,
            )
        return (
            False,
            "Attendance Already Marked — This student has already checked in today.",
            existing,
        )

    now_local = check_in_dt or get_app_now()
    now_time = now_local.time().replace(microsecond=0)

    daily_session = get_or_create_daily_session(
        session_date=att_date,
        class_id=student.class_id,
        section_id=student.section_id,
        actor_role=actor_role,
        actor_name=actor_name,
    )

    if explicit_status in VALID_ATTENDANCE_STATUSES:
        status = explicit_status
    else:
        cutoff = _parse_cutoff_time(daily_session.late_cutoff_time)
        status = "Late" if now_time > cutoff else "Present"

    if status in ("Absent", "Excused"):
        final_time = None
    elif explicit_check_in_time is not None:
        final_time = explicit_check_in_time.replace(microsecond=0)
    else:
        final_time = now_time

    if existing and allow_update:
        prev_status = existing.status
        prev_time = existing.check_in_time.strftime("%H:%M:%S") if existing.check_in_time else "-"
        prev_out = existing.check_out_time.strftime("%H:%M:%S") if existing.check_out_time else "-"
        prev_method = existing.verification_method

        next_check_in = None if status in ("Absent", "Excused") else (
            explicit_check_in_time.replace(microsecond=0)
            if explicit_check_in_time is not None
            else (existing.check_in_time or final_time)
        )
        next_check_out = None if status in ("Absent", "Excused") else (
            explicit_check_out_time.replace(microsecond=0)
            if explicit_check_out_time is not None
            else existing.check_out_time
        )

        if next_check_in is not None and next_check_out is not None and next_check_out < next_check_in:
            return (
                False,
                "Check-Out time cannot be earlier than Check-In time.",
                existing,
            )

        existing.status = status
        existing.check_in_time = next_check_in
        existing.check_out_time = next_check_out
        if status in ("Absent", "Excused"):
            existing.check_out_by_role = None
            existing.check_out_by_name = None
        elif explicit_check_out_time is not None:
            existing.check_out_by_role = actor_role
            existing.check_out_by_name = actor_name

        new_method = verification_method
        if verification_method == "manual_entry" and prev_method in (
            "face_auto",
            "face_manual_verified",
            "session_close_auto",
            "manual_entry",
            "manual_corrected",
        ):
            new_method = "manual_corrected"

        existing.verification_method = new_method
        existing.marked_by_role = actor_role
        existing.marked_by_name = actor_name
        cleaned_remarks = (remarks or "").strip() or None
        if cleaned_remarks:
            existing.remarks = cleaned_remarks

        new_time = existing.check_in_time.strftime("%H:%M:%S") if existing.check_in_time else "-"
        new_out = existing.check_out_time.strftime("%H:%M:%S") if existing.check_out_time else "-"
        reason_text = cleaned_remarks or "Manual teacher/admin update"
        record_audit(
            action="ATTENDANCE_MANUAL_CORRECTION",
            target_type="Attendance",
            target_id=existing.attendance_code,
            details=(
                f"Student {student.student_id} ({student.full_name}) on {att_date.isoformat()}: "
                f"status {prev_status} -> {status}; check_in {prev_time} -> {new_time}; "
                f"check_out {prev_out} -> {new_out}; method {prev_method} -> {new_method}; reason: {reason_text}"
            ),
        )
        db.session.commit()
        return True, f"Updated {student.full_name} ({student.student_id}) to {status}.", existing

    final_out_time = None
    if status not in ("Absent", "Excused") and explicit_check_out_time is not None:
        final_out_time = explicit_check_out_time.replace(microsecond=0)
        if final_time is not None and final_out_time < final_time:
            return False, "Check-Out time cannot be earlier than Check-In time.", None

    cleaned_remarks = (remarks or "").strip() or None
    record = Attendance(
        attendance_code=_generate_attendance_code(att_date, student.id),
        student_pk=student.id,
        student_code=student.student_id,
        student_name=student.full_name,
        class_id=student.class_id,
        section_id=student.section_id,
        academic_session_id=student.academic_session_id,
        attendance_session_id=daily_session.id,
        attendance_date=att_date,
        check_in_time=final_time,
        check_out_time=final_out_time,
        status=status,
        verification_method=verification_method,
        confidence_score=confidence_score,
        marked_by_role=actor_role,
        marked_by_name=actor_name,
        check_out_by_role=actor_role if final_out_time is not None else None,
        check_out_by_name=actor_name if final_out_time is not None else None,
        remarks=cleaned_remarks,
    )
    try:
        db.session.add(record)
        audit_action = (
            "ATTENDANCE_MANUAL_CORRECTION"
            if verification_method == "manual_corrected"
            else "ATTENDANCE_MANUAL_ENTRY"
            if verification_method in ("manual_entry", "face_manual_verified")
            else "ATTENDANCE_CHECK_IN"
        )
        record_audit(
            action=audit_action,
            target_type="Attendance",
            target_id=record.attendance_code,
            details=(
                f"Student {student.student_id} ({student.full_name}) on {att_date.isoformat()}: "
                f"status Unmarked -> {status}; check_in -> {final_time.strftime('%H:%M:%S') if final_time else '-'}; "
                f"method={verification_method}"
                + (f"; reason: {cleaned_remarks}" if cleaned_remarks else "")
            ),
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = Attendance.query.filter_by(
            student_pk=student.id,
            attendance_date=att_date,
            academic_session_id=student.academic_session_id,
        ).first()
        return (
            False,
            "Attendance Already Marked — This student has already checked in today.",
            existing,
        )

    if verification_method == "face_auto":
        return True, f"Check-In Successful — {student.full_name} ({student.student_id}) marked {status}.", record
    return True, f"{student.full_name} ({student.student_id}) marked {status}.", record


def checkout_student_attendance(
    student: Student,
    att_date: date,
    actor_role: str,
    actor_name: str,
    check_out_dt: Optional[datetime] = None,
    explicit_check_out_time: Optional[time] = None,
    remarks: Optional[str] = None,
) -> Tuple[bool, str, Optional[Attendance], str]:
    """
    Record Check-Out timestamp on an existing checked-in Attendance record atomically.
    Returns (ok, message, attendance_record, error_code).
    """
    if not student.is_active:
        return False, f"Student {student.full_name} is inactive.", None, "inactive"

    existing = Attendance.query.filter_by(
        student_pk=student.id,
        attendance_date=att_date,
        academic_session_id=student.academic_session_id,
    ).first()

    if existing is None or existing.status in ("Absent", "Excused") or existing.check_in_time is None:
        return (
            False,
            f"Cannot check out: {student.full_name} ({student.student_id}) has not checked in for {att_date.isoformat()}.",
            existing,
            "not_checked_in",
        )

    if existing.check_out_time is not None:
        return (
            False,
            f"Check-Out already completed for {student.full_name} ({student.student_id}) at {existing.check_out_time.strftime('%H:%M:%S')}.",
            existing,
            "already_checked_out",
        )

    now_local = check_out_dt or get_app_now()
    checkout_time = (
        explicit_check_out_time.replace(microsecond=0)
        if explicit_check_out_time is not None
        else now_local.time().replace(microsecond=0)
    )

    if checkout_time < existing.check_in_time:
        return (
            False,
            f"Check-Out time ({checkout_time.strftime('%H:%M:%S')}) cannot be earlier than Check-In time ({existing.check_in_time.strftime('%H:%M:%S')}).",
            existing,
            "invalid_time",
        )

    cleaned_remarks = (remarks or "").strip()[:255] or existing.remarks
    updated_rows = (
        db.session.query(Attendance)
        .filter(
            Attendance.id == existing.id,
            Attendance.check_out_time.is_(None),
        )
        .update(
            {
                Attendance.check_out_time: checkout_time,
                Attendance.check_out_by_role: actor_role,
                Attendance.check_out_by_name: actor_name,
                Attendance.remarks: cleaned_remarks,
                Attendance.updated_at: datetime.now(timezone.utc).replace(tzinfo=None),
            },
            synchronize_session=False,
        )
    )
    if updated_rows == 0:
        db.session.rollback()
        refreshed = db.session.get(Attendance, existing.id)
        return (
            False,
            "Check-Out already completed for this student today.",
            refreshed,
            "already_checked_out",
        )

    db.session.expire(existing)
    refreshed = db.session.get(Attendance, existing.id)
    assert refreshed is not None
    record_audit(
        action="ATTENDANCE_CHECK_OUT",
        target_type="Attendance",
        target_id=refreshed.attendance_code,
        details=(
            f"Student {student.student_id} ({student.full_name}) checked out on {att_date.isoformat()}: "
            f"check_in={refreshed.check_in_time.strftime('%H:%M:%S') if refreshed.check_in_time else '-'}, "
            f"check_out={checkout_time.strftime('%H:%M:%S')}, duration={refreshed.formatted_duration}."
        ),
    )
    db.session.commit()
    return True, "Check-Out Successful — Attendance session completed.", refreshed, ""


def close_daily_session(
    session_date: date,
    class_id: int,
    section_id: int,
    actor_role: str,
    actor_name: str,
) -> Tuple[AttendanceSession, int]:
    """
    Close the attendance session for a class/section and automatically mark
    any remaining unmarked active students as Absent.
    """
    daily_session = get_or_create_daily_session(
        session_date=session_date,
        class_id=class_id,
        section_id=section_id,
        actor_role=actor_role,
        actor_name=actor_name,
    )

    students = Student.query.filter_by(
        class_id=class_id,
        section_id=section_id,
        academic_session_id=daily_session.academic_session_id,
        is_active=True,
    ).all()

    marked_ids = {
        row.student_pk
        for row in Attendance.query.filter_by(
            attendance_date=session_date,
            academic_session_id=daily_session.academic_session_id,
        ).all()
    }

    absent_added = 0
    for st in students:
        if st.id in marked_ids:
            continue
        absent_rec = Attendance(
            attendance_code=_generate_attendance_code(session_date, st.id),
            student_pk=st.id,
            student_code=st.student_id,
            student_name=st.full_name,
            class_id=st.class_id,
            section_id=st.section_id,
            academic_session_id=st.academic_session_id,
            attendance_session_id=daily_session.id,
            attendance_date=session_date,
            check_in_time=None,
            status="Absent",
            verification_method="session_close_auto",
            marked_by_role=actor_role,
            marked_by_name=actor_name,
            remarks="Marked absent upon closing daily attendance session",
        )
        try:
            with db.session.begin_nested():
                db.session.add(absent_rec)
                db.session.flush()
            absent_added += 1
        except IntegrityError:
            # Another concurrent request marked this student before session close completed.
            continue

    daily_session.status = "closed"
    daily_session.closed_by_role = actor_role
    daily_session.closed_by_name = actor_name
    daily_session.closed_at = datetime.now(timezone.utc).replace(tzinfo=None)

    record_audit(
        action="ATTENDANCE_SESSION_CLOSED",
        target_type="AttendanceSession",
        target_id=str(daily_session.id),
        details=f"Class ID {class_id}, Section ID {section_id} on {session_date.isoformat()}; auto-marked {absent_added} absent.",
    )
    db.session.commit()
    return daily_session, absent_added


def open_daily_session(
    session_date: date,
    class_id: int,
    section_id: int,
    actor_role: str,
    actor_name: str,
    late_cutoff_time: Optional[str] = None,
) -> Tuple[bool, str, Optional[AttendanceSession]]:
    """
    Explicitly open a new daily attendance session while preventing duplicate sessions
    for the same (session_date, class_id, section_id).
    """
    existing = AttendanceSession.query.filter_by(
        session_date=session_date,
        class_id=class_id,
        section_id=section_id,
    ).first()
    if existing is not None:
        return (
            False,
            f"An attendance session (SES-{existing.id:04d}, {existing.status.title()}) already exists for {session_date.isoformat()}.",
            existing,
        )

    school_class = db.session.get(SchoolClass, class_id)
    section = db.session.get(Section, section_id)
    if school_class is None or section is None or section.class_id != school_class.id:
        return False, "Invalid Class and Section selection.", None

    cutoff = (late_cutoff_time or "").strip() or str(
        current_app.config.get("LATE_ARRIVAL_CUTOFF_TIME", "09:15")
    )
    _ = _parse_cutoff_time(cutoff)

    new_session = AttendanceSession(
        session_date=session_date,
        class_id=class_id,
        section_id=section_id,
        academic_session_id=school_class.academic_session_id,
        status="open",
        late_cutoff_time=cutoff,
        opened_by_role=actor_role,
        opened_by_name=actor_name,
    )
    try:
        db.session.add(new_session)
        db.session.flush()
        record_audit(
            action="ATTENDANCE_SESSION_OPENED",
            target_type="AttendanceSession",
            target_id=str(new_session.id),
            details=f"Opened session SES-{new_session.id:04d} for {school_class.name}-{section.name} on {session_date.isoformat()}.",
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = AttendanceSession.query.filter_by(
            session_date=session_date,
            class_id=class_id,
            section_id=section_id,
        ).first()
        return False, "Duplicate attendance session prevented.", existing

    return (
        True,
        f"Opened session SES-{new_session.id:04d} for {school_class.name} - Section {section.name}.",
        new_session,
    )


def _format_verification_label(method: Optional[str]) -> str:
    mapping = {
        "face_auto": "Face Recognition",
        "face_manual_verified": "Face Recognition (Verified)",
        "manual_entry": "Manual Entry",
        "manual_corrected": "Manually Corrected",
        "session_close_auto": "Session Close (Auto Absent)",
    }
    return mapping.get(method or "", (method or "Manual").replace("_", " ").title())


def _serialize_session_summary(
    sess: AttendanceSession,
    student_count: int,
    present_count: int,
    late_count: int,
    absent_count: int,
    excused_count: int = 0,
) -> Dict[str, Any]:
    marked = present_count + late_count + absent_count + excused_count
    completion_pct = round((marked / student_count) * 100, 1) if student_count > 0 else 0.0
    att_pct = round(((present_count + late_count) / student_count) * 100, 1) if student_count > 0 else 0.0
    return {
        "id": sess.id,
        "session_code": f"SES-{sess.id:04d}",
        "academic_session_id": sess.academic_session_id,
        "academic_session_name": sess.academic_session.name if sess.academic_session else "-",
        "class_id": sess.class_id,
        "class_name": sess.school_class.name if sess.school_class else "-",
        "section_id": sess.section_id,
        "section_name": sess.section.name if sess.section else "-",
        "session_date": sess.session_date.isoformat(),
        "status": sess.status,
        "opened_at": sess.opened_at.strftime("%Y-%m-%d %H:%M:%S") if sess.opened_at else "-",
        "opened_by_name": sess.opened_by_name,
        "opened_by_role": sess.opened_by_role,
        "closed_at": sess.closed_at.strftime("%Y-%m-%d %H:%M:%S") if sess.closed_at else "-",
        "closed_by_name": sess.closed_by_name or "-",
        "closed_by_role": sess.closed_by_role or "",
        "late_cutoff_time": sess.late_cutoff_time,
        "total_students": student_count,
        "present_count": present_count,
        "absent_count": absent_count,
        "late_count": late_count,
        "excused_count": excused_count,
        "marked_count": marked,
        "completion_pct": min(100.0, completion_pct),
        "attendance_pct": min(100.0, att_pct),
    }


def list_attendance_sessions(
    academic_session_id: Optional[int] = None,
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
    session_date: Optional[date] = None,
    status: Optional[str] = None,
    user=None,
) -> List[Dict[str, Any]]:
    """Return attendance sessions with real per-session counts using batch aggregation (no N+1)."""
    unrestricted, permitted_classes, permitted_sections = get_permitted_class_section_scope(user)

    query = AttendanceSession.query.options(
        joinedload(AttendanceSession.academic_session),
        joinedload(AttendanceSession.school_class),
        joinedload(AttendanceSession.section),
    )

    if not unrestricted:
        if not permitted_sections:
            return []
        query = query.filter(AttendanceSession.section_id.in_(permitted_sections))

    if academic_session_id:
        query = query.filter(AttendanceSession.academic_session_id == academic_session_id)
    if class_id:
        query = query.filter(AttendanceSession.class_id == class_id)
    if section_id:
        query = query.filter(AttendanceSession.section_id == section_id)
    if session_date:
        query = query.filter(AttendanceSession.session_date == session_date)
    if status in ("open", "closed"):
        query = query.filter(AttendanceSession.status == status)

    sessions = query.order_by(
        AttendanceSession.session_date.desc(),
        AttendanceSession.status.asc(),
        AttendanceSession.opened_at.desc(),
    ).all()

    if not sessions:
        return []

    # Batch load student counts per (academic_session_id, class_id, section_id)
    stu_rows = (
        db.session.query(
            Student.academic_session_id,
            Student.class_id,
            Student.section_id,
            func.count(Student.id),
        )
        .filter(Student.is_active.is_(True))
        .group_by(Student.academic_session_id, Student.class_id, Student.section_id)
        .all()
    )
    stu_map = {(r[0], r[1], r[2]): int(r[3]) for r in stu_rows}

    # Batch load attendance status counts per (attendance_date, class_id, section_id)
    dates_set = {s.session_date for s in sessions}
    att_rows = (
        db.session.query(
            Attendance.attendance_date,
            Attendance.class_id,
            Attendance.section_id,
            Attendance.status,
            func.count(Attendance.id),
        )
        .filter(Attendance.attendance_date.in_(dates_set))
        .group_by(Attendance.attendance_date, Attendance.class_id, Attendance.section_id, Attendance.status)
        .all()
    )
    att_map: Dict[Tuple[date, int, int, str], int] = {
        (r[0], r[1], r[2], r[3]): int(r[4]) for r in att_rows
    }

    results: List[Dict[str, Any]] = []
    for sess in sessions:
        total_stu = stu_map.get((sess.academic_session_id, sess.class_id, sess.section_id), 0)
        p_cnt = att_map.get((sess.session_date, sess.class_id, sess.section_id, "Present"), 0)
        l_cnt = att_map.get((sess.session_date, sess.class_id, sess.section_id, "Late"), 0)
        a_cnt = att_map.get((sess.session_date, sess.class_id, sess.section_id, "Absent"), 0)
        e_cnt = att_map.get((sess.session_date, sess.class_id, sess.section_id, "Excused"), 0)
        results.append(_serialize_session_summary(sess, total_stu, p_cnt, l_cnt, a_cnt, e_cnt))

    return results


def get_available_session_dates(
    academic_session_id: Optional[int] = None,
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
    user=None,
    limit: int = 30,
) -> List[str]:
    """Return distinct historical attendance session dates (descending) within user scope."""
    unrestricted, _, permitted_sections = get_permitted_class_section_scope(user)
    query = db.session.query(AttendanceSession.session_date).distinct()
    if not unrestricted:
        if not permitted_sections:
            return []
        query = query.filter(AttendanceSession.section_id.in_(permitted_sections))
    if academic_session_id:
        query = query.filter(AttendanceSession.academic_session_id == academic_session_id)
    if class_id:
        query = query.filter(AttendanceSession.class_id == class_id)
    if section_id:
        query = query.filter(AttendanceSession.section_id == section_id)
    rows = query.order_by(AttendanceSession.session_date.desc()).limit(limit).all()
    return [r[0].isoformat() for r in rows if r[0] is not None]


def get_session_adjacent_dates(
    class_id: int,
    section_id: int,
    current_date: date,
) -> Dict[str, Optional[Dict[str, Any]]]:
    """Locate the nearest previous and next AttendanceSession for a class/section."""
    prev_sess = (
        AttendanceSession.query.filter(
            AttendanceSession.class_id == class_id,
            AttendanceSession.section_id == section_id,
            AttendanceSession.session_date < current_date,
        )
        .order_by(AttendanceSession.session_date.desc())
        .first()
    )
    next_sess = (
        AttendanceSession.query.filter(
            AttendanceSession.class_id == class_id,
            AttendanceSession.section_id == section_id,
            AttendanceSession.session_date > current_date,
        )
        .order_by(AttendanceSession.session_date.asc())
        .first()
    )
    return {
        "prev": {"id": prev_sess.id, "date": prev_sess.session_date.isoformat()} if prev_sess else None,
        "next": {"id": next_sess.id, "date": next_sess.session_date.isoformat()} if next_sess else None,
    }


def get_session_details(
    session_id: int,
    search: str = "",
    status_filter: str = "",
    page: int = 1,
    per_page: int = 25,
    user=None,
) -> Optional[Dict[str, Any]]:
    """
    Return full details and paginated student roster (sorted by roll_number, then full_name)
    for a single AttendanceSession.
    """
    sess = (
        AttendanceSession.query.options(
            joinedload(AttendanceSession.academic_session),
            joinedload(AttendanceSession.school_class),
            joinedload(AttendanceSession.section),
        )
        .filter_by(id=session_id)
        .first()
    )
    if sess is None:
        return None

    unrestricted, _, permitted_sections = get_permitted_class_section_scope(user)
    if not unrestricted and sess.section_id not in permitted_sections:
        return None

    all_students = (
        Student.query.filter_by(
            academic_session_id=sess.academic_session_id,
            class_id=sess.class_id,
            section_id=sess.section_id,
            is_active=True,
        )
        .order_by(Student.roll_number.asc(), Student.full_name.asc(), Student.student_id.asc())
        .all()
    )

    records = Attendance.query.filter_by(
        attendance_date=sess.session_date,
        class_id=sess.class_id,
        section_id=sess.section_id,
        academic_session_id=sess.academic_session_id,
    ).all()
    rec_map = {r.student_pk: r for r in records}

    p_cnt = sum(1 for r in records if r.status == "Present")
    l_cnt = sum(1 for r in records if r.status == "Late")
    a_cnt = sum(1 for r in records if r.status == "Absent")
    e_cnt = sum(1 for r in records if r.status == "Excused")
    summary = _serialize_session_summary(sess, len(all_students), p_cnt, l_cnt, a_cnt, e_cnt)

    cleaned_search = (search or "").strip().lower()
    cleaned_status = (status_filter or "").strip()

    filtered_rows: List[Dict[str, Any]] = []
    for st in all_students:
        rec = rec_map.get(st.id)
        st_status = rec.status if rec else "Unmarked"
        if cleaned_status and st_status != cleaned_status:
            continue
        if cleaned_search and (
            cleaned_search not in st.student_id.lower()
            and cleaned_search not in st.full_name.lower()
        ):
            continue
        filtered_rows.append({
            "student_pk": st.id,
            "student_id": st.student_id,
            "full_name": st.full_name,
            "roll_number": st.roll_number,
            "class_name": sess.school_class.name if sess.school_class else "-",
            "section_name": sess.section.name if sess.section else "-",
            "status": st_status,
            "check_in_time": rec.check_in_time.strftime("%H:%M:%S") if rec and rec.check_in_time else "-",
            "check_out_time": rec.check_out_time.strftime("%H:%M:%S") if rec and rec.check_out_time else "-",
            "total_duration": rec.formatted_duration if rec else "-",
            "checked_out": bool(rec and rec.check_out_time is not None),
            "can_checkout": bool(rec and rec.check_in_time is not None and rec.check_out_time is None and rec.status in ("Present", "Late")),
            "verification_method": rec.verification_method if rec else None,
            "verification_label": _format_verification_label(rec.verification_method) if rec else "Not Recorded",
            "is_manual_corrected": bool(rec and rec.verification_method in ("manual_corrected", "manual_entry")),
            "confidence_score": rec.confidence_score if rec else None,
            "remarks": rec.remarks if rec and rec.remarks else "-",
        })

    total_filtered = len(filtered_rows)
    safe_per_page = max(1, min(per_page, 100))
    total_pages = max(1, (total_filtered + safe_per_page - 1) // safe_per_page)
    safe_page = max(1, min(page, total_pages))
    start_idx = (safe_page - 1) * safe_per_page
    paged_rows = filtered_rows[start_idx: start_idx + safe_per_page]

    return {
        "session": summary,
        "roster": paged_rows,
        "adjacent": get_session_adjacent_dates(sess.class_id, sess.section_id, sess.session_date),
        "pagination": {
            "page": safe_page,
            "per_page": safe_per_page,
            "total": total_filtered,
            "pages": total_pages,
            "has_prev": safe_page > 1,
            "has_next": safe_page < total_pages,
        },
    }


def get_daily_attendance_roster(
    target_date: date,
    academic_session_id: Optional[int] = None,
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
    search: str = "",
    status_filter: str = "",
    page: int = 1,
    per_page: int = 25,
    user=None,
) -> Dict[str, Any]:
    """
    Return a single date's student attendance roster sorted by class level, section,
    roll number, and name, together with real daily totals and pagination.
    """
    unrestricted, permitted_classes, permitted_sections = get_permitted_class_section_scope(user)

    stu_q = (
        Student.query.options(
            joinedload(Student.school_class),
            joinedload(Student.section),
        )
        .join(SchoolClass, Student.class_id == SchoolClass.id)
        .join(Section, Student.section_id == Section.id)
        .filter(Student.is_active.is_(True))
    )

    if academic_session_id:
        stu_q = stu_q.filter(Student.academic_session_id == academic_session_id)
    if class_id:
        stu_q = stu_q.filter(Student.class_id == class_id)
    if section_id:
        stu_q = stu_q.filter(Student.section_id == section_id)
    if not unrestricted:
        if not permitted_sections:
            return {
                "totals": {"total": 0, "present": 0, "late": 0, "absent": 0, "excused": 0, "unmarked": 0, "pct": 0.0},
                "roster": [],
                "pagination": {"page": 1, "per_page": per_page, "total": 0, "pages": 1, "has_prev": False, "has_next": False},
            }
        stu_q = stu_q.filter(Student.section_id.in_(permitted_sections))

    all_students = stu_q.order_by(
        SchoolClass.numeric_level.asc(),
        SchoolClass.name.asc(),
        Section.name.asc(),
        Student.roll_number.asc(),
        Student.full_name.asc(),
    ).all()

    att_q = Attendance.query.filter(Attendance.attendance_date == target_date)
    if academic_session_id:
        att_q = att_q.filter(Attendance.academic_session_id == academic_session_id)
    if class_id:
        att_q = att_q.filter(Attendance.class_id == class_id)
    if section_id:
        att_q = att_q.filter(Attendance.section_id == section_id)
    if not unrestricted and permitted_sections:
        att_q = att_q.filter(Attendance.section_id.in_(permitted_sections))
    rec_map = {r.student_pk: r for r in att_q.all()}

    totals = {"total": len(all_students), "present": 0, "late": 0, "absent": 0, "excused": 0, "unmarked": 0, "pct": 0.0}
    cleaned_search = (search or "").strip().lower()
    cleaned_status = (status_filter or "").strip()

    filtered: List[Dict[str, Any]] = []
    for st in all_students:
        rec = rec_map.get(st.id)
        st_status = rec.status if rec else "Unmarked"
        if st_status == "Present":
            totals["present"] += 1
        elif st_status == "Late":
            totals["late"] += 1
        elif st_status == "Absent":
            totals["absent"] += 1
        elif st_status == "Excused":
            totals["excused"] += 1
        else:
            totals["unmarked"] += 1

        if cleaned_status and st_status != cleaned_status:
            continue
        if cleaned_search and (
            cleaned_search not in st.student_id.lower()
            and cleaned_search not in st.full_name.lower()
        ):
            continue

        filtered.append({
            "student_pk": st.id,
            "student_id": st.student_id,
            "full_name": st.full_name,
            "roll_number": st.roll_number,
            "class_id": st.class_id,
            "class_name": st.school_class.name if st.school_class else "-",
            "section_id": st.section_id,
            "section_name": st.section.name if st.section else "-",
            "status": st_status,
            "check_in_time": rec.check_in_time.strftime("%H:%M:%S") if rec and rec.check_in_time else "-",
            "check_out_time": rec.check_out_time.strftime("%H:%M:%S") if rec and rec.check_out_time else "-",
            "total_duration": rec.formatted_duration if rec else "-",
            "checked_out": bool(rec and rec.check_out_time is not None),
            "verification_method": rec.verification_method if rec else None,
            "verification_label": _format_verification_label(rec.verification_method) if rec else "Not Recorded",
            "remarks": rec.remarks if rec and rec.remarks else "-",
        })

    if totals["total"] > 0:
        totals["pct"] = round(((totals["present"] + totals["late"]) / totals["total"]) * 100, 1)

    total_filtered = len(filtered)
    safe_per_page = max(1, min(per_page, 100))
    total_pages = max(1, (total_filtered + safe_per_page - 1) // safe_per_page)
    safe_page = max(1, min(page, total_pages))
    start_idx = (safe_page - 1) * safe_per_page
    paged = filtered[start_idx: start_idx + safe_per_page]

    return {
        "totals": totals,
        "roster": paged,
        "pagination": {
            "page": safe_page,
            "per_page": safe_per_page,
            "total": total_filtered,
            "pages": total_pages,
            "has_prev": safe_page > 1,
            "has_next": safe_page < total_pages,
        },
    }


def get_student_month_calendar(student: Student, year: int, month: int) -> Dict[str, Any]:
    """Build a monthly attendance calendar grid and month summary from real Attendance records."""
    safe_year = max(2000, min(year, 2100))
    safe_month = max(1, min(month, 12))
    first_day = date(safe_year, safe_month, 1)
    _, last_dom = calendar.monthrange(safe_year, safe_month)
    last_day = date(safe_year, safe_month, last_dom)

    records = (
        Attendance.query.filter(
            Attendance.student_pk == student.id,
            Attendance.attendance_date >= first_day,
            Attendance.attendance_date <= last_day,
        )
        .order_by(Attendance.attendance_date.asc())
        .all()
    )
    rec_map = {r.attendance_date: r for r in records}

    cal = calendar.Calendar(firstweekday=6)  # Sunday first
    today = get_app_today()
    weeks: List[List[Dict[str, Any]]] = []
    for week_dates in cal.monthdatescalendar(safe_year, safe_month):
        row: List[Dict[str, Any]] = []
        for d in week_dates:
            in_month = d.month == safe_month
            rec = rec_map.get(d) if in_month else None
            row.append({
                "day": d.day,
                "date": d.isoformat(),
                "in_month": in_month,
                "is_today": d == today,
                "status": rec.status if rec else None,
                "attendance_code": rec.attendance_code if rec else None,
                "check_in_time": rec.check_in_time.strftime("%H:%M:%S") if rec and rec.check_in_time else "-",
                "check_out_time": rec.check_out_time.strftime("%H:%M:%S") if rec and rec.check_out_time else "-",
                "total_duration": rec.formatted_duration if rec else "-",
                "verification_method": rec.verification_method if rec else None,
                "verification_label": _format_verification_label(rec.verification_method) if rec else "No Record",
                "marked_by": rec.marked_by_name if rec else "-",
                "remarks": rec.remarks if rec and rec.remarks else "-",
                "confidence_score": rec.confidence_score if rec else None,
            })
        weeks.append(row)

    present_cnt = sum(1 for r in records if r.status == "Present")
    late_cnt = sum(1 for r in records if r.status == "Late")
    absent_cnt = sum(1 for r in records if r.status == "Absent")
    excused_cnt = sum(1 for r in records if r.status == "Excused")
    total_cnt = len(records)
    pct = round(((present_cnt + late_cnt) / total_cnt) * 100, 1) if total_cnt > 0 else 0.0

    prev_month_end = first_day - timedelta(days=1)
    next_month_start = last_day + timedelta(days=1)

    return {
        "year": safe_year,
        "month": safe_month,
        "month_name": first_day.strftime("%B %Y"),
        "prev_year": prev_month_end.year,
        "prev_month": prev_month_end.month,
        "next_year": next_month_start.year,
        "next_month": next_month_start.month,
        "weeks": weeks,
        "summary": {
            "present": present_cnt,
            "late": late_cnt,
            "absent": absent_cnt,
            "excused": excused_cnt,
            "total": total_cnt,
            "attendance_pct": pct,
        },
    }


def get_student_profile_data(
    student: Student,
    year: Optional[int] = None,
    month: Optional[int] = None,
    page: int = 1,
    per_page: int = 15,
) -> Dict[str, Any]:
    """Assemble student attendance summary, monthly calendar, paginated history, and audit trail."""
    today = get_app_today()
    target_year = year or today.year
    target_month = month or today.month

    status_rows = (
        db.session.query(Attendance.status, func.count(Attendance.id))
        .filter(Attendance.student_pk == student.id)
        .group_by(Attendance.status)
        .all()
    )
    status_counts = {r[0]: int(r[1]) for r in status_rows}
    p_all = status_counts.get("Present", 0)
    l_all = status_counts.get("Late", 0)
    a_all = status_counts.get("Absent", 0)
    e_all = status_counts.get("Excused", 0)
    total_all = p_all + l_all + a_all + e_all
    pct_all = round(((p_all + l_all) / total_all) * 100, 1) if total_all > 0 else 0.0

    history_pagination = (
        Attendance.query.options(
            joinedload(Attendance.school_class),
            joinedload(Attendance.section),
        )
        .filter(Attendance.student_pk == student.id)
        .order_by(Attendance.attendance_date.desc(), Attendance.created_at.desc())
        .paginate(page=max(1, page), per_page=max(1, min(per_page, 50)), error_out=False)
    )

    history_rows = [
        {
            "attendance_code": r.attendance_code,
            "date": r.attendance_date.isoformat(),
            "class_name": r.school_class.name if r.school_class else "-",
            "section_name": r.section.name if r.section else "-",
            "check_in_time": r.check_in_time.strftime("%H:%M:%S") if r.check_in_time else "-",
            "check_out_time": r.check_out_time.strftime("%H:%M:%S") if r.check_out_time else "-",
            "total_duration": r.formatted_duration,
            "status": r.status,
            "verification_method": r.verification_method,
            "verification_label": _format_verification_label(r.verification_method),
            "marked_by": r.marked_by_name,
            "remarks": r.remarks or "-",
        }
        for r in history_pagination.items
    ]

    correction_logs = (
        AuditLog.query.filter(
            AuditLog.action.in_(["ATTENDANCE_MANUAL_CORRECTION", "ATTENDANCE_MANUAL_ENTRY"]),
            AuditLog.details.ilike(f"%{student.student_id}%"),
        )
        .order_by(AuditLog.created_at.desc())
        .limit(10)
        .all()
    )

    return {
        "overall": {
            "present": p_all,
            "late": l_all,
            "absent": a_all,
            "excused": e_all,
            "total": total_all,
            "attendance_pct": pct_all,
        },
        "calendar": get_student_month_calendar(student, target_year, target_month),
        "history": history_rows,
        "history_pagination": {
            "page": history_pagination.page,
            "per_page": history_pagination.per_page,
            "total": history_pagination.total,
            "pages": history_pagination.pages or 1,
            "has_prev": history_pagination.has_prev,
            "has_next": history_pagination.has_next,
        },
        "correction_logs": correction_logs,
    }


def get_class_wise_overview(
    academic_session_id: Optional[int] = None,
    target_date: Optional[date] = None,
    user=None,
) -> Dict[str, Any]:
    """Build Nursery-to-Grade-12 class cards with real enrolled, attendance, and session stats."""
    curr_sess = get_current_academic_session()
    eff_session_id = academic_session_id or (curr_sess.id if curr_sess else None)
    eff_date = target_date or get_app_today()

    unrestricted, permitted_classes, permitted_sections = get_permitted_class_section_scope(user)

    cls_query = SchoolClass.query.filter_by(is_active=True)
    if eff_session_id:
        cls_query = cls_query.filter_by(academic_session_id=eff_session_id)
    if not unrestricted:
        if not permitted_classes:
            return {"academic_session_id": eff_session_id, "target_date": eff_date, "classes": [], "chart": {"labels": [], "present": [], "late": [], "absent": [], "rates": []}}
        cls_query = cls_query.filter(SchoolClass.id.in_(permitted_classes))

    classes = cls_query.order_by(SchoolClass.numeric_level.asc(), SchoolClass.name.asc()).all()
    if not classes:
        return {"academic_session_id": eff_session_id, "target_date": eff_date, "classes": [], "chart": {"labels": [], "present": [], "late": [], "absent": [], "rates": []}}

    class_ids = [c.id for c in classes]

    sec_q = Section.query.options(joinedload(Section.class_teacher)).filter(
        Section.class_id.in_(class_ids), Section.is_active.is_(True)
    )
    if not unrestricted:
        sec_q = sec_q.filter(Section.id.in_(permitted_sections))
    sections = sec_q.order_by(Section.name.asc()).all()
    sections_by_class: Dict[int, List[Section]] = {}
    for s in sections:
        sections_by_class.setdefault(s.class_id, []).append(s)

    # Batch student counts per (class_id, section_id)
    stu_q = db.session.query(Student.class_id, Student.section_id, func.count(Student.id)).filter(
        Student.class_id.in_(class_ids), Student.is_active.is_(True)
    )
    if not unrestricted:
        stu_q = stu_q.filter(Student.section_id.in_(permitted_sections))
    stu_rows = stu_q.group_by(Student.class_id, Student.section_id).all()
    stu_by_sec = {(r[0], r[1]): int(r[2]) for r in stu_rows}

    # Batch attendance counts on target_date per (class_id, section_id, status)
    att_q = db.session.query(
        Attendance.class_id, Attendance.section_id, Attendance.status, func.count(Attendance.id)
    ).filter(Attendance.class_id.in_(class_ids), Attendance.attendance_date == eff_date)
    if not unrestricted:
        att_q = att_q.filter(Attendance.section_id.in_(permitted_sections))
    att_rows = att_q.group_by(Attendance.class_id, Attendance.section_id, Attendance.status).all()
    att_by_sec = {(r[0], r[1], r[2]): int(r[3]) for r in att_rows}

    # Batch sessions on target_date
    sess_q = AttendanceSession.query.filter(
        AttendanceSession.class_id.in_(class_ids), AttendanceSession.session_date == eff_date
    )
    if not unrestricted:
        sess_q = sess_q.filter(AttendanceSession.section_id.in_(permitted_sections))
    sess_map = {(s.class_id, s.section_id): s for s in sess_q.all()}

    class_cards: List[Dict[str, Any]] = []
    chart_labels: List[str] = []
    chart_present: List[int] = []
    chart_late: List[int] = []
    chart_absent: List[int] = []
    chart_rates: List[float] = []

    for cls in classes:
        cls_sections = sections_by_class.get(cls.id, [])
        sec_stats: List[Dict[str, Any]] = []
        c_total = 0
        c_present = 0
        c_late = 0
        c_absent = 0
        open_count = 0
        closed_count = 0

        for sec in cls_sections:
            st_cnt = stu_by_sec.get((cls.id, sec.id), 0)
            p_cnt = att_by_sec.get((cls.id, sec.id, "Present"), 0)
            l_cnt = att_by_sec.get((cls.id, sec.id, "Late"), 0)
            a_cnt = att_by_sec.get((cls.id, sec.id, "Absent"), 0)
            att_sess = sess_map.get((cls.id, sec.id))
            sess_state = att_sess.status if att_sess else "not_opened"
            if sess_state == "open":
                open_count += 1
            elif sess_state == "closed":
                closed_count += 1

            c_total += st_cnt
            c_present += p_cnt
            c_late += l_cnt
            c_absent += a_cnt

            sec_rate = round(((p_cnt + l_cnt) / st_cnt) * 100, 1) if st_cnt > 0 else 0.0
            sec_stats.append({
                "section_id": sec.id,
                "section_name": sec.name,
                "room_number": sec.room_number or "-",
                "teacher_name": sec.class_teacher.full_name if sec.class_teacher else "Unassigned",
                "total_students": st_cnt,
                "present": p_cnt,
                "late": l_cnt,
                "absent": a_cnt,
                "rate": sec_rate,
                "session_id": att_sess.id if att_sess else None,
                "session_status": sess_state,
            })

        c_rate = round(((c_present + c_late) / c_total) * 100, 1) if c_total > 0 else 0.0
        if open_count > 0:
            active_status = f"Open ({open_count}/{len(cls_sections)})"
            status_badge = "open"
        elif closed_count > 0 and closed_count == len(cls_sections):
            active_status = "Closed"
            status_badge = "closed"
        elif closed_count > 0:
            active_status = f"Partial ({closed_count}/{len(cls_sections)} Closed)"
            status_badge = "closed"
        else:
            active_status = "Not Started"
            status_badge = "idle"

        class_cards.append({
            "class_id": cls.id,
            "class_name": cls.name,
            "numeric_level": cls.numeric_level,
            "section_count": len(cls_sections),
            "total_students": c_total,
            "present": c_present,
            "late": c_late,
            "absent": c_absent,
            "unmarked": max(0, c_total - (c_present + c_late + c_absent)),
            "attendance_pct": c_rate,
            "active_session_label": active_status,
            "active_session_badge": status_badge,
            "sections": sec_stats,
        })

        chart_labels.append(cls.name)
        chart_present.append(c_present)
        chart_late.append(c_late)
        chart_absent.append(c_absent)
        chart_rates.append(c_rate)

    return {
        "academic_session_id": eff_session_id,
        "target_date": eff_date,
        "classes": class_cards,
        "chart": {
            "labels": chart_labels,
            "present": chart_present,
            "late": chart_late,
            "absent": chart_absent,
            "rates": chart_rates,
        },
    }


def get_class_detail_analytics(
    class_id: int,
    target_date: Optional[date] = None,
    user=None,
) -> Optional[Dict[str, Any]]:
    """Return section-wise stats, 14-day history chart, and attendance records for one class."""
    cls = db.session.get(SchoolClass, class_id)
    if cls is None:
        return None

    unrestricted, permitted_classes, permitted_sections = get_permitted_class_section_scope(user)
    if not unrestricted and class_id not in permitted_classes:
        return None

    eff_date = target_date or get_app_today()
    overview = get_class_wise_overview(
        academic_session_id=cls.academic_session_id,
        target_date=eff_date,
        user=user,
    )
    class_card = next((c for c in overview["classes"] if c["class_id"] == class_id), None)
    if class_card is None:
        return None

    # 14-day historical trend for this class
    start_14 = eff_date - timedelta(days=13)
    hist_q = db.session.query(
        Attendance.attendance_date, Attendance.status, func.count(Attendance.id)
    ).filter(
        Attendance.class_id == class_id,
        Attendance.attendance_date >= start_14,
        Attendance.attendance_date <= eff_date,
    )
    if not unrestricted:
        hist_q = hist_q.filter(Attendance.section_id.in_(permitted_sections))
    hist_rows = hist_q.group_by(Attendance.attendance_date, Attendance.status).all()
    hist_map = {(r[0], r[1]): int(r[2]) for r in hist_rows}

    trend_labels: List[str] = []
    trend_present: List[int] = []
    trend_late: List[int] = []
    trend_absent: List[int] = []
    for offset in range(14):
        d = start_14 + timedelta(days=offset)
        trend_labels.append(d.strftime("%b %d"))
        trend_present.append(hist_map.get((d, "Present"), 0))
        trend_late.append(hist_map.get((d, "Late"), 0))
        trend_absent.append(hist_map.get((d, "Absent"), 0))

    rec_q = (
        Attendance.query.options(
            joinedload(Attendance.section),
            joinedload(Attendance.student),
        )
        .filter(Attendance.class_id == class_id, Attendance.attendance_date == eff_date)
    )
    if not unrestricted:
        rec_q = rec_q.filter(Attendance.section_id.in_(permitted_sections))
    day_records = rec_q.order_by(Attendance.section_id.asc(), Attendance.student_code.asc()).all()

    serialized_records = [
        {
            "attendance_code": r.attendance_code,
            "student_id": r.student_code,
            "student_name": r.student_name,
            "section_name": r.section.name if r.section else "-",
            "date": r.attendance_date.isoformat(),
            "check_in_time": r.check_in_time.strftime("%H:%M:%S") if r.check_in_time else "-",
            "check_out_time": r.check_out_time.strftime("%H:%M:%S") if r.check_out_time else "-",
            "total_duration": r.formatted_duration,
            "status": r.status,
            "verification": _format_verification_label(r.verification_method),
            "remarks": r.remarks or "-",
        }
        for r in day_records
    ]

    return {
        "class_info": class_card,
        "academic_session_name": cls.academic_session.name if cls.academic_session else "-",
        "target_date": eff_date.isoformat(),
        "trend": {
            "labels": trend_labels,
            "present": trend_present,
            "late": trend_late,
            "absent": trend_absent,
        },
        "records": serialized_records,
    }


def get_dynamic_dashboard_data(
    academic_session_id: Optional[int] = None,
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
    att_date: Optional[date] = None,
    attendance_session_id: Optional[int] = None,
    status: Optional[str] = None,
    verification_method: Optional[str] = None,
    search: Optional[str] = None,
    sort_by: str = "check_in_time",
    sort_dir: str = "asc",
    page: int = 1,
    per_page: int = 12,
    user=None,
) -> Dict[str, Any]:
    """Compute filtered dashboard KPIs, Chart.js datasets, and paginated attendance table."""
    curr_sess = get_current_academic_session()
    eff_session_id = academic_session_id or (curr_sess.id if curr_sess else None)
    eff_date = att_date or get_app_today()
    unrestricted, permitted_classes, permitted_sections = get_permitted_class_section_scope(user)

    # 1) Total students matching session/class/section/scope
    stu_q = Student.query.filter(Student.is_active.is_(True))
    if eff_session_id:
        stu_q = stu_q.filter(Student.academic_session_id == eff_session_id)
    if class_id:
        stu_q = stu_q.filter(Student.class_id == class_id)
    if section_id:
        stu_q = stu_q.filter(Student.section_id == section_id)
    if not unrestricted:
        if not permitted_sections:
            stu_q = stu_q.filter(Student.id == -1)
        else:
            stu_q = stu_q.filter(Student.section_id.in_(permitted_sections))
    total_students = stu_q.count()

    # 2) Active open attendance sessions count
    sess_q = AttendanceSession.query.filter(AttendanceSession.status == "open")
    if eff_session_id:
        sess_q = sess_q.filter(AttendanceSession.academic_session_id == eff_session_id)
    if class_id:
        sess_q = sess_q.filter(AttendanceSession.class_id == class_id)
    if section_id:
        sess_q = sess_q.filter(AttendanceSession.section_id == section_id)
    if att_date is not None:
        sess_q = sess_q.filter(AttendanceSession.session_date == att_date)
    if not unrestricted:
        if not permitted_sections:
            sess_q = sess_q.filter(AttendanceSession.id == -1)
        else:
            sess_q = sess_q.filter(AttendanceSession.section_id.in_(permitted_sections))
    active_sessions = sess_q.count()

    # 3) Attendance query matching all active filters
    att_base = Attendance.query.options(
        joinedload(Attendance.school_class),
        joinedload(Attendance.section),
    )
    if eff_session_id:
        att_base = att_base.filter(Attendance.academic_session_id == eff_session_id)
    if class_id:
        att_base = att_base.filter(Attendance.class_id == class_id)
    if section_id:
        att_base = att_base.filter(Attendance.section_id == section_id)
    if eff_date:
        att_base = att_base.filter(Attendance.attendance_date == eff_date)
    if attendance_session_id:
        att_base = att_base.filter(Attendance.attendance_session_id == attendance_session_id)
    if not unrestricted:
        if not permitted_sections:
            att_base = att_base.filter(Attendance.id == -1)
        else:
            att_base = att_base.filter(Attendance.section_id.in_(permitted_sections))

    if status in VALID_ATTENDANCE_STATUSES:
        att_filtered = att_base.filter(Attendance.status == status)
    else:
        att_filtered = att_base

    if verification_method:
        if verification_method == "face":
            att_filtered = att_filtered.filter(
                Attendance.verification_method.in_(["face_auto", "face_manual_verified"])
            )
        elif verification_method == "manual":
            att_filtered = att_filtered.filter(
                Attendance.verification_method.in_(["manual_entry", "manual_corrected", "session_close_auto"])
            )
        elif verification_method in (
            "face_auto",
            "face_manual_verified",
            "manual_entry",
            "manual_corrected",
            "session_close_auto",
        ):
            att_filtered = att_filtered.filter(Attendance.verification_method == verification_method)

    cleaned_search = (search or "").strip()
    if cleaned_search:
        att_filtered = att_filtered.filter(
            or_(
                Attendance.student_code.ilike(f"%{cleaned_search}%"),
                Attendance.student_name.ilike(f"%{cleaned_search}%"),
            )
        )

    # Aggregate counts for KPI cards
    status_rows = (
        att_filtered.with_entities(Attendance.status, func.count(Attendance.id))
        .group_by(Attendance.status)
        .all()
    )
    status_counts = {r[0]: int(r[1]) for r in status_rows}
    present_count = status_counts.get("Present", 0)
    late_count = status_counts.get("Late", 0)
    absent_count = status_counts.get("Absent", 0)
    total_marked = present_count + late_count + absent_count
    denom = total_students if (not status and not verification_method and not cleaned_search and not attendance_session_id and total_students > 0) else total_marked
    attendance_pct = round(((present_count + late_count) / denom) * 100, 1) if denom > 0 else 0.0

    # Sorting
    sort_dir_clean = "desc" if (sort_dir or "").lower() == "desc" else "asc"
    sort_col_map = {
        "name": Attendance.student_name,
        "student_id": Attendance.student_code,
        "check_in_time": Attendance.check_in_time,
        "status": Attendance.status,
    }
    order_col = sort_col_map.get(sort_by, Attendance.check_in_time)
    order_expr = order_col.desc() if sort_dir_clean == "desc" else order_col.asc()
    pagination = att_filtered.order_by(order_expr, Attendance.student_code.asc()).paginate(
        page=max(1, page), per_page=max(1, min(per_page, 100)), error_out=False
    )

    records_payload = [
        {
            "attendance_code": r.attendance_code,
            "student_pk": r.student_pk,
            "student_id": r.student_code,
            "student_name": r.student_name,
            "class_name": r.school_class.name if r.school_class else "-",
            "section_name": r.section.name if r.section else "-",
            "date": r.attendance_date.strftime("%Y-%m-%d"),
            "check_in_time": r.check_in_time.strftime("%H:%M:%S") if r.check_in_time else "-",
            "check_out_time": r.check_out_time.strftime("%H:%M:%S") if r.check_out_time else "-",
            "total_duration": r.formatted_duration,
            "checked_out": r.is_checked_out,
            "status": r.status,
            "verification_method": r.verification_method,
            "verification_label": _format_verification_label(r.verification_method),
            "remarks": r.remarks or "-",
        }
        for r in pagination.items
    ]

    # Charts (respecting session/class/section/scope)
    daily_chart = {
        "labels": ["Present", "Late", "Absent", "Unmarked"],
        "values": [
            present_count,
            late_count,
            absent_count,
            max(0, total_students - total_marked) if not status else 0,
        ],
    }

    def _build_trend_filter(start_d: date, end_d: date):
        q = db.session.query(
            Attendance.attendance_date, Attendance.status, func.count(Attendance.id)
        ).filter(Attendance.attendance_date >= start_d, Attendance.attendance_date <= end_d)
        if eff_session_id:
            q = q.filter(Attendance.academic_session_id == eff_session_id)
        if class_id:
            q = q.filter(Attendance.class_id == class_id)
        if section_id:
            q = q.filter(Attendance.section_id == section_id)
        if not unrestricted:
            if not permitted_sections:
                q = q.filter(Attendance.id == -1)
            else:
                q = q.filter(Attendance.section_id.in_(permitted_sections))
        return q.group_by(Attendance.attendance_date, Attendance.status).all()

    week_start = eff_date - timedelta(days=6)
    weekly_map = {(r[0], r[1]): int(r[2]) for r in _build_trend_filter(week_start, eff_date)}
    weekly_labels: List[str] = []
    weekly_present: List[int] = []
    weekly_late: List[int] = []
    weekly_absent: List[int] = []
    for offset in range(7):
        d = week_start + timedelta(days=offset)
        weekly_labels.append(d.strftime("%a %d"))
        weekly_present.append(weekly_map.get((d, "Present"), 0))
        weekly_late.append(weekly_map.get((d, "Late"), 0))
        weekly_absent.append(weekly_map.get((d, "Absent"), 0))

    month_start = eff_date - timedelta(days=29)
    monthly_map = {(r[0], r[1]): int(r[2]) for r in _build_trend_filter(month_start, eff_date)}
    monthly_labels: List[str] = []
    monthly_rates: List[float] = []
    for offset in range(30):
        d = month_start + timedelta(days=offset)
        p = monthly_map.get((d, "Present"), 0)
        l = monthly_map.get((d, "Late"), 0)
        a = monthly_map.get((d, "Absent"), 0)
        tot = p + l + a
        monthly_labels.append(d.strftime("%b %d"))
        monthly_rates.append(round(((p + l) / tot) * 100, 1) if tot > 0 else 0.0)

    class_overview = get_class_wise_overview(
        academic_session_id=eff_session_id,
        target_date=eff_date,
        user=user,
    )

    return {
        "kpis": {
            "total_students": total_students,
            "total_present": present_count,
            "total_absent": absent_count,
            "total_late": late_count,
            "attendance_pct": attendance_pct,
            "active_sessions": active_sessions,
            "total_teachers": Teacher.query.filter_by(is_active=True).count(),
        },
        "daily_chart": daily_chart,
        "weekly_chart": {
            "labels": weekly_labels,
            "present": weekly_present,
            "late": weekly_late,
            "absent": weekly_absent,
        },
        "monthly_chart": {
            "labels": monthly_labels,
            "rates": monthly_rates,
        },
        "class_stats": class_overview["classes"],
        "records": records_payload,
        "pagination": {
            "page": pagination.page,
            "per_page": pagination.per_page,
            "total": pagination.total,
            "pages": pagination.pages or 1,
            "has_prev": pagination.has_prev,
            "has_next": pagination.has_next,
        },
    }


def get_dashboard_metrics(target_date: Optional[date] = None) -> Dict:
    """Compute KPI cards, daily/weekly/monthly charts, and class-wise statistics scoped to user."""
    today = target_date or get_app_today()
    current_session = get_current_academic_session()
    session_filter = {"academic_session_id": current_session.id} if current_session else {}
    unrestricted, permitted_classes, permitted_sections = get_permitted_class_section_scope()

    stu_q = Student.query.filter_by(is_active=True, **session_filter)
    if not unrestricted:
        stu_q = stu_q.filter(Student.section_id.in_(permitted_sections)) if permitted_sections else stu_q.filter(Student.id == -1)
    total_students = stu_q.count()
    total_teachers = Teacher.query.filter_by(is_active=True).count()

    today_att_q = Attendance.query.filter_by(attendance_date=today, **session_filter)
    if not unrestricted:
        today_att_q = today_att_q.filter(Attendance.section_id.in_(permitted_sections)) if permitted_sections else today_att_q.filter(Attendance.id == -1)
    today_records = today_att_q.all()
    present_today = sum(1 for r in today_records if r.status == "Present")
    late_today = sum(1 for r in today_records if r.status == "Late")
    absent_today = sum(1 for r in today_records if r.status == "Absent")

    # Overall attendance percentage across recorded attendance entries in active session
    marked_q = Attendance.query.filter_by(**session_filter)
    attended_q = Attendance.query.filter(
        Attendance.status.in_(["Present", "Late"]),
        *([Attendance.academic_session_id == current_session.id] if current_session else []),
    )
    if not unrestricted:
        if permitted_sections:
            marked_q = marked_q.filter(Attendance.section_id.in_(permitted_sections))
            attended_q = attended_q.filter(Attendance.section_id.in_(permitted_sections))
        else:
            marked_q = marked_q.filter(Attendance.id == -1)
            attended_q = attended_q.filter(Attendance.id == -1)
    total_marked = marked_q.count()
    total_attended = attended_q.count()
    overall_pct = round((total_attended / total_marked) * 100, 1) if total_marked > 0 else 0.0

    # Daily breakdown (Today)
    daily_chart = {
        "labels": ["Present", "Late", "Absent", "Unmarked"],
        "values": [
            present_today,
            late_today,
            absent_today,
            max(0, total_students - (present_today + late_today + absent_today)),
        ],
    }

    # Weekly attendance chart (last 7 days)
    week_start = today - timedelta(days=6)
    weekly_labels: List[str] = []
    weekly_present: List[int] = []
    weekly_late: List[int] = []
    weekly_absent: List[int] = []

    weekly_q = db.session.query(Attendance.attendance_date, Attendance.status, func.count(Attendance.id)).filter(
        Attendance.attendance_date >= week_start, Attendance.attendance_date <= today
    )
    if not unrestricted:
        weekly_q = weekly_q.filter(Attendance.section_id.in_(permitted_sections)) if permitted_sections else weekly_q.filter(Attendance.id == -1)
    weekly_rows = weekly_q.group_by(Attendance.attendance_date, Attendance.status).all()
    weekly_map: Dict[Tuple[date, str], int] = {(d, s): c for d, s, c in weekly_rows}

    for offset in range(7):
        d = week_start + timedelta(days=offset)
        weekly_labels.append(d.strftime("%a %d"))
        weekly_present.append(weekly_map.get((d, "Present"), 0))
        weekly_late.append(weekly_map.get((d, "Late"), 0))
        weekly_absent.append(weekly_map.get((d, "Absent"), 0))

    # Monthly attendance chart (last 30 days)
    month_start = today - timedelta(days=29)
    monthly_q = db.session.query(Attendance.attendance_date, Attendance.status, func.count(Attendance.id)).filter(
        Attendance.attendance_date >= month_start, Attendance.attendance_date <= today
    )
    if not unrestricted:
        monthly_q = monthly_q.filter(Attendance.section_id.in_(permitted_sections)) if permitted_sections else monthly_q.filter(Attendance.id == -1)
    monthly_rows = monthly_q.group_by(Attendance.attendance_date, Attendance.status).all()
    monthly_map: Dict[Tuple[date, str], int] = {(d, s): c for d, s, c in monthly_rows}
    monthly_labels: List[str] = []
    monthly_rates: List[float] = []
    for offset in range(30):
        d = month_start + timedelta(days=offset)
        p = monthly_map.get((d, "Present"), 0)
        l = monthly_map.get((d, "Late"), 0)
        a = monthly_map.get((d, "Absent"), 0)
        tot = p + l + a
        monthly_labels.append(d.strftime("%b %d"))
        monthly_rates.append(round(((p + l) / tot) * 100, 1) if tot > 0 else 0.0)

    # Class-wise statistics for today (and overall)
    classes_query = SchoolClass.query.filter_by(is_active=True)
    if current_session:
        classes_query = classes_query.filter_by(academic_session_id=current_session.id)
    if not unrestricted:
        classes_query = classes_query.filter(SchoolClass.id.in_(permitted_classes)) if permitted_classes else classes_query.filter(SchoolClass.id == -1)
    classes = classes_query.order_by(SchoolClass.numeric_level.asc(), SchoolClass.name.asc()).all()

    class_stats: List[Dict] = []
    for cls in classes:
        cls_stu_q = Student.query.filter_by(class_id=cls.id, is_active=True)
        if not unrestricted:
            cls_stu_q = cls_stu_q.filter(Student.section_id.in_(permitted_sections)) if permitted_sections else cls_stu_q.filter(Student.id == -1)
        enrolled = cls_stu_q.count()
        cls_today = [r for r in today_records if r.class_id == cls.id]
        c_present = sum(1 for r in cls_today if r.status == "Present")
        c_late = sum(1 for r in cls_today if r.status == "Late")
        c_absent = sum(1 for r in cls_today if r.status == "Absent")
        c_rate = round(((c_present + c_late) / enrolled) * 100, 1) if enrolled > 0 else 0.0
        class_stats.append({
            "class_id": cls.id,
            "class_name": cls.name,
            "enrolled": enrolled,
            "present": c_present,
            "late": c_late,
            "absent": c_absent,
            "rate": c_rate,
        })

    recent_q = Attendance.query
    if not unrestricted:
        recent_q = recent_q.filter(Attendance.section_id.in_(permitted_sections)) if permitted_sections else recent_q.filter(Attendance.id == -1)
    recent_records = (
        recent_q.order_by(Attendance.attendance_date.desc(), Attendance.created_at.desc())
        .limit(12)
        .all()
    )

    return {
        "today": today,
        "current_session": current_session,
        "total_students": total_students,
        "total_teachers": total_teachers,
        "present_today": present_today,
        "absent_today": absent_today,
        "late_today": late_today,
        "overall_pct": overall_pct,
        "daily_chart": daily_chart,
        "weekly_chart": {
            "labels": weekly_labels,
            "present": weekly_present,
            "late": weekly_late,
            "absent": weekly_absent,
        },
        "monthly_chart": {
            "labels": monthly_labels,
            "rates": monthly_rates,
        },
        "class_stats": class_stats,
        "recent_records": recent_records,
    }
