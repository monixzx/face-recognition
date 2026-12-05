"""Live webcam attendance, manual attendance/correction, session closing, reports & CSV export."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models import (
    AcademicSession,
    Attendance,
    AttendanceSession,
    FaceTemplate,
    SchoolClass,
    Section,
    Student,
)
from app.security import (
    can_access_class_section,
    get_permitted_class_section_scope,
    record_audit,
    staff_required,
)
from app.services.attendance_service import (
    VALID_ATTENDANCE_STATUSES,
    checkout_student_attendance,
    close_daily_session,
    get_available_session_dates,
    get_class_detail_analytics,
    get_class_wise_overview,
    get_current_academic_session,
    get_daily_attendance_roster,
    get_session_details,
    list_attendance_sessions,
    mark_student_attendance,
    open_daily_session,
)
from app.services.export_service import (
    export_attendance_csv,
    group_attendance_by_class,
    query_attendance_records,
)
from app.services.face_service import face_service
from app.timezone import get_app_today

attendance_bp = Blueprint("attendance", __name__, url_prefix="/attendance")


def _get_scoped_classes_and_sections(academic_session_id: int | None = None):
    """Load active classes and sections filtered by academic session and teacher permissions."""
    current_session = get_current_academic_session()
    eff_sess_id = academic_session_id or (current_session.id if current_session else None)
    unrestricted, permitted_classes, permitted_sections = get_permitted_class_section_scope()

    classes_q = SchoolClass.query.filter_by(is_active=True)
    if eff_sess_id:
        classes_q = classes_q.filter_by(academic_session_id=eff_sess_id)
    if not unrestricted:
        if permitted_classes:
            classes_q = classes_q.filter(SchoolClass.id.in_(permitted_classes))
        else:
            classes_q = classes_q.filter(SchoolClass.id == -1)
    classes = classes_q.order_by(SchoolClass.numeric_level.asc(), SchoolClass.name.asc()).all()

    sections_q = (
        Section.query.join(SchoolClass, Section.class_id == SchoolClass.id)
        .filter(Section.is_active.is_(True), SchoolClass.is_active.is_(True))
    )
    if eff_sess_id:
        sections_q = sections_q.filter(SchoolClass.academic_session_id == eff_sess_id)
    if not unrestricted:
        if permitted_sections:
            sections_q = sections_q.filter(Section.id.in_(permitted_sections))
        else:
            sections_q = sections_q.filter(Section.id == -1)
    sections = sections_q.order_by(SchoolClass.numeric_level.asc(), Section.class_id.asc(), Section.name.asc()).all()
    return classes, sections


def _parse_optional_time(raw_time: str | None) -> tuple[bool, time | None]:
    """Parse optional HH:MM or HH:MM:SS time string."""
    cleaned = (raw_time or "").strip()
    if not cleaned:
        return True, None
    try:
        parts = [int(p) for p in cleaned.split(":")]
        if len(parts) == 2:
            return True, time(parts[0], parts[1], 0)
        if len(parts) == 3:
            return True, time(parts[0], parts[1], parts[2])
    except (ValueError, TypeError):
        pass
    return False, None


@attendance_bp.route("/live")
@staff_required
def live():
    """Render live automatic webcam attendance & manual fallback page."""
    req_class_id = request.args.get("class_id", type=int)
    req_section_id = request.args.get("section_id", type=int)
    if (req_class_id or req_section_id) and not can_access_class_section(
        class_id=req_class_id, section_id=req_section_id
    ):
        abort(403)

    classes, sections = _get_scoped_classes_and_sections()

    selected_class_id = req_class_id or (classes[0].id if classes else None)
    selected_section_id = req_section_id
    if not selected_section_id and selected_class_id:
        first_sec = next((s for s in sections if s.class_id == selected_class_id), None)
        selected_section_id = first_sec.id if first_sec else None

    raw_date = (request.args.get("date") or "").strip()
    today_date = get_app_today()
    if raw_date:
        try:
            today_str = date.fromisoformat(raw_date).isoformat()
        except ValueError:
            today_str = today_date.isoformat()
    else:
        today_str = today_date.isoformat()

    return render_template(
        "attendance/live.html",
        classes=classes,
        sections=sections,
        selected_class_id=selected_class_id,
        selected_section_id=selected_section_id,
        today_str=today_str,
        auto_threshold=current_app.config.get("FACE_CONFIDENCE_AUTO_THRESHOLD", 0.74),
        review_threshold=current_app.config.get("FACE_CONFIDENCE_REVIEW_THRESHOLD", 0.58),
    )


@attendance_bp.route("/api/roster")
@staff_required
def api_roster():
    """Return class/section roster and current day attendance status as JSON."""
    class_id = request.args.get("class_id", type=int)
    section_id = request.args.get("section_id", type=int)
    date_str = request.args.get("date") or get_app_today().isoformat()

    if not class_id or not section_id:
        return jsonify({"ok": False, "message": "Class and Section are required."}), 400

    if not can_access_class_section(class_id=class_id, section_id=section_id):
        return jsonify({"ok": False, "message": "You are not authorized for this Class and Section."}), 403

    try:
        att_date = date.fromisoformat(date_str)
    except ValueError:
        return jsonify({"ok": False, "message": "Invalid date format."}), 400

    students = (
        Student.query.options(joinedload(Student.face_template))
        .filter_by(class_id=class_id, section_id=section_id, is_active=True)
        .order_by(Student.roll_number.asc())
        .all()
    )

    records = Attendance.query.filter_by(
        attendance_date=att_date,
        class_id=class_id,
        section_id=section_id,
    ).all()
    rec_map = {r.student_pk: r for r in records}

    daily_session = AttendanceSession.query.filter_by(
        session_date=att_date,
        class_id=class_id,
        section_id=section_id,
    ).first()

    roster = []
    for st in students:
        rec = rec_map.get(st.id)
        roster.append({
            "student_pk": st.id,
            "student_id": st.student_id,
            "full_name": st.full_name,
            "roll_number": st.roll_number,
            "has_face": st.has_face_registered,
            "biometric_consent": st.biometric_consent,
            "alternative_only": st.alternative_attendance_only,
            "status": rec.status if rec else "Unmarked",
            "check_in_time": rec.check_in_time.strftime("%H:%M:%S") if rec and rec.check_in_time else "-",
            "check_out_time": rec.check_out_time.strftime("%H:%M:%S") if rec and rec.check_out_time else "-",
            "total_duration": rec.formatted_duration if rec else "-",
            "checked_out": bool(rec and rec.check_out_time is not None),
            "can_checkout": bool(rec and rec.check_in_time is not None and rec.check_out_time is None and rec.status in ("Present", "Late")),
            "verification_method": rec.verification_method if rec else None,
            "confidence_score": rec.confidence_score if rec else None,
        })

    return jsonify({
        "ok": True,
        "session_status": daily_session.status if daily_session else "open",
        "late_cutoff": daily_session.late_cutoff_time if daily_session else current_app.config.get("LATE_ARRIVAL_CUTOFF_TIME", "09:15"),
        "roster": roster,
    })


@attendance_bp.route("/api/recognize", methods=["POST"])
@staff_required
def api_recognize():
    """Recognize student face from webcam frame and automatically record attendance."""
    data = request.get_json(silent=True) or {}
    frame = data.get("frame")
    raw_class_id = data.get("class_id")
    raw_section_id = data.get("section_id")
    if raw_class_id is None or raw_section_id is None:
        return jsonify({"ok": False, "status": "error", "message": "Select a valid Class and Section."}), 400
    try:
        class_id = int(raw_class_id)
        section_id = int(raw_section_id)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "status": "error", "message": "Select a valid Class and Section."}), 400

    if not can_access_class_section(class_id=class_id, section_id=section_id):
        return jsonify({"ok": False, "status": "error", "message": "You are not authorized for this Class and Section."}), 403

    date_str = data.get("date") or get_app_today().isoformat()
    try:
        att_date = date.fromisoformat(date_str)
    except ValueError:
        return jsonify({"ok": False, "status": "error", "message": "Invalid attendance date."}), 400

    if not frame:
        return jsonify({"ok": False, "status": "error", "message": "No camera frame received."}), 400

    daily_session = AttendanceSession.query.filter_by(
        session_date=att_date,
        class_id=class_id,
        section_id=section_id,
    ).first()
    if daily_session and daily_session.status == "closed":
        return jsonify({
            "ok": False,
            "status": "session_closed",
            "message": "This attendance session is closed. Use manual correction if an update is needed.",
        }), 400

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    # Load consented, non-expired encrypted templates for selected class & section
    rows = (
        db.session.query(
            Student.id,
            Student.student_id,
            Student.full_name,
            FaceTemplate.encrypted_template,
            FaceTemplate.template_hash,
        )
        .join(FaceTemplate, FaceTemplate.student_pk == Student.id)
        .filter(
            Student.class_id == class_id,
            Student.section_id == section_id,
            Student.is_active.is_(True),
            Student.biometric_consent.is_(True),
            Student.alternative_attendance_only.is_(False),
            FaceTemplate.retention_expires_at >= now_utc,
        )
        .all()
    )

    candidates = [(r[0], r[1], r[2], r[3], r[4]) for r in rows]
    multi_face = bool(data.get("multi_face", False))

    if multi_face:
        multi_res = face_service.match_multiple_faces_against_templates(frame, candidates)
        if not multi_res.ok or multi_res.face_count == 0:
            return jsonify({
                "ok": False,
                "multi_face": True,
                "status": "no_face",
                "face_count": 0,
                "message": multi_res.message,
                "marked_count": 0,
                "already_marked_count": 0,
                "needs_verification_count": 0,
                "unrecognized_count": 0,
                "marked_students": [],
                "results": [],
            })

        face_results = []
        marked_count = 0
        already_marked_count = 0
        already_checked_out_count = 0
        needs_verification_count = 0
        unrecognized_count = 0
        marked_names: list[str] = []
        already_checked_in_students: list[dict] = []

        for item in multi_res.results:
            bbox_list = list(item.bbox) if item.bbox else None
            if item.status == "auto_matched" and item.student_pk is not None:
                student = db.session.get(Student, item.student_pk)
                if student is None:
                    unrecognized_count += 1
                    face_results.append({
                        "status": "error",
                        "message": "Matched student record could not be found.",
                        "confidence": item.confidence,
                        "bbox": bbox_list,
                    })
                    continue

                marked, msg, rec = mark_student_attendance(
                    student=student,
                    att_date=att_date,
                    actor_role=current_user.role,
                    actor_name=current_user.full_name,
                    verification_method="face_auto",
                    confidence_score=item.confidence,
                )
                att_status = rec.status if rec else None
                check_in = rec.check_in_time.strftime("%H:%M:%S") if rec and rec.check_in_time else "-"
                check_out = rec.check_out_time.strftime("%H:%M:%S") if rec and rec.check_out_time else "-"
                duration = rec.formatted_duration if rec else "-"
                is_checked_out = bool(rec and rec.check_out_time is not None)
                can_checkout = bool(rec and rec.check_in_time is not None and not is_checked_out and rec.status in ("Present", "Late"))

                if marked:
                    marked_count += 1
                    item_status = "marked"
                    marked_names.append(f"{student.full_name} ({att_status or 'Present'})")
                elif is_checked_out:
                    already_marked_count += 1
                    already_checked_out_count += 1
                    item_status = "already_checked_out"
                else:
                    already_marked_count += 1
                    item_status = "already_marked"
                    already_checked_in_students.append({
                        "student_pk": student.id,
                        "student_id": student.student_id,
                        "student_name": student.full_name,
                        "attendance_status": att_status,
                        "check_in_time": check_in,
                        "can_checkout": can_checkout,
                    })

                face_results.append({
                    "status": item_status,
                    "message": msg,
                    "student_pk": student.id,
                    "student_id": student.student_id,
                    "student_name": student.full_name,
                    "attendance_status": att_status,
                    "check_in_time": check_in,
                    "check_out_time": check_out,
                    "total_duration": duration,
                    "checked_out": is_checked_out,
                    "can_checkout": can_checkout,
                    "confidence": item.confidence,
                    "bbox": bbox_list,
                })
            elif item.status == "needs_verification":
                needs_verification_count += 1
                face_results.append({
                    "status": "needs_verification",
                    "message": item.message,
                    "student_pk": item.student_pk,
                    "student_id": item.student_code,
                    "student_name": item.student_name,
                    "confidence": item.confidence,
                    "bbox": bbox_list,
                })
            else:
                unrecognized_count += 1
                face_results.append({
                    "status": item.status,
                    "message": item.message,
                    "confidence": item.confidence,
                    "bbox": bbox_list,
                })

        summary_parts: list[str] = []
        if marked_count:
            summary_parts.append(f"{marked_count} checked in")
        if already_marked_count:
            summary_parts.append(f"{already_marked_count} already marked")
        if needs_verification_count:
            summary_parts.append(f"{needs_verification_count} need verification")
        if unrecognized_count:
            summary_parts.append(f"{unrecognized_count} unrecognized/unclear")

        overall_status = (
            "marked"
            if marked_count > 0
            else "already_checked_out"
            if already_checked_out_count > 0 and already_checked_out_count == already_marked_count
            else "already_marked"
            if already_marked_count > 0
            else "needs_verification"
            if needs_verification_count > 0
            else "unrecognized"
        )
        summary_msg = f"Detected {multi_res.face_count} face(s): {', '.join(summary_parts)}."

        return jsonify({
            "ok": (marked_count > 0 or already_marked_count > 0),
            "multi_face": True,
            "status": overall_status,
            "message": summary_msg,
            "face_count": multi_res.face_count,
            "marked_count": marked_count,
            "already_marked_count": already_marked_count,
            "already_checked_out_count": already_checked_out_count,
            "needs_verification_count": needs_verification_count,
            "unrecognized_count": unrecognized_count,
            "marked_students": marked_names,
            "already_checked_in_students": already_checked_in_students,
            "results": face_results,
        })

    match = face_service.match_frame_against_templates(frame, candidates)

    if match.status == "auto_matched" and match.student_pk is not None:
        student = db.session.get(Student, match.student_pk)
        if student is None:
            return jsonify({
                "ok": False,
                "status": "error",
                "message": "Matched student record could not be found.",
            }), 404
        marked, msg, rec = mark_student_attendance(
            student=student,
            att_date=att_date,
            actor_role=current_user.role,
            actor_name=current_user.full_name,
            verification_method="face_auto",
            confidence_score=match.confidence,
        )
        is_checked_out = bool(rec and rec.check_out_time is not None)
        can_checkout = bool(rec and rec.check_in_time is not None and not is_checked_out and rec.status in ("Present", "Late"))
        resp_status = "marked" if marked else ("already_checked_out" if is_checked_out else "already_marked")
        return jsonify({
            "ok": True,
            "status": resp_status,
            "message": msg,
            "student_pk": student.id,
            "student_id": student.student_id,
            "student_name": student.full_name,
            "attendance_status": rec.status if rec else None,
            "check_in_time": rec.check_in_time.strftime("%H:%M:%S") if rec and rec.check_in_time else "-",
            "check_out_time": rec.check_out_time.strftime("%H:%M:%S") if rec and rec.check_out_time else "-",
            "total_duration": rec.formatted_duration if rec else "-",
            "checked_out": is_checked_out,
            "can_checkout": can_checkout,
            "confidence": match.confidence,
            "bbox": list(match.bbox) if match.bbox else None,
        })

    if match.status == "needs_verification":
        return jsonify({
            "ok": False,
            "status": "needs_verification",
            "message": match.message,
            "student_pk": match.student_pk,
            "student_id": match.student_code,
            "student_name": match.student_name,
            "confidence": match.confidence,
            "bbox": list(match.bbox) if match.bbox else None,
        })

    return jsonify({
        "ok": False,
        "status": match.status,
        "message": match.message,
        "confidence": match.confidence,
        "bbox": list(match.bbox) if match.bbox else None,
    })


@attendance_bp.route("/api/checkout", methods=["POST"])
@staff_required
def api_checkout():
    """Record student Check-Out timestamp on an existing checked-in attendance record."""
    data = request.get_json(silent=True) or {}
    raw_student_pk = data.get("student_pk")
    if raw_student_pk is None:
        return jsonify({"ok": False, "message": "Invalid student selection."}), 400
    try:
        student_pk = int(raw_student_pk)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "Invalid student selection."}), 400

    date_str = (data.get("date") or "").strip() or get_app_today().isoformat()
    try:
        att_date = date.fromisoformat(date_str)
    except ValueError:
        return jsonify({"ok": False, "message": "Invalid attendance date."}), 400

    out_ok, parsed_checkout = _parse_optional_time(data.get("check_out_time"))
    if not out_ok:
        return jsonify({"ok": False, "message": "Invalid check-out time format (expected HH:MM or HH:MM:SS)."}), 400

    remarks = (data.get("remarks") or "").strip()[:255] or None

    student = db.session.get(Student, student_pk)
    if student is None:
        return jsonify({"ok": False, "message": "Student not found."}), 404

    if not can_access_class_section(class_id=student.class_id, section_id=student.section_id):
        return jsonify({"ok": False, "message": "You are not authorized for this student's Class/Section."}), 403

    ok, msg, rec, err_code = checkout_student_attendance(
        student=student,
        att_date=att_date,
        actor_role=current_user.role,
        actor_name=current_user.full_name,
        explicit_check_out_time=parsed_checkout,
        remarks=remarks,
    )
    status_code = 200 if ok else (409 if err_code == "already_checked_out" else 400)
    return jsonify({
        "ok": ok,
        "status": "checked_out" if ok else err_code,
        "message": msg,
        "student_pk": student.id,
        "student_id": student.student_id,
        "student_name": student.full_name,
        "attendance_status": rec.status if rec else None,
        "check_in_time": rec.check_in_time.strftime("%H:%M:%S") if rec and rec.check_in_time else "-",
        "check_out_time": rec.check_out_time.strftime("%H:%M:%S") if rec and rec.check_out_time else "-",
        "total_duration": rec.formatted_duration if rec else "-",
        "checked_out": bool(rec and rec.check_out_time is not None),
    }), status_code


@attendance_bp.route("/api/manual", methods=["POST"])
@staff_required
def api_manual():
    """Manually mark or correct a student's attendance."""
    data = request.get_json(silent=True) or {}
    raw_student_pk = data.get("student_pk")
    if raw_student_pk is None:
        return jsonify({"ok": False, "message": "Invalid student selection."}), 400
    try:
        student_pk = int(raw_student_pk)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "Invalid student selection."}), 400

    status = (data.get("status") or "").strip()
    if status not in VALID_ATTENDANCE_STATUSES:
        return jsonify({"ok": False, "message": "Status must be Present, Absent, Late, or Excused."}), 400

    date_str = data.get("date") or get_app_today().isoformat()
    try:
        att_date = date.fromisoformat(date_str)
    except ValueError:
        return jsonify({"ok": False, "message": "Invalid attendance date."}), 400

    method = data.get("verification_method") or "manual_entry"
    if method not in ("manual_entry", "manual_corrected", "face_manual_verified"):
        method = "manual_entry"

    in_ok, parsed_checkin = _parse_optional_time(data.get("check_in_time"))
    if not in_ok:
        return jsonify({"ok": False, "message": "Invalid check-in time format (expected HH:MM or HH:MM:SS)."}), 400

    out_ok, parsed_checkout = _parse_optional_time(data.get("check_out_time"))
    if not out_ok:
        return jsonify({"ok": False, "message": "Invalid check-out time format (expected HH:MM or HH:MM:SS)."}), 400

    confidence = data.get("confidence_score")
    parsed_confidence: float | None = None
    if confidence is not None:
        try:
            parsed_confidence = float(confidence)
        except (TypeError, ValueError):
            parsed_confidence = None
    remarks = (data.get("remarks") or "").strip()[:255] or None
    allow_update = bool(data.get("allow_update", True))

    student = db.session.get(Student, student_pk)
    if student is None:
        return jsonify({"ok": False, "message": "Student not found."}), 404

    if not can_access_class_section(class_id=student.class_id, section_id=student.section_id):
        return jsonify({"ok": False, "message": "You are not authorized for this student's Class/Section."}), 403

    ok, msg, rec = mark_student_attendance(
        student=student,
        att_date=att_date,
        actor_role=current_user.role,
        actor_name=current_user.full_name,
        verification_method=method,
        explicit_status=status,
        confidence_score=parsed_confidence,
        explicit_check_in_time=parsed_checkin,
        explicit_check_out_time=parsed_checkout,
        remarks=remarks,
        allow_update=allow_update,
    )
    return jsonify({
        "ok": ok,
        "message": msg,
        "student_id": student.student_id,
        "student_name": student.full_name,
        "attendance_status": rec.status if rec else None,
        "check_in_time": rec.check_in_time.strftime("%H:%M:%S") if rec and rec.check_in_time else "-",
        "check_out_time": rec.check_out_time.strftime("%H:%M:%S") if rec and rec.check_out_time else "-",
        "total_duration": rec.formatted_duration if rec else "-",
        "verification_method": rec.verification_method if rec else None,
    }), (200 if ok else 400)


