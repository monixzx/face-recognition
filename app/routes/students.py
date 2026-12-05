"""Student registration, management, consent tracking, and protected photo serving."""

from __future__ import annotations

import io
import re
import uuid
from datetime import date, datetime, timezone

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
from PIL import Image, UnidentifiedImageError
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models import AcademicSession, FaceTemplate, SchoolClass, Section, Student
from app.security import (
    admin_required,
    can_access_class_section,
    can_access_student,
    can_edit_student,
    get_permitted_class_section_scope,
    record_audit,
    staff_required,
    student_registration_required,
)
from app.services.attendance_service import (
    get_current_academic_session,
    get_student_month_calendar,
    get_student_profile_data,
)
from app.services.storage_service import (
    delete_student_photo,
    read_student_photo,
    save_student_photo_bytes,
)
from app.timezone import get_app_today

students_bp = Blueprint("students", __name__, url_prefix="/students")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^[0-9+\-\s()]{7,20}$")
STUDENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")


def _save_student_photo(file_storage) -> tuple[bool, str, str | None]:
    """Validate, strip EXIF, resize, and store student photograph safely."""
    if not file_storage or not file_storage.filename:
        return True, "", None

    ext = file_storage.filename.rsplit(".", 1)[-1].lower() if "." in file_storage.filename else ""
    allowed = current_app.config.get("ALLOWED_PHOTO_EXTENSIONS", {"png", "jpg", "jpeg", "webp"})
    if ext not in allowed:
        return False, "Photograph must be a PNG, JPG, JPEG, or WEBP image.", None

    try:
        img = Image.open(file_storage.stream)
        img.verify()
        file_storage.stream.seek(0)
        img = Image.open(file_storage.stream).convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError):
        return False, "Uploaded photograph is not a valid image file.", None

    img.thumbnail((600, 600))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88, optimize=True)
    filename = f"{uuid.uuid4().hex}.jpg"
    return save_student_photo_bytes(buf.getvalue(), filename)


def _get_scoped_classes_and_sections(academic_session_id: int | None = None):
    """Return active classes and sections filtered by academic session and staff scope."""
    current_session = get_current_academic_session()
    eff_session_id = academic_session_id or (current_session.id if current_session else None)
    unrestricted, permitted_classes, permitted_sections = get_permitted_class_section_scope()

    classes_q = SchoolClass.query.filter_by(is_active=True)
    if eff_session_id:
        classes_q = classes_q.filter_by(academic_session_id=eff_session_id)
    if not unrestricted:
        classes_q = (
            classes_q.filter(SchoolClass.id.in_(permitted_classes))
            if permitted_classes
            else classes_q.filter(SchoolClass.id == -1)
        )
    classes = classes_q.order_by(SchoolClass.numeric_level.asc(), SchoolClass.name.asc()).all()

    sections_q = (
        Section.query.join(SchoolClass, Section.class_id == SchoolClass.id)
        .filter(Section.is_active.is_(True), SchoolClass.is_active.is_(True))
    )
    if eff_session_id:
        sections_q = sections_q.filter(SchoolClass.academic_session_id == eff_session_id)
    if not unrestricted:
        sections_q = (
            sections_q.filter(Section.id.in_(permitted_sections))
            if permitted_sections
            else sections_q.filter(Section.id == -1)
        )
    sections = sections_q.order_by(
        SchoolClass.numeric_level.asc(), SchoolClass.name.asc(), Section.name.asc()
    ).all()
    return classes, sections


