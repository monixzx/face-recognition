"""Administrator management routes: teachers, classes, sections, sessions, audit logs."""

from __future__ import annotations

import re
from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models import AcademicSession, AuditLog, SchoolClass, Section, Teacher, TeacherSectionAssignment
from app.security import admin_required, record_audit
from app.services.attendance_service import get_current_academic_session
from app.services.seed_service import ensure_class_sections, ensure_standard_classes

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _parse_section_ids(raw_values: list[str]) -> list[int]:
    """Parse and deduplicate positive integer section IDs from form submissions."""
    seen: set[int] = set()
    parsed: list[int] = []
    for raw in raw_values:
        val = (raw or "").strip()
        if val.isdigit():
            sid = int(val)
            if sid not in seen:
                seen.add(sid)
                parsed.append(sid)
    return parsed


def _sync_teacher_section_assignments(teacher: Teacher, section_ids: list[int]) -> list[str]:
    """Replace a teacher's assigned sections and keep Section.class_teacher_id consistent."""
    valid_sections = (
        Section.query.options(joinedload(Section.school_class))
        .filter(Section.id.in_(section_ids), Section.is_active.is_(True))
        .all()
        if section_ids
        else []
    )
    valid_id_set = {s.id for s in valid_sections}

    # Remove prior assignments for this teacher
    TeacherSectionAssignment.query.filter_by(teacher_id=teacher.id).delete(synchronize_session=False)

    # Clear legacy class_teacher_id for sections unassigned from this teacher
    previously_primary = Section.query.filter_by(class_teacher_id=teacher.id).all()
    for sec in previously_primary:
        if sec.id not in valid_id_set:
            sec.class_teacher_id = None

    labels: list[str] = []
    for sec in sorted(
        valid_sections,
        key=lambda s: (
            s.school_class.numeric_level if s.school_class and s.school_class.numeric_level is not None else 999,
            s.school_class.name if s.school_class else "",
            s.name,
        ),
    ):
        db.session.add(TeacherSectionAssignment(teacher_id=teacher.id, section_id=sec.id))
        if sec.class_teacher_id is None:
            sec.class_teacher_id = teacher.id
        cls_name = sec.school_class.name if sec.school_class else f"Class {sec.class_id}"
        labels.append(f"{cls_name} - Sec {sec.name}")

    return labels