@attendance_bp.route("/session/close", methods=["POST"])
@staff_required
def close_session():
    """Close daily class/section attendance session and mark unmarked students Absent."""
    class_id = request.form.get("class_id", type=int)
    section_id = request.form.get("section_id", type=int)
    date_str = request.form.get("date") or get_app_today().isoformat()

    if not class_id or not section_id:
        flash("Select a Class and Section before closing the attendance session.", "warning")
        return redirect(url_for("attendance.live"))

    if not can_access_class_section(class_id=class_id, section_id=section_id):
        abort(403)

    try:
        att_date = date.fromisoformat(date_str)
    except ValueError:
        flash("Invalid session date.", "danger")
        return redirect(url_for("attendance.live"))

    _, absent_count = close_daily_session(
        session_date=att_date,
        class_id=class_id,
        section_id=section_id,
        actor_role=current_user.role,
        actor_name=current_user.full_name,
    )
    flash(
        f"Attendance session for {att_date.isoformat()} closed. {absent_count} unmarked student(s) marked Absent.",
        "success",
    )
    return redirect(url_for("attendance.live", class_id=class_id, section_id=section_id, date=date_str))


def _extract_report_filters() -> dict[str, str]:
    """Extract normalized report filter query parameters."""
    return {
        "academic_session_id": (request.args.get("academic_session_id") or "").strip(),
        "date": (request.args.get("date") or "").strip(),
        "date_from": (request.args.get("date_from") or "").strip(),
        "date_to": (request.args.get("date_to") or "").strip(),
        "student_id": (request.args.get("student_id") or "").strip(),
        "student_name": (request.args.get("student_name") or "").strip(),
        "class_id": (request.args.get("class_id") or "").strip(),
        "section_id": (request.args.get("section_id") or "").strip(),
        "attendance_session_id": (request.args.get("attendance_session_id") or "").strip(),
        "status": (request.args.get("status") or "").strip(),
        "verification_method": (request.args.get("verification_method") or "").strip(),
    }


