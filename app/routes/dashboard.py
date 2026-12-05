"""Dashboard analytics, dynamic filters, and overview routes."""

from __future__ import annotations

from datetime import date

from flask import Blueprint, jsonify, render_template, request

from app.models import AcademicSession
from app.security import can_access_class_section, staff_required
from app.services.attendance_service import (
    get_current_academic_session,
    get_dashboard_metrics,
    get_dynamic_dashboard_data,
)
from app.timezone import get_app_today

dashboard_bp = Blueprint("dashboard", __name__, url_prefix="/dashboard")


@dashboard_bp.route("/")
@staff_required
def index():
    """Render dynamic attendance management dashboard with KPIs, charts, and filtered table."""
    metrics = get_dashboard_metrics()
    current_session = get_current_academic_session()
    academic_sessions = (
        AcademicSession.query.filter_by(is_active=True)
        .order_by(AcademicSession.is_current.desc(), AcademicSession.id.desc())
        .all()
    )
    today = get_app_today()
    today_iso = today.isoformat()
    initial_dynamic = get_dynamic_dashboard_data(
        academic_session_id=current_session.id if current_session else None,
        att_date=today,
    )
    return render_template(
        "dashboard/index.html",
        metrics=metrics,
        academic_sessions=academic_sessions,
        current_session=current_session,
        today_iso=today_iso,
        initial_dynamic=initial_dynamic,
    )


@dashboard_bp.route("/api/data")
@staff_required
def api_data():
    """Return dynamically filtered KPIs, Chart.js datasets, and paginated attendance records."""
    academic_session_id = request.args.get("academic_session_id", type=int)
    class_id = request.args.get("class_id", type=int)
    section_id = request.args.get("section_id", type=int)
    att_sess_id = request.args.get("attendance_session_id", type=int)
    date_str = (request.args.get("date") or "").strip()
    status = (request.args.get("status") or "").strip()
    verification_method = (request.args.get("verification_method") or "").strip()
    search = (request.args.get("q") or "").strip()
    sort_by = (request.args.get("sort_by") or "check_in_time").strip()
    sort_dir = (request.args.get("sort_dir") or "asc").strip()
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 12, type=int)

    if not can_access_class_section(class_id=class_id, section_id=section_id):
        return jsonify({"ok": False, "message": "You are not authorized to view that class or section."}), 403

    att_date = get_app_today()
    if date_str:
        try:
            att_date = date.fromisoformat(date_str)
        except ValueError:
            return jsonify({"ok": False, "message": "Invalid attendance date."}), 400

    payload = get_dynamic_dashboard_data(
        academic_session_id=academic_session_id,
        class_id=class_id,
        section_id=section_id,
        att_date=att_date,
        attendance_session_id=att_sess_id,
        status=status,
        verification_method=verification_method,
        search=search,
        sort_by=sort_by,
        sort_dir=sort_dir,
        page=page,
        per_page=per_page,
    )
    return jsonify({"ok": True, **payload})
