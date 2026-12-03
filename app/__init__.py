"""Flask application factory for Shree Ratna Rajya Laxmi Secondary School."""

from __future__ import annotations

import os
from datetime import datetime, timezone

import click
from flask import Flask, render_template
from flask_login import current_user
from sqlalchemy import inspect

from app.extensions import csrf, db, login_manager
from app.models import Admin, FaceTemplate, Teacher
from app.services.attendance_service import get_current_academic_session
from app.services.migration_service import run_safe_migrations
from app.services.seed_service import seed_demo_data
from config import Config


def create_app(config_class=Config) -> Flask:
    """Create and configure the Flask application instance."""
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(config_class)

    os.makedirs(app.instance_path, exist_ok=True)
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)

    @login_manager.user_loader
    def load_user(user_id: str):
        if not user_id or ":" not in user_id:
            return None
        role, raw_id = user_id.split(":", 1)
        if not raw_id.isdigit():
            return None
        pk = int(raw_id)
        if role == "admin":
            return db.session.get(Admin, pk)
        if role == "teacher":
            return db.session.get(Teacher, pk)
        return None

    # Register blueprints
    from app.routes.admin import admin_bp
    from app.routes.attendance import attendance_bp
    from app.routes.auth import auth_bp
    from app.routes.dashboard import dashboard_bp
    from app.routes.face import face_bp
    from app.routes.main import main_bp
    from app.routes.students import students_bp

    app.register_blueprint(main_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(students_bp)
    app.register_blueprint(face_bp)
    app.register_blueprint(attendance_bp)

    @app.context_processor
    def inject_school_context():
        current_session = None
        try:
            current_session = get_current_academic_session()
        except Exception:
            current_session = None
        return {
            "SCHOOL_NAME": app.config["SCHOOL_NAME"],
            "APP_NAME": app.config["APP_NAME"],
            "APP_SHORT_NAME": app.config["APP_SHORT_NAME"],
            "current_academic_session": current_session,
        }

    @app.after_request
    def apply_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if current_user.is_authenticated:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
        return response

    @app.errorhandler(403)
    def forbidden(error):
        return render_template("errors/error.html", code=403, title="Access Denied", message="You do not have permission to access this resource."), 403

    @app.errorhandler(404)
    def not_found(error):
        return render_template("errors/error.html", code=404, title="Page Not Found", message="The requested page could not be located."), 404

    @app.errorhandler(500)
    def server_error(error):
        db.session.rollback()
        return render_template("errors/error.html", code=500, title="Internal Server Error", message="An unexpected server error occurred."), 500

    # CLI commands
    @app.cli.command("init-db")
    def init_db_command():
        """Create database tables."""
        db.create_all()
        click.echo("Database tables initialized successfully.")

    @app.cli.command("migrate-db")
    def migrate_db_command():
        """Run safe, incremental, non-destructive database migrations with SQLite backup."""
        summary = run_safe_migrations(create_backup=True, backfill_sessions=True)
        click.echo(f"Migration complete: {summary}")

    @app.cli.command("seed-demo")
    def seed_demo_command():
        """Create tables and populate demonstration sample data."""
        db.create_all()
        seed_demo_data(create_sample_records=True)
        click.echo("Demo database seeded for Shree Ratna Rajya Laxmi Secondary School.")

    @app.cli.command("create-admin")
    @click.option("--username", prompt=True)
    @click.option("--full-name", prompt=True)
    @click.option("--email", prompt=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def create_admin_command(username: str, full_name: str, email: str, password: str):
        """Create a new Administrator account from the CLI."""
        db.create_all()
        if Admin.query.filter_by(username=username).first():
            click.echo("Error: Username already exists.", err=True)
            return
        admin = Admin(username=username, full_name=full_name, email=email.lower(), is_active=True)
        admin.set_password(password)
        db.session.add(admin)
        db.session.commit()
        click.echo(f"Administrator '{username}' created successfully.")

    @app.cli.command("purge-expired-templates")
    def purge_expired_templates_command():
        """Delete biometric templates past their retention expiration date."""
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        expired = FaceTemplate.query.filter(FaceTemplate.retention_expires_at < now_utc).all()
        count = len(expired)
        for tpl in expired:
            db.session.delete(tpl)
        db.session.commit()
        click.echo(f"Purged {count} expired biometric template(s).")

    if not app.config.get("TESTING"):
        with app.app_context():
            try:
                if inspect(db.engine).has_table("admins"):
                    run_safe_migrations(create_backup=True, backfill_sessions=True)
            except Exception:
                db.session.rollback()

    return app