@students_bp.route("/")
@staff_required
def index():
    """List, filter, sort, and paginate registered students organized by class (Nursery-Grade 12)."""
    q = (request.args.get("q") or "").strip()
    academic_session_id = request.args.get("academic_session_id", type=int)
    class_id = request.args.get("class_id", type=int)
    section_id = request.args.get("section_id", type=int)
    face_filter = (request.args.get("face_status") or "").strip()
    sort_by = (request.args.get("sort_by") or "class_roll").strip()
    sort_dir = "desc" if (request.args.get("sort_dir") or "").lower() == "desc" else "asc"
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 20, type=int)

    if not can_access_class_section(class_id=class_id, section_id=section_id):
        abort(403)

    current_session = get_current_academic_session()
    eff_session_id = academic_session_id or (current_session.id if current_session else None)

    query = (
        Student.query.options(
            joinedload(Student.school_class),
            joinedload(Student.section),
            joinedload(Student.face_template),
            joinedload(Student.academic_session),
        )
        .join(SchoolClass, Student.class_id == SchoolClass.id)
        .join(Section, Student.section_id == Section.id)
        .filter(Student.is_active.is_(True))
    )

    unrestricted, permitted_classes, permitted_sections = get_permitted_class_section_scope()
    if not unrestricted:
        if permitted_sections:
            query = query.filter(Student.section_id.in_(permitted_sections))
        else:
            query = query.filter(Student.id == -1)

    if eff_session_id:
        query = query.filter(Student.academic_session_id == eff_session_id)

    if q:
        query = query.filter(
            db.or_(
                Student.student_id.ilike(f"%{q}%"),
                Student.full_name.ilike(f"%{q}%"),
            )
        )
    if class_id:
        query = query.filter(Student.class_id == class_id)
    if section_id:
        query = query.filter(Student.section_id == section_id)

    if face_filter == "registered":
        query = query.filter(Student.face_template.has())
    elif face_filter == "pending":
        query = query.filter(
            Student.alternative_attendance_only.is_(False),
            ~Student.face_template.has(),
        )
    elif face_filter == "alternative":
        query = query.filter(Student.alternative_attendance_only.is_(True))

    if sort_by == "name":
        primary = Student.full_name.desc() if sort_dir == "desc" else Student.full_name.asc()
        query = query.order_by(primary, Student.roll_number.asc())
    elif sort_by == "student_id":
        primary = Student.student_id.desc() if sort_dir == "desc" else Student.student_id.asc()
        query = query.order_by(primary)
    elif sort_by == "reg_date":
        primary = Student.registration_date.desc() if sort_dir == "desc" else Student.registration_date.asc()
        query = query.order_by(primary, Student.roll_number.asc())
    elif sort_by == "roll":
        primary = Student.roll_number.desc() if sort_dir == "desc" else Student.roll_number.asc()
        query = query.order_by(primary, Student.full_name.asc())
    else:
        # Default organized view: Class (Nursery -> Grade 12) -> Section -> Roll Number -> Full Name
        if sort_dir == "desc":
            query = query.order_by(
                SchoolClass.numeric_level.desc(),
                SchoolClass.name.desc(),
                Section.name.desc(),
                Student.roll_number.desc(),
                Student.full_name.desc(),
            )
        else:
            query = query.order_by(
                SchoolClass.numeric_level.asc(),
                SchoolClass.name.asc(),
                Section.name.asc(),
                Student.roll_number.asc(),
                Student.full_name.asc(),
            )

    pagination = query.paginate(page=max(1, page), per_page=max(5, min(per_page, 100)), error_out=False)

    academic_sessions = (
        AcademicSession.query.filter_by(is_active=True)
        .order_by(AcademicSession.is_current.desc(), AcademicSession.id.desc())
        .all()
    )
    classes, sections = _get_scoped_classes_and_sections(academic_session_id=eff_session_id)

    # Batch student counts per class for the class quick-filter strip
    cnt_q = db.session.query(Student.class_id, func.count(Student.id)).filter(Student.is_active.is_(True))
    if eff_session_id:
        cnt_q = cnt_q.filter(Student.academic_session_id == eff_session_id)
    if not unrestricted and permitted_sections:
        cnt_q = cnt_q.filter(Student.section_id.in_(permitted_sections))
    class_counts = {r[0]: int(r[1]) for r in cnt_q.group_by(Student.class_id).all()}

    return render_template(
        "students/index.html",
        students=pagination.items,
        pagination=pagination,
        academic_sessions=academic_sessions,
        classes=classes,
        sections=sections,
        class_counts=class_counts,
        filters={
            "q": q,
            "academic_session_id": eff_session_id,
            "class_id": class_id,
            "section_id": section_id,
            "face_status": face_filter,
            "sort_by": sort_by,
            "sort_dir": sort_dir,
        },
    )