@admin_bp.route("/teachers", methods=["GET", "POST"])
@admin_required
def teachers():
    """List and create teacher accounts with multi-class/section assignments."""
    if request.method == "POST":
        employee_id = (request.form.get("employee_id") or "").strip().upper()
        username = (request.form.get("username") or "").strip()
        full_name = (request.form.get("full_name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        phone = (request.form.get("phone") or "").strip()
        department = (request.form.get("department") or "").strip()
        password = request.form.get("password") or ""
        can_register = request.form.get("can_register_students") == "on"
        assigned_section_ids = _parse_section_ids(request.form.getlist("assigned_section_ids"))

        errors = []
        if not re.match(r"^[A-Za-z0-9_-]{3,32}$", employee_id):
            errors.append("Employee ID must be 3-32 alphanumeric/dash characters.")
        if not re.match(r"^[A-Za-z0-9_.-]{3,32}$", username):
            errors.append("Username must be 3-32 characters (letters, numbers, _, ., -).")
        if len(full_name) < 2:
            errors.append("Teacher full name is required.")
        if not EMAIL_RE.match(email):
            errors.append("Valid email address is required.")
        if phone and not re.match(r"^[0-9+\-\s]{7,20}$", phone):
            errors.append("Phone number format is invalid.")
        if len(password) < 8:
            errors.append("Temporary password must be at least 8 characters.")

        if Teacher.query.filter_by(employee_id=employee_id).first():
            errors.append(f"Employee ID '{employee_id}' already exists.")
        if Teacher.query.filter_by(username=username).first():
            errors.append(f"Username '{username}' is already taken.")
        if Teacher.query.filter_by(email=email).first():
            errors.append(f"Email '{email}' is already registered.")

        if errors:
            for err in errors:
                flash(err, "danger")
        else:
            teacher = Teacher(
                employee_id=employee_id,
                username=username,
                full_name=full_name,
                email=email,
                phone=phone or None,
                department=department or None,
                can_register_students=can_register,
                is_active=True,
            )
            teacher.set_password(password)
            db.session.add(teacher)
            db.session.flush()
            assigned_labels = _sync_teacher_section_assignments(teacher, assigned_section_ids)
            record_audit(
                action="TEACHER_CREATED",
                target_type="Teacher",
                target_id=teacher.employee_id,
                details=(
                    f"Created teacher {teacher.full_name} (can_register_students={can_register}, "
                    f"sections={assigned_labels or ['None']})."
                ),
            )
            db.session.commit()
            flash(f"Teacher account for {teacher.full_name} created.", "success")
            return redirect(url_for("admin.teachers"))

    all_teachers = Teacher.query.order_by(Teacher.is_active.desc(), Teacher.full_name.asc()).all()
    current_session = get_current_academic_session()
    sections_q = (
        Section.query.options(joinedload(Section.school_class).joinedload(SchoolClass.academic_session))
        .join(SchoolClass, Section.class_id == SchoolClass.id)
        .filter(Section.is_active.is_(True), SchoolClass.is_active.is_(True))
    )
    if current_session:
        sections_q = sections_q.filter(SchoolClass.academic_session_id == current_session.id)
    available_sections = sections_q.order_by(
        SchoolClass.numeric_level.asc(), SchoolClass.name.asc(), Section.name.asc()
    ).all()

    teacher_section_map: dict[int, set[int]] = {t.id: set() for t in all_teachers}
    for sec in Section.query.filter(Section.class_teacher_id.isnot(None), Section.is_active.is_(True)).all():
        if sec.class_teacher_id in teacher_section_map:
            teacher_section_map[sec.class_teacher_id].add(sec.id)
    for row in TeacherSectionAssignment.query.all():
        if row.teacher_id in teacher_section_map:
            teacher_section_map[row.teacher_id].add(row.section_id)

    section_lookup = {
        s.id: f"{s.school_class.name} - Sec {s.name}"
        for s in Section.query.options(joinedload(Section.school_class)).filter_by(is_active=True).all()
        if s.school_class
    }
    teacher_assignment_labels: dict[int, list[str]] = {
        tid: sorted([section_lookup[sid] for sid in sids if sid in section_lookup])
        for tid, sids in teacher_section_map.items()
    }

    return render_template(
        "admin/teachers.html",
        teachers=all_teachers,
        available_sections=available_sections,
        teacher_section_map=teacher_section_map,
        teacher_assignment_labels=teacher_assignment_labels,
    )


@admin_bp.route("/teachers/<int:teacher_id>/edit", methods=["POST"])
@admin_required
def edit_teacher(teacher_id: int):
    """Edit teacher details, authorization, assigned classes/sections, or reset password."""
    teacher = db.session.get(Teacher, teacher_id)
    if teacher is None:
        flash("Teacher account not found.", "danger")
        return redirect(url_for("admin.teachers"))

    full_name = (request.form.get("full_name") or "").strip()
    email = (request.form.get("email") or "").strip().lower()
    phone = (request.form.get("phone") or "").strip()
    department = (request.form.get("department") or "").strip()
    can_register = request.form.get("can_register_students") == "on"
    new_password = request.form.get("new_password") or ""
    assigned_section_ids = _parse_section_ids(request.form.getlist("assigned_section_ids"))

    if len(full_name) < 2 or not EMAIL_RE.match(email):
        flash("Full name and valid email are required.", "danger")
        return redirect(url_for("admin.teachers"))

    duplicate_email = Teacher.query.filter(Teacher.email == email, Teacher.id != teacher.id).first()
    if duplicate_email:
        flash("Another teacher already uses that email address.", "danger")
        return redirect(url_for("admin.teachers"))

    if new_password and len(new_password) < 8:
        flash("New password must be at least 8 characters.", "danger")
        return redirect(url_for("admin.teachers"))

    teacher.full_name = full_name
    teacher.email = email
    teacher.phone = phone or None
    teacher.department = department or None
    teacher.can_register_students = can_register
    if new_password:
        teacher.set_password(new_password)

    assigned_labels = _sync_teacher_section_assignments(teacher, assigned_section_ids)

    record_audit(
        action="TEACHER_UPDATED",
        target_type="Teacher",
        target_id=teacher.employee_id,
        details=(
            f"Updated {teacher.full_name}; student_reg_auth={can_register}; "
            f"sections={assigned_labels or ['None']}."
        ),
    )
    db.session.commit()
    flash(f"Updated teacher {teacher.full_name}.", "success")
    return redirect(url_for("admin.teachers"))


@admin_bp.route("/teachers/<int:teacher_id>/toggle-status", methods=["POST"])
@admin_required
def toggle_teacher_status(teacher_id: int):
    """Activate or deactivate a teacher account."""
    teacher = db.session.get(Teacher, teacher_id)
    if teacher is None:
        flash("Teacher account not found.", "danger")
        return redirect(url_for("admin.teachers"))

    teacher.is_active = not teacher.is_active
    state = "activated" if teacher.is_active else "deactivated"
    record_audit(
        action="TEACHER_STATUS_CHANGED",
        target_type="Teacher",
        target_id=teacher.employee_id,
        details=f"Teacher {teacher.full_name} {state}.",
    )
    db.session.commit()
    flash(f"Teacher {teacher.full_name} has been {state}.", "info")
    return redirect(url_for("admin.teachers"))


@admin_bp.route("/academics")
@admin_required
def academics():
    """Manage academic sessions, classes, and sections."""
    sessions = AcademicSession.query.order_by(AcademicSession.is_current.desc(), AcademicSession.id.desc()).all()
    classes = SchoolClass.query.order_by(SchoolClass.academic_session_id.desc(), SchoolClass.numeric_level.asc(), SchoolClass.name.asc()).all()
    sections = (
        Section.query.join(SchoolClass, Section.class_id == SchoolClass.id)
        .order_by(SchoolClass.academic_session_id.desc(), SchoolClass.numeric_level.asc(), SchoolClass.name.asc(), Section.name.asc())
        .all()
    )
    active_teachers = Teacher.query.filter_by(is_active=True).order_by(Teacher.full_name.asc()).all()
    return render_template(
        "admin/academics.html",
        sessions=sessions,
        classes=classes,
        sections=sections,
        teachers=active_teachers,
    )


@admin_bp.route("/academics/session", methods=["POST"])
@admin_required
def create_academic_session():
    """Create a new academic session."""
    name = (request.form.get("name") or "").strip()
    start_str = (request.form.get("start_date") or "").strip()
    end_str = (request.form.get("end_date") or "").strip()
    set_current = request.form.get("is_current") == "on"

    try:
        start_d = date.fromisoformat(start_str)
        end_d = date.fromisoformat(end_str)
    except ValueError:
        flash("Please provide valid start and end dates.", "danger")
        return redirect(url_for("admin.academics"))

    if not name or end_d <= start_d:
        flash("Session name is required and end date must be after start date.", "danger")
        return redirect(url_for("admin.academics"))

    if AcademicSession.query.filter_by(name=name).first():
        flash("An academic session with that name already exists.", "danger")
        return redirect(url_for("admin.academics"))

    if set_current:
        AcademicSession.query.update({"is_current": False})

    new_sess = AcademicSession(
        name=name,
        start_date=start_d,
        end_date=end_d,
        is_current=set_current,
        is_active=True,
    )
    db.session.add(new_sess)
    db.session.flush()
    record_audit(
        action="ACADEMIC_SESSION_CREATED",
        target_type="AcademicSession",
        target_id=str(new_sess.id),
        details=f"Created academic session {name} (current={set_current}).",
    )
    db.session.commit()
    flash(f"Academic session '{name}' created.", "success")
    return redirect(url_for("admin.academics"))


@admin_bp.route("/academics/session/<int:session_id>/set-current", methods=["POST"])
@admin_required
def set_current_session(session_id: int):
    """Switch active current academic session."""
    sess = db.session.get(AcademicSession, session_id)
    if sess is None:
        flash("Academic session not found.", "danger")
        return redirect(url_for("admin.academics"))

    AcademicSession.query.update({"is_current": False})
    sess.is_current = True
    sess.is_active = True
    record_audit(
        action="ACADEMIC_SESSION_SET_CURRENT",
        target_type="AcademicSession",
        target_id=str(sess.id),
        details=f"Set '{sess.name}' as current academic session.",
    )
    db.session.commit()
    flash(f"'{sess.name}' is now the current academic session.", "success")
    return redirect(url_for("admin.academics"))


@admin_bp.route("/academics/class", methods=["POST"])
@admin_required
def create_class():
    """Create a class inside an academic session."""
    name = (request.form.get("name") or "").strip()
    numeric_raw = (request.form.get("numeric_level") or "").strip()
    session_id = request.form.get("academic_session_id", type=int)

    if not name or not session_id:
        flash("Class name and academic session are required.", "danger")
        return redirect(url_for("admin.academics"))

    try:
        numeric_level = int(numeric_raw) if numeric_raw else None
    except ValueError:
        flash("Numeric level must be an integer (e.g., -2 for Nursery, 10 for Grade 10).", "danger")
        return redirect(url_for("admin.academics"))
    cls = SchoolClass(
        name=name,
        numeric_level=numeric_level,
        academic_session_id=session_id,
        is_active=True,
    )
    try:
        db.session.add(cls)
        db.session.flush()
        sections_added = ensure_class_sections(cls)
        record_audit(
            action="CLASS_CREATED",
            target_type="SchoolClass",
            target_id=str(cls.id),
            details=f"Created class '{name}' in session ID {session_id} with {sections_added} standard section(s).",
        )
        db.session.commit()
        flash(f"Class '{name}' added with Sections A, B, and C.", "success")
    except IntegrityError:
        db.session.rollback()
        flash(f"Class '{name}' already exists in this academic session.", "danger")
    return redirect(url_for("admin.academics"))


@admin_bp.route("/academics/section", methods=["POST"])
@admin_required
def create_section():
    """Create a section inside a class."""
    name = (request.form.get("name") or "").strip().upper()
    class_id = request.form.get("class_id", type=int)
    teacher_id = request.form.get("class_teacher_id", type=int) or None
    room_number = (request.form.get("room_number") or "").strip() or None

    if not name or not class_id:
        flash("Section name and class are required.", "danger")
        return redirect(url_for("admin.academics"))

    sec = Section(
        name=name,
        class_id=class_id,
        class_teacher_id=teacher_id,
        room_number=room_number,
        is_active=True,
    )
    try:
        db.session.add(sec)
        db.session.flush()
        if teacher_id:
            db.session.add(TeacherSectionAssignment(teacher_id=teacher_id, section_id=sec.id))
        record_audit(
            action="SECTION_CREATED",
            target_type="Section",
            target_id=str(sec.id),
            details=f"Created section '{name}' for class ID {class_id}.",
        )
        db.session.commit()
        flash(f"Section '{name}' added.", "success")
    except IntegrityError:
        db.session.rollback()
        flash(f"Section '{name}' already exists in that class.", "danger")
    return redirect(url_for("admin.academics"))


@admin_bp.route("/academics/provision-classes", methods=["POST"])
@admin_required
def provision_standard_classes():
    """Provision all standard classes (Nursery through Grade 12) for an academic session."""
    session_id = request.form.get("academic_session_id", type=int)
    sess = db.session.get(AcademicSession, session_id) if session_id else None
    if sess is None:
        flash("Select a valid academic session.", "danger")
        return redirect(url_for("admin.academics"))

    summary = ensure_standard_classes(sess.id)
    record_audit(
        action="STANDARD_CLASSES_PROVISIONED",
        target_type="AcademicSession",
        target_id=str(sess.id),
        details=(
            f"Provisioned Nursery-Grade 12 for '{sess.name}': "
            f"classes_added={summary['classes_added']}, sections_added={summary['sections_added']}."
        ),
    )
    db.session.commit()
    flash(
        f"Nursery to Grade 12 synced for '{sess.name}': "
        f"{summary['classes_added']} class(es) and {summary['sections_added']} section(s) added.",
        "success",
    )
    return redirect(url_for("admin.academics"))


@admin_bp.route("/audit-logs")
@admin_required
def audit_logs():
    """Inspect administrative and security audit trail."""
    page = request.args.get("page", 1, type=int)
    pagination = AuditLog.query.order_by(AuditLog.created_at.desc()).paginate(
        page=page, per_page=25, error_out=False
    )
    return render_template("admin/audit_logs.html", pagination=pagination)