def _enforce_report_filter_scope(filters: dict[str, str]) -> None:
    """Abort with 403 if a scoped teacher explicitly requests an unauthorized class/section/session."""
    cid = int(filters["class_id"]) if filters["class_id"].isdigit() else None
    sid = int(filters["section_id"]) if filters["section_id"].isdigit() else None
    if not can_access_class_section(class_id=cid, section_id=sid):
        abort(403)
    if filters["attendance_session_id"].isdigit():
        att_sess = db.session.get(AttendanceSession, int(filters["attendance_session_id"]))
        if att_sess is not None and not can_access_class_section(
            class_id=att_sess.class_id, section_id=att_sess.section_id
        ):
            abort(403)


@attendance_bp.route("/reports")
@staff_required
def reports():
    """Render class-wise attendance reports page with multi-criteria filters and CSV export."""
    filters = _extract_report_filters()
    _enforce_report_filter_scope(filters)
    records = query_attendance_records(filters)
    class_groups = group_attendance_by_class(records)

    academic_sessions = (
        AcademicSession.query.filter_by(is_active=True)
        .order_by(AcademicSession.is_current.desc(), AcademicSession.id.desc())
        .all()
    )
    filter_sess_id = int(filters["academic_session_id"]) if filters["academic_session_id"].isdigit() else None
    classes, sections = _get_scoped_classes_and_sections(academic_session_id=filter_sess_id)

    summary = {
        "total": len(records),
        "present": sum(1 for r in records if r.status == "Present"),
        "late": sum(1 for r in records if r.status == "Late"),
        "absent": sum(1 for r in records if r.status == "Absent"),
    }

    return render_template(
        "attendance/reports.html",
        records=records,
        class_groups=class_groups,
        filters=filters,
        academic_sessions=academic_sessions,
        classes=classes,
        sections=sections,
        summary=summary,
    )