@students_bp.route("/<int:student_pk>")
@staff_required
def profile(student_pk: int):
    """Render dedicated individual student profile with monthly attendance calendar & history."""
    student = (
        Student.query.options(
            joinedload(Student.school_class),
            joinedload(Student.section),
            joinedload(Student.academic_session),
            joinedload(Student.face_template),
        )
        .filter_by(id=student_pk)
        .first()
    )
    if student is None:
        abort(404)
    if not can_access_student(student):
        abort(403)

    year = request.args.get("year", type=int)
    month = request.args.get("month", type=int)
    page = request.args.get("page", 1, type=int)

    profile_data = get_student_profile_data(student, year=year, month=month, page=page)
    return render_template(
        "students/profile.html",
        student=student,
        profile=profile_data,
        today_iso=get_app_today().isoformat(),
    )


@students_bp.route("/<int:student_pk>/calendar")
@staff_required
def api_calendar(student_pk: int):
    """Return monthly attendance calendar JSON for smooth AJAX month/year navigation."""
    student = db.session.get(Student, student_pk)
    if student is None:
        return jsonify({"ok": False, "message": "Student not found."}), 404
    if not can_access_student(student):
        return jsonify({"ok": False, "message": "Unauthorized student access."}), 403

    today = get_app_today()
    year = request.args.get("year", default=today.year, type=int)
    month = request.args.get("month", default=today.month, type=int)
    cal_data = get_student_month_calendar(student, year=year, month=month)
    return jsonify({"ok": True, **cal_data})


@students_bp.route("/register", methods=["GET", "POST"])
@student_registration_required
def register():
    """Register a new student (Admin or Admin-authorized Teacher)."""
    current_session = get_current_academic_session()
    classes, sections = _get_scoped_classes_and_sections(
        academic_session_id=current_session.id if current_session else None
    )
    today_iso = get_app_today().isoformat()

    if request.method == "POST":
        student_id = (request.form.get("student_id") or "").strip().upper()
        full_name = (request.form.get("full_name") or "").strip()
        class_id = request.form.get("class_id", type=int)
        section_id = request.form.get("section_id", type=int)
        roll_raw = (request.form.get("roll_number") or "").strip()
        gender = (request.form.get("gender") or "").strip() or None
        gmail = (request.form.get("gmail") or "").strip().lower()
        phone = (request.form.get("phone") or "").strip()
        reg_date_str = (request.form.get("registration_date") or "").strip()
        biometric_consent = request.form.get("biometric_consent") == "on"
        alternative_only = request.form.get("alternative_attendance_only") == "on"
        go_face = request.form.get("next_action") == "face"

        errors = []
        if not STUDENT_ID_RE.match(student_id):
            errors.append("Student ID must be 3-32 characters (letters, numbers, -, _).")
        if Student.query.filter_by(student_id=student_id).first():
            errors.append(f"Student ID '{student_id}' is already registered.")
        if len(full_name) < 2:
            errors.append("Full Name is required (at least 2 characters).")
        if not class_id or not section_id:
            errors.append("Both Class and Section are required.")

        section = db.session.get(Section, section_id) if section_id else None
        school_class = db.session.get(SchoolClass, class_id) if class_id else None
        if not school_class or not section or section.class_id != school_class.id or not section.is_active or not school_class.is_active:
            errors.append("Selected Section does not belong to the selected active Class.")
        elif not can_access_class_section(class_id=school_class.id, section_id=section.id):
            abort(403)

        if not roll_raw.isdigit() or int(roll_raw) <= 0:
            errors.append("Roll Number must be a positive integer.")
        elif school_class and section:
            dup_roll = Student.query.filter_by(
                class_id=school_class.id,
                section_id=section.id,
                roll_number=int(roll_raw),
                academic_session_id=school_class.academic_session_id,
            ).first()
            if dup_roll:
                errors.append(
                    f"Roll Number {roll_raw} is already assigned to {dup_roll.full_name} in {school_class.name} - Section {section.name}."
                )

        if gender and gender not in ("Male", "Female", "Other", "Prefer not to say"):
            errors.append("Invalid gender selection.")

        if gmail and not EMAIL_RE.match(gmail):
            errors.append("Gmail address format is invalid.")

        if phone and not PHONE_RE.match(phone):
            errors.append("Phone number must be 7-20 valid phone characters.")

        try:
            reg_date = date.fromisoformat(reg_date_str) if reg_date_str else get_app_today()
        except ValueError:
            errors.append("Registration Date is invalid.")
            reg_date = get_app_today()

        if alternative_only and biometric_consent:
            biometric_consent = False

        if go_face:
            if alternative_only:
                errors.append(
                    "Cannot proceed to Face Registration when 'Alternative Manual Attendance Only' is selected."
                )
            elif not biometric_consent:
                errors.append(
                    "Biometric consent must be checked before proceeding to Face Registration."
                )

        photo_ok, photo_err, photo_filename = _save_student_photo(request.files.get("photo"))
        if not photo_ok:
            errors.append(photo_err)

        if errors or school_class is None or section is None:
            if photo_filename:
                delete_student_photo(photo_filename)
            for err in errors:
                flash(err, "danger")
            return render_template(
                "students/register.html",
                classes=classes,
                sections=sections,
                today_iso=today_iso,
                form_data=request.form,
            )

        student = Student(
            student_id=student_id,
            full_name=full_name,
            class_id=school_class.id,
            section_id=section.id,
            academic_session_id=school_class.academic_session_id,
            roll_number=int(roll_raw),
            gender=gender,
            photo_filename=photo_filename,
            biometric_consent=biometric_consent,
            consent_obtained_by=current_user.full_name if biometric_consent else None,
            consent_recorded_at=datetime.now(timezone.utc).replace(tzinfo=None) if biometric_consent else None,
            alternative_attendance_only=alternative_only,
            registration_date=reg_date,
            is_active=True,
            created_by_role=current_user.role,
            created_by_id=current_user.id,
        )
        student.gmail = gmail or None
        student.phone = phone or None

        try:
            db.session.add(student)
            db.session.flush()
            record_audit(
                action="STUDENT_REGISTERED",
                target_type="Student",
                target_id=student.student_id,
                details=f"Registered {student.full_name} in {school_class.name}-{section.name} (consent={biometric_consent}).",
            )
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            if photo_filename:
                delete_student_photo(photo_filename)
            flash(
                "Duplicate Student ID or duplicate Roll Number in the same Class and Section.",
                "danger",
            )
            return render_template(
                "students/register.html",
                classes=classes,
                sections=sections,
                today_iso=today_iso,
                form_data=request.form,
            )

        flash(f"Student {student.full_name} ({student.student_id}) registered successfully.", "success")
        if go_face and student.biometric_consent and not student.alternative_attendance_only:
            return redirect(url_for("face.register_face", student_pk=student.id))
        return redirect(url_for("students.index"))

    return render_template(
        "students/register.html",
        classes=classes,
        sections=sections,
        today_iso=today_iso,
        form_data={},
    )


