"""Public homepage, privacy/consent policy, and health endpoints."""

from flask import Blueprint, jsonify, render_template
from flask_login import current_user

from app.models import Admin

main_bp = Blueprint("main", __name__)


@main_bp.route("/")
def index():
    """Render the school homepage."""
    needs_initial_admin = Admin.query.count() == 0
    return render_template(
        "main/index.html",
        needs_initial_admin=needs_initial_admin,
        is_authenticated=current_user.is_authenticated,
    )


@main_bp.route("/privacy-policy")
def privacy_policy():
    """Render biometric privacy, informed consent, and data-retention policy."""
    return render_template("main/privacy.html")


@main_bp.route("/health")
def health():
    """Health check endpoint."""
    return jsonify({"status": "ok", "application": "Smart Face Recognition Attendance System"})