@attendance_bp.route("/reports/export")
@staff_required
def export_csv():
    """Export filtered attendance records arranged class-wise as CSV strictly for authorized staff."""
    filters = _extract_report_filters()
    _enforce_report_filter_scope(filters)
    records = query_attendance_records(filters)
    school_name = current_app.config["SCHOOL_NAME"]
    csv_bytes = export_attendance_csv(records, school_name)

    class_label = "ClassWise"
    if filters["class_id"].isdigit():
        selected_cls = db.session.get(SchoolClass, int(filters["class_id"]))
        if selected_cls:
            cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", selected_cls.name).strip("_")
            if cleaned:
                class_label = cleaned

    today_iso = get_app_today().isoformat()
    record_audit(
        action="ATTENDANCE_CSV_EXPORTED",
        target_type="AttendanceReport",
        target_id=today_iso,
        details=f"Exported {len(records)} attendance rows ({class_label}) to CSV.",
    )
    db.session.commit()

    filename = f"SRRLSS_Attendance_{class_label}_{today_iso}.csv"
    return Response(
        csv_bytes,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------------------
# Dynamic Filter Dropdown APIs (AJAX / Fetch)
# ---------------------------------------------------------------------------

@attendance_bp.route("/api/filters/classes")
@staff_required
def api_filter_classes():
    """Return active classes for the selected Academic Session, scoped to user role."""
    academic_session_id = request.args.get("academic_session_id", type=int)
    unrestricted, permitted_classes, _ = get_permitted_class_section_scope()

    query = SchoolClass.query.filter_by(is_active=True)
    if academic_session_id:
        query = query.filter_by(academic_session_id=academic_session_id)
    if not unrestricted:
        if not permitted_classes:
            return jsonify({"ok": True, "classes": []})
        query = query.filter(SchoolClass.id.in_(permitted_classes))

    classes = query.order_by(SchoolClass.numeric_level.asc(), SchoolClass.name.asc()).all()
    return jsonify({
        "ok": True,
        "classes": [
            {
                "id": c.id,
                "name": c.name,
                "numeric_level": c.numeric_level,
                "academic_session_id": c.academic_session_id,
            }
            for c in classes
        ],
    })


@attendance_bp.route("/api/filters/sections")
@staff_required
def api_filter_sections():
    """Return active sections for the selected Class, scoped to user role."""
    class_id = request.args.get("class_id", type=int)
    if not class_id:
        return jsonify({"ok": True, "sections": []})

    if not can_access_class_section(class_id=class_id):
        return jsonify({"ok": False, "message": "Unauthorized class access."}), 403

    unrestricted, _, permitted_sections = get_permitted_class_section_scope()
    query = Section.query.filter_by(class_id=class_id, is_active=True)
    if not unrestricted:
        if not permitted_sections:
            return jsonify({"ok": True, "sections": []})
        query = query.filter(Section.id.in_(permitted_sections))

    sections = query.order_by(Section.name.asc()).all()
    return jsonify({
        "ok": True,
        "sections": [
            {"id": s.id, "name": s.name, "class_id": s.class_id, "room_number": s.room_number}
            for s in sections
        ],
    })


@attendance_bp.route("/api/filters/attendance-sessions")
@staff_required
def api_filter_attendance_sessions():
    """Return attendance sessions matching Academic Session, Class, Section, and Date."""
    academic_session_id = request.args.get("academic_session_id", type=int)
    class_id = request.args.get("class_id", type=int)
    section_id = request.args.get("section_id", type=int)
    date_str = (request.args.get("date") or "").strip()

    if not can_access_class_section(class_id=class_id, section_id=section_id):
        return jsonify({"ok": False, "message": "Unauthorized class/section access."}), 403

    parsed_date = None
    if date_str:
        try:
            parsed_date = date.fromisoformat(date_str)
        except ValueError:
            return jsonify({"ok": False, "message": "Invalid date format."}), 400

    sessions = list_attendance_sessions(
        academic_session_id=academic_session_id,
        class_id=class_id,
        section_id=section_id,
        session_date=parsed_date,
    )
    return jsonify({
        "ok": True,
        "sessions": [
            {
                "id": s["id"],
                "session_code": s["session_code"],
                "label": f"{s['session_code']} • {s['class_name']}-{s['section_name']} ({s['session_date']}, {s['status'].title()})",
                "status": s["status"],
                "session_date": s["session_date"],
            }
            for s in sessions
        ],
    })


# ---------------------------------------------------------------------------
# Attendance Session Management & Details
# ---------------------------------------------------------------------------

@attendance_bp.route("/sessions")
@staff_required
def sessions():
    """Display one selected date's attendance sessions and daily student attendance roster."""
    current_session = get_current_academic_session()
    academic_sessions = (
        AcademicSession.query.filter_by(is_active=True)
        .order_by(AcademicSession.is_current.desc(), AcademicSession.id.desc())
        .all()
    )

    academic_session_id = request.args.get("academic_session_id", type=int)
    academic_session_explicit = "academic_session_id" in request.args
    if academic_session_id is None and current_session is not None and not academic_session_explicit:
        academic_session_id = current_session.id
    academic_session_param = (
        str(academic_session_id)
        if academic_session_id is not None
        else ("" if academic_session_explicit else None)
    )

    class_id = request.args.get("class_id", type=int)
    section_id = request.args.get("section_id", type=int)
    status = (request.args.get("status") or "").strip()
    date_str = (request.args.get("date") or "").strip()
    q = (request.args.get("q") or "").strip()
    roster_status = (request.args.get("roster_status") or "").strip()
    page = request.args.get("page", 1, type=int)

    if not can_access_class_section(class_id=class_id, section_id=section_id):
        abort(403)

    available_dates = get_available_session_dates(
        academic_session_id=academic_session_id,
        class_id=class_id,
        section_id=section_id,
    )

    today = get_app_today()
    selected_date = today
    if date_str:
        try:
            parsed_date = date.fromisoformat(date_str)
            if parsed_date > today:
                selected_date = today
                flash("Future dates cannot be viewed in Daily Attendance; showing today's date.", "warning")
            else:
                selected_date = parsed_date
        except ValueError:
            flash("Invalid session date filter; showing today's date.", "warning")
    elif available_dates and today.isoformat() not in available_dates:
        # Show the most relevant available attendance date if today has no sessions yet
        latest_available = date.fromisoformat(available_dates[0])
        selected_date = min(latest_available, today)

    selected_date_str = selected_date.isoformat()
    prev_date_str = (selected_date - timedelta(days=1)).isoformat()
    can_go_next = selected_date < today
    next_date_str = (selected_date + timedelta(days=1)).isoformat() if can_go_next else today.isoformat()

    sessions_list = list_attendance_sessions(
        academic_session_id=academic_session_id,
        class_id=class_id,
        section_id=section_id,
        session_date=selected_date,
        status=status or None,
    )
    daily_roster = get_daily_attendance_roster(
        target_date=selected_date,
        academic_session_id=academic_session_id,
        class_id=class_id,
        section_id=section_id,
        search=q,
        status_filter=roster_status,
        page=page,
        per_page=25,
    )
    classes, sections = _get_scoped_classes_and_sections(academic_session_id=academic_session_id)

    active_sessions = [s for s in sessions_list if s["status"] == "open"]
    closed_sessions = [s for s in sessions_list if s["status"] == "closed"]

    return render_template(
        "attendance/sessions.html",
        sessions_list=sessions_list,
        active_sessions=active_sessions,
        closed_sessions=closed_sessions,
        daily_roster=daily_roster,
        available_dates=available_dates,
        selected_date=selected_date_str,
        prev_date=prev_date_str,
        next_date=next_date_str,
        can_go_next=can_go_next,
        is_today=(selected_date == today),
        today_iso=today.isoformat(),
        academic_sessions=academic_sessions,
        classes=classes,
        sections=sections,
        default_cutoff=current_app.config.get("LATE_ARRIVAL_CUTOFF_TIME", "09:15"),
        filters={
            "academic_session_id": academic_session_id,
            "academic_session_param": academic_session_param,
            "class_id": class_id,
            "section_id": section_id,
            "date": selected_date_str,
            "status": status,
            "q": q,
            "roster_status": roster_status,
        },
    )


@attendance_bp.route("/sessions/open", methods=["POST"])
@staff_required
def open_session():
    """Open a new daily attendance session while preventing duplicates."""
    class_id = request.form.get("class_id", type=int)
    section_id = request.form.get("section_id", type=int)
    date_str = (request.form.get("date") or get_app_today().isoformat()).strip()
    cutoff = (request.form.get("late_cutoff_time") or "").strip() or None

    if not class_id or not section_id:
        flash("Select both Class and Section to open an attendance session.", "warning")
        return redirect(url_for("attendance.sessions"))

    if not can_access_class_section(class_id=class_id, section_id=section_id):
        abort(403)

    try:
        att_date = date.fromisoformat(date_str)
    except ValueError:
        flash("Invalid session date.", "danger")
        return redirect(url_for("attendance.sessions"))

    ok, msg, _ = open_daily_session(
        session_date=att_date,
        class_id=class_id,
        section_id=section_id,
        actor_role=current_user.role,
        actor_name=current_user.full_name,
        late_cutoff_time=cutoff,
    )
    flash(msg, "success" if ok else "warning")
    return redirect(
        url_for(
            "attendance.sessions",
            date=att_date.isoformat(),
            class_id=class_id,
            section_id=section_id,
        )
    )


@attendance_bp.route("/sessions/<int:session_id>")
@staff_required
def session_detail(session_id: int):
    """Display comprehensive details and paginated student roster for a single attendance session."""
    q = (request.args.get("q") or "").strip()
    status_filter = (request.args.get("status") or "").strip()
    page = request.args.get("page", 1, type=int)

    details = get_session_details(
        session_id,
        search=q,
        status_filter=status_filter,
        page=page,
        per_page=25,
    )
    if details is None:
        raw = db.session.get(AttendanceSession, session_id)
        if raw is not None and not can_access_class_section(class_id=raw.class_id, section_id=raw.section_id):
            abort(403)
        abort(404)
    return render_template(
        "attendance/session_detail.html",
        filters={"q": q, "status": status_filter},
        **details,
    )


@attendance_bp.route("/api/sessions/<int:session_id>")
@staff_required
def api_session_detail(session_id: int):
    """Return JSON details and student roster for a single attendance session."""
    raw = db.session.get(AttendanceSession, session_id)
    if raw is None:
        return jsonify({"ok": False, "message": "Attendance session not found."}), 404
    if not can_access_class_section(class_id=raw.class_id, section_id=raw.section_id):
        return jsonify({"ok": False, "message": "Unauthorized session access."}), 403

    details = get_session_details(session_id)
    if details is None:
        return jsonify({"ok": False, "message": "Attendance session not found."}), 404
    return jsonify({"ok": True, **details})


# ---------------------------------------------------------------------------
# Class-Wise Overview (Nursery to Grade 12)
# ---------------------------------------------------------------------------

@attendance_bp.route("/classes")
@staff_required
def class_overview():
    """Display Nursery-to-Grade-12 class cards with real attendance & session summaries."""
    academic_sessions = (
        AcademicSession.query.filter_by(is_active=True)
        .order_by(AcademicSession.is_current.desc(), AcademicSession.id.desc())
        .all()
    )
    current_session = get_current_academic_session()
    academic_session_id = request.args.get("academic_session_id", type=int) or (
        current_session.id if current_session else None
    )
    date_str = (request.args.get("date") or get_app_today().isoformat()).strip()
    try:
        target_date = date.fromisoformat(date_str)
    except ValueError:
        target_date = get_app_today()
        date_str = target_date.isoformat()

    overview = get_class_wise_overview(
        academic_session_id=academic_session_id,
        target_date=target_date,
    )
    return render_template(
        "attendance/classes.html",
        overview=overview,
        academic_sessions=academic_sessions,
        selected_session_id=academic_session_id,
        selected_date=date_str,
    )


@attendance_bp.route("/classes/<int:class_id>")
@staff_required
def class_detail(class_id: int):
    """Display section-wise breakdown, 14-day history chart, and daily records for one class."""
    cls = db.session.get(SchoolClass, class_id)
    if cls is None:
        abort(404)
    if not can_access_class_section(class_id=class_id):
        abort(403)

    date_str = (request.args.get("date") or get_app_today().isoformat()).strip()
    try:
        target_date = date.fromisoformat(date_str)
    except ValueError:
        target_date = get_app_today()

    analytics = get_class_detail_analytics(class_id=class_id, target_date=target_date)
    if analytics is None:
        abort(404)
    return render_template("attendance/class_detail.html", analytics=analytics)


@attendance_bp.route("/api/classes/<int:class_id>")
@staff_required
def api_class_detail(class_id: int):
    """Return JSON section-wise stats and daily records for one class."""
    cls = db.session.get(SchoolClass, class_id)
    if cls is None:
        return jsonify({"ok": False, "message": "Class not found."}), 404
    if not can_access_class_section(class_id=class_id):
        return jsonify({"ok": False, "message": "Unauthorized class access."}), 403

    date_str = (request.args.get("date") or get_app_today().isoformat()).strip()
    try:
        target_date = date.fromisoformat(date_str)
    except ValueError:
        target_date = get_app_today()

    analytics = get_class_detail_analytics(class_id=class_id, target_date=target_date)
    if analytics is None:
        return jsonify({"ok": False, "message": "Class not found."}), 404
    return jsonify({"ok": True, **analytics})