@students_bp.route("/<int:student_pk>/edit", methods=["GET", "POST"])
@student_registration_required
def edit(student_pk: int):
    """Update student profile, contact details, or consent flags."""
    student = db.session.get(Student, student_pk)
    if student is None:
        abort(404)
    if not can_edit_student(student):
        abort(403)

    classes, sections = _get_scoped_classes_and_sections(
        academic_session_id=student.academic_session_id
    )

    if request.method == "POST":
        full_name = (request.form.get("full_name") or "").strip()
        class_id = request.form.get("class_id", type=int)
        section_id = request.form.get("section_id", type=int)
        roll_raw = (request.form.get("roll_number") or "").strip()
        gender = (request.form.get("gender") or "").strip() or None
        gmail = (request.form.get("gmail") or "").strip().lower()
        phone = (request.form.get("phone") or "").strip()
        biometric_consent = request.form.get("biometric_consent") == "on"
        alternative_only = request.form.get("alternative_attendance_only") == "on"

        errors = []
        if len(full_name) < 2:
            errors.append("Full Name is required.")
        school_class = db.session.get(SchoolClass, class_id) if class_id else None
        section = db.session.get(Section, section_id) if section_id else None
        if not school_class or not section or section.class_id != school_class.id:
            errors.append("Invalid Class/Section combination.")
        elif not can_access_class_section(class_id=school_class.id, section_id=section.id):
            abort(403)
        if not roll_raw.isdigit() or int(roll_raw) <= 0:
            errors.append("Roll Number must be a positive integer.")
        if gmail and not EMAIL_RE.match(gmail):
            errors.append("Invalid Gmail address format.")
        if phone and not PHONE_RE.match(phone):
            errors.append("Invalid phone number format.")

        photo_ok, photo_err, new_photo = _save_student_photo(request.files.get("photo"))
        if not photo_ok:
            errors.append(photo_err)

        if errors or school_class is None or section is None:
            if new_photo:
                delete_student_photo(new_photo)
            for err in errors:
                flash(err, "danger")
        else:
            old_photo = student.photo_filename
            student.full_name = full_name
            student.class_id = school_class.id
            student.section_id = section.id
            student.academic_session_id = school_class.academic_session_id
            student.roll_number = int(roll_raw)
            student.gender = gender
            student.gmail = gmail or None
            student.phone = phone or None

            if alternative_only:
                biometric_consent = False
            student.alternative_attendance_only = alternative_only
            if biometric_consent and not student.biometric_consent:
                student.consent_obtained_by = current_user.full_name
                student.consent_recorded_at = datetime.now(timezone.utc).replace(tzinfo=None)
            student.biometric_consent = biometric_consent

            if new_photo:
                student.photo_filename = new_photo

            # If consent withdrawn or alternative-only enabled, remove stored biometric template
            if (not biometric_consent or alternative_only) and student.face_template:
                db.session.delete(student.face_template)
                record_audit(
                    action="FACE_TEMPLATE_PURGED_CONSENT_REVOKED",
                    target_type="Student",
                    target_id=student.student_id,
                    details="Removed face template after biometric consent change/opt-out.",
                )

            try:
                record_audit(
                    action="STUDENT_UPDATED",
                    target_type="Student",
                    target_id=student.student_id,
                    details=f"Updated student profile for {student.full_name}.",
                )
                db.session.commit()
                if new_photo and old_photo:
                    delete_student_photo(old_photo)
                flash(f"Updated record for {student.full_name}.", "success")
                return redirect(url_for("students.index"))
            except IntegrityError:
                db.session.rollback()
                if new_photo:
                    delete_student_photo(new_photo)
                flash("Roll number already exists in the selected Class and Section.", "danger")

    return render_template(
        "students/edit.html",
        student=student,
        classes=classes,
        sections=sections,
    )


