"""Authentication, first-time admin setup, and session management routes."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required, login_user, logout_user

from app.extensions import db
from app.models import Admin, Teacher
from app.security import record_audit

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _is_safe_redirect_url(target: str) -> bool:
    if not target or target.startswith("//") or "\\" in target:
        return False
    parsed = urlparse(target)
    return parsed.scheme == "" and parsed.netloc == "" and target.startswith("/")


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """Staff login for Administrators and Teachers (students are never permitted)."""
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))

    needs_initial_admin = Admin.query.count() == 0
    if needs_initial_admin:
        flash("No administrator account exists yet. Please create the first Administrator.", "info")
        return redirect(url_for("auth.setup_admin"))

    if request.method == "POST":
        role = (request.form.get("role") or "teacher").strip().lower()
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        remember = request.form.get("remember") == "on"

        if not username or not password:
            flash("Please enter both username and password.", "danger")
            return render_template("auth/login.html", selected_role=role)

        user = None
        if role == "admin":
            user = Admin.query.filter_by(username=username).first()
        elif role == "teacher":
            user = Teacher.query.filter_by(username=username).first()
        else:
            flash("Invalid staff role selected.", "danger")
            return render_template("auth/login.html", selected_role="teacher")

        if user is None or not user.check_password(password):
            record_audit(
                action="LOGIN_FAILED",
                target_type=role.capitalize(),
                target_id=username,
                details="Invalid username or password attempt.",
                actor_role=role,
                actor_username=username,
            )
            db.session.commit()
            flash("Invalid username or password.", "danger")
            return render_template("auth/login.html", selected_role=role)

        if not user.is_active:
            record_audit(
                action="LOGIN_BLOCKED_INACTIVE",
                target_type=role.capitalize(),
                target_id=username,
                details="Attempted login to deactivated account.",
                actor_role=role,
                actor_id=user.id,
                actor_username=username,
            )
            db.session.commit()
            flash("Your account has been deactivated. Contact the School Administrator.", "danger")
            return render_template("auth/login.html", selected_role=role)

        user.last_login_at = datetime.now(timezone.utc).replace(tzinfo=None)
        login_user(user, remember=remember)
        record_audit(
            action="STAFF_LOGIN",
            target_type=role.capitalize(),
            target_id=str(user.id),
            details=f"{role.capitalize()} logged in successfully.",
            actor_role=role,
            actor_id=user.id,
            actor_username=user.username,
        )
        db.session.commit()

        next_url = request.args.get("next") or request.form.get("next") or ""
        if _is_safe_redirect_url(next_url):
            return redirect(next_url)
        return redirect(url_for("dashboard.index"))

    return render_template("auth/login.html", selected_role="admin")


@auth_bp.route("/setup-admin", methods=["GET", "POST"])
def setup_admin():
    """Bootstrap the first Administrator account when none exists."""
    if Admin.query.count() > 0:
        flash("Administrator account is already initialized. Please sign in.", "info")
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        full_name = (request.form.get("full_name") or "").strip()
        username = (request.form.get("username") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        errors = []
        if len(full_name) < 3:
            errors.append("Full name must be at least 3 characters.")
        if not re.match(r"^[A-Za-z0-9_.-]{3,32}$", username):
            errors.append("Username must be 3-32 characters (letters, numbers, _, ., -).")
        if not EMAIL_RE.match(email):
            errors.append("Please enter a valid email address.")
        if len(password) < 8:
            errors.append("Password must be at least 8 characters long.")
        if password != confirm_password:
            errors.append("Passwords do not match.")

        if errors:
            for err in errors:
                flash(err, "danger")
            return render_template("auth/setup_admin.html")

        admin = Admin(
            username=username,
            full_name=full_name,
            email=email,
            is_active=True,
        )
        admin.set_password(password)
        db.session.add(admin)
        db.session.flush()
        record_audit(
            action="FIRST_ADMIN_CREATED",
            target_type="Admin",
            target_id=str(admin.id),
            details=f"Initial administrator {username} created.",
            actor_role="admin",
            actor_id=admin.id,
            actor_username=admin.username,
        )
        db.session.commit()
        flash("Administrator account created successfully. Please sign in.", "success")
        return redirect(url_for("auth.login"))

    return render_template("auth/setup_admin.html")


@auth_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    """Secure POST logout with audit trail."""
    role = getattr(current_user, "role", "unknown")
    uid = getattr(current_user, "id", None)
    uname = getattr(current_user, "username", "unknown")
    record_audit(
        action="STAFF_LOGOUT",
        target_type=role.capitalize(),
        target_id=str(uid),
        details="Staff signed out.",
        actor_role=role,
        actor_id=uid,
        actor_username=uname,
    )
    db.session.commit()
    logout_user()
    flash("You have been signed out safely.", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/theme", methods=["POST"])
@login_required
def update_theme():
    """Persist authenticated user's theme preference ('light', 'dark', 'system')."""
    data = request.get_json(silent=True) or {}
    theme = (data.get("theme") or "").strip().lower()
    if theme not in ("light", "dark", "system"):
        return jsonify({"ok": False, "message": "Invalid theme selection."}), 400

    current_user.theme_preference = theme
    db.session.commit()
    return jsonify({"ok": True, "theme": theme})
