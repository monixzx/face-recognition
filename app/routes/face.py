"""Dedicated face registration routes with consent checks and encrypted template storage."""

from __future__ import annotations

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models import FaceTemplate, Student
from app.security import (
    admin_required,
    can_access_class_section,
    get_permitted_class_section_scope,
    record_audit,
    staff_required,
)
from app.services.face_service import face_service

face_bp = Blueprint("face", __name__, url_prefix="/face")


@face_bp.route("/register")
@face_bp.route("/register/<int:student_pk>")
@staff_required
def register_face(student_pk: int | None = None):
    """Render webcam face registration workspace for authorized teachers and admins."""
    unrestricted, _, permitted_sections = get_permitted_class_section_scope()
    students_q = (
        Student.query.options(
            joinedload(Student.school_class),
            joinedload(Student.section),
            joinedload(Student.face_template),
        )
        .filter_by(is_active=True)
    )
    if not unrestricted:
        if permitted_sections:
            students_q = students_q.filter(Student.section_id.in_(permitted_sections))
        else:
            students_q = students_q.filter(Student.id == -1)

    students = students_q.order_by(
        Student.class_id.asc(), Student.section_id.asc(), Student.roll_number.asc()
    ).all()

    selected_student = None
    if student_pk is not None:
        selected_student = db.session.get(Student, student_pk)
        if selected_student is None:
            flash("Selected student record was not found.", "warning")
        elif not can_access_class_section(
            class_id=selected_student.class_id, section_id=selected_student.section_id
        ):
            abort(403)

    return render_template(
        "face/register.html",
        students=students,
        selected_student=selected_student,
    )


@face_bp.route("/api/validate-frame", methods=["POST"])
@staff_required
def validate_frame():
    """Validate that a live webcam frame contains exactly one clear detectable face."""
    data = request.get_json(silent=True) or {}
    frame = data.get("frame")
    if not frame:
        return jsonify({"ok": False, "message": "No frame received."}), 400

    img = face_service.decode_image_data(frame)
    result = face_service.detect_single_face(img)
    return jsonify({
        "ok": result.ok,
        "message": result.message,
        "face_count": result.face_count,
        "quality_score": result.quality_score,
        "bbox": list(result.bbox) if result.bbox else None,
    })


@face_bp.route("/api/enroll", methods=["POST"])
@staff_required
def enroll_face():
    """Capture 1-5 frames, generate encrypted biometric template, and bind to Student ID."""
    data = request.get_json(silent=True) or {}
    student_pk = data.get("student_pk")
    frames = data.get("frames") or []
    consent_confirmed = bool(data.get("consent_confirmed"))

    if not student_pk:
        return jsonify({"ok": False, "message": "Please select a student first."}), 400

    try:
        student_pk_int = int(student_pk)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "Invalid student identifier."}), 400

    student = db.session.get(Student, student_pk_int)
    if student is None or not student.is_active:
        return jsonify({"ok": False, "message": "Active student record not found."}), 404

    if not can_access_class_section(class_id=student.class_id, section_id=student.section_id):
        return jsonify({"ok": False, "message": "You are not authorized for this student's Class/Section."}), 403

    if student.alternative_attendance_only:
        return jsonify({
            "ok": False,
            "message": f"{student.full_name} is enrolled in Alternative Manual Attendance Only. Biometric registration is disabled.",
        }), 400

    if not student.biometric_consent:
        return jsonify({
            "ok": False,
            "message": "Informed biometric consent has not been recorded for this student. Update student consent before enrolling.",
        }), 400

    if not consent_confirmed:
        return jsonify({
            "ok": False,
            "message": "Please confirm school authorization and student/guardian consent checkbox before saving.",
        }), 400

    # Only Administrators can overwrite an existing template
    if student.face_template is not None and current_user.role != "admin":
        return jsonify({
            "ok": False,
            "message": "Face template already exists. Only an Administrator may update or replace an existing face template.",
        }), 403

    if not isinstance(frames, list) or not (1 <= len(frames) <= 5):
        return jsonify({"ok": False, "message": "Provide 1 to 5 webcam face samples."}), 400

    ok, msg, tpl_payload = face_service.build_encrypted_template(frames)
    if not ok or tpl_payload is None:
        return jsonify({"ok": False, "message": msg}), 400

    action_name = "FACE_TEMPLATE_UPDATED" if student.face_template else "FACE_TEMPLATE_REGISTERED"
    if student.face_template:
        tpl = student.face_template
        tpl.encrypted_template = tpl_payload["encrypted_template"]
        tpl.template_hash = tpl_payload["template_hash"]
        tpl.algorithm_version = tpl_payload["algorithm_version"]
        tpl.samples_count = tpl_payload["samples_count"]
        tpl.quality_score = tpl_payload["quality_score"]
        tpl.retention_expires_at = tpl_payload["retention_expires_at"]
        tpl.registered_by_role = current_user.role
        tpl.registered_by_name = current_user.full_name
    else:
        tpl = FaceTemplate(
            student_pk=student.id,
            student_code=student.student_id,
            encrypted_template=tpl_payload["encrypted_template"],
            template_hash=tpl_payload["template_hash"],
            algorithm_version=tpl_payload["algorithm_version"],
            samples_count=tpl_payload["samples_count"],
            quality_score=tpl_payload["quality_score"],
            consent_verified=True,
            registered_by_role=current_user.role,
            registered_by_name=current_user.full_name,
            retention_expires_at=tpl_payload["retention_expires_at"],
        )
        db.session.add(tpl)

    record_audit(
        action=action_name,
        target_type="FaceTemplate",
        target_id=student.student_id,
        details=(
            f"{action_name} for {student.full_name} ({student.student_id}); "
            f"samples={tpl_payload['samples_count']}, quality={tpl_payload['quality_score']}."
        ),
    )
    db.session.commit()

    return jsonify({
        "ok": True,
        "message": f"Encrypted biometric template saved for {student.full_name} ({student.student_id}).",
        "student_id": student.student_id,
        "quality_score": tpl_payload["quality_score"],
        "samples_count": tpl_payload["samples_count"],
    })


@face_bp.route("/<int:student_pk>/remove", methods=["POST"])
@admin_required
def remove_face(student_pk: int):
    """Allow Administrator to delete a student's biometric template."""
    student = db.session.get(Student, student_pk)
    if student is None:
        flash("Student not found.", "danger")
        return redirect(url_for("students.index"))

    if student.face_template is None:
        flash(f"No biometric template exists for {student.full_name}.", "info")
        return redirect(url_for("students.index"))

    db.session.delete(student.face_template)
    record_audit(
        action="FACE_TEMPLATE_REMOVED",
        target_type="FaceTemplate",
        target_id=student.student_id,
        details=f"Administrator removed biometric template for {student.full_name} ({student.student_id}).",
    )
    db.session.commit()
    flash(f"Biometric template removed for {student.full_name} ({student.student_id}).", "success")
    return redirect(request.referrer or url_for("students.index"))