@students_bp.route("/<int:student_pk>/delete", methods=["POST"])
@admin_required
def delete(student_pk: int):
    """Delete student and associated biometric data under retention/deletion policy."""
    student = db.session.get(Student, student_pk)
    if student is None:
        flash("Student not found.", "danger")
        return redirect(url_for("students.index"))

    sid = student.student_id
    sname = student.full_name
    photo_filename = student.photo_filename
    db.session.delete(student)
    record_audit(
        action="STUDENT_DELETED",
        target_type="Student",
        target_id=sid,
        details=f"Deleted student {sname} ({sid}) and purged biometric/attendance records.",
    )
    db.session.commit()

    if photo_filename:
        delete_student_photo(photo_filename)

    flash(f"Student {sname} ({sid}) and associated biometric data removed.", "info")
    return redirect(url_for("students.index"))


@students_bp.route("/<int:student_pk>/photo")
@staff_required
def photo(student_pk: int):
    """Serve student photo exclusively to authorized school staff."""
    student = db.session.get(Student, student_pk)
    if student is None or not student.photo_filename:
        abort(404)
    if not can_access_student(student):
        abort(403)
    loaded = read_student_photo(student.photo_filename)
    if loaded is None:
        abort(404)
    data, mimetype = loaded
    return Response(
        data,
        mimetype=mimetype,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@students_bp.route("/api/sections/<int:class_id>")
@staff_required
def api_sections(class_id: int):
    """Return active sections for a given class ID."""
    if not can_access_class_section(class_id=class_id):
        return jsonify({"ok": False, "message": "Unauthorized class access."}), 403

    unrestricted, _, permitted_sections = get_permitted_class_section_scope()
    query = Section.query.filter_by(class_id=class_id, is_active=True)
    if not unrestricted:
        query = query.filter(Section.id.in_(permitted_sections))
    sections = query.order_by(Section.name.asc()).all()
    return jsonify([{"id": s.id, "name": s.name} for s in sections])
