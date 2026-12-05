"""Flask application factory for Shree Ratna Rajya Laxmi Secondary School."""

from __future__ import annotations

import os
from datetime import datetime, timezone

import click
from cryptography.fernet import Fernet
from flask import Flask, jsonify, render_template, request
from flask_login import current_user
from sqlalchemy import inspect
from werkzeug.middleware.proxy_fix import ProxyFix

from app.extensions import csrf, db, login_manager
from app.models import Admin, FaceTemplate, Teacher
from app.security import _wants_json_response
from app.services.attendance_service import get_current_academic_session
from app.services.migration_service import run_safe_migrations
from app.services.seed_service import seed_demo_data
from config import Config


def _validate_runtime_configuration(app: Flask) -> None:
    """Validate mandatory security and database configuration in production/serverless mode."""
    if app.config.get("TESTING"):
        return

    is_prod = bool(app.config.get("IS_PRODUCTION") or app.config.get("IS_VERCEL"))
    db_uri = str(app.config.get("SQLALCHEMY_DATABASE_URI") or "").strip()

    if is_prod:
        if not db_uri:
            raise RuntimeError(
                "DATABASE_URL environment variable is required in production/Vercel "
                "(e.g. mysql+pymysql://user:password@host:3306/dbname?charset=utf8mb4)."
            )
        if db_uri.startswith("sqlite:"):
            raise RuntimeError(
                "SQLite is not supported as a production/Vercel database. "
                "Set DATABASE_URL to a MySQL (mysql+pymysql://...) connection string."
            )
        secret_key = str(app.config.get("SECRET_KEY") or "").strip()
        if (
            not secret_key
            or secret_key
            in {
                "dev-only-change-in-production-srrlss-key",
                "replace-with-a-strong-random-hex-secret-key",
            }
        ):
            raise RuntimeError(
                "SECRET_KEY environment variable must be set to a strong secret in production/Vercel."
            )
        bio_key = str(app.config.get("BIOMETRIC_ENCRYPTION_KEY") or "").strip()
        if not bio_key or bio_key == "replace-with-a-valid-fernet-base64-key":
            raise RuntimeError(
                "BIOMETRIC_ENCRYPTION_KEY environment variable is required in production/Vercel."
            )
        try:
            Fernet(bio_key.encode("utf-8"))
        except (ValueError, TypeError) as exc:
            raise RuntimeError(
                "BIOMETRIC_ENCRYPTION_KEY must be a valid 32-byte urlsafe base64 Fernet key."
            ) from exc


def create_app(config_class=Config) -> Flask:
    """Create and configure the Flask application instance."""
    is_vercel = bool(getattr(config_class, "IS_VERCEL", False))
    instance_dir = getattr(config_class, "INSTANCE_DIR", None)
    app = Flask(
        __name__,
        instance_path=instance_dir if instance_dir else None,
        instance_relative_config=not bool(instance_dir),
    )
    app.config.from_object(config_class)
    _validate_runtime_configuration(app)

    if (app.config.get("IS_VERCEL") or app.config.get("IS_PRODUCTION")) and not app.config.get("TESTING"):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    if not is_vercel and not app.config.get("TESTING"):
        os.makedirs(app.instance_path, exist_ok=True)
        if not app.config.get("BLOB_READ_WRITE_TOKEN"):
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
        msg = "You do not have permission to access this resource."
        if _wants_json_response():
            return jsonify({"ok": False, "message": msg}), 403
        return render_template("errors/error.html", code=403, title="Access Denied", message=msg), 403

    @app.errorhandler(404)
    def not_found(error):
        msg = "The requested page could not be located."
        if _wants_json_response():
            return jsonify({"ok": False, "message": msg}), 404
        return render_template("errors/error.html", code=404, title="Page Not Found", message=msg), 404

    @app.errorhandler(500)
    def server_error(error):
        app.logger.exception("Unhandled server error on %s: %s", request.path, error)
        db.session.rollback()
        msg = "An unexpected server error occurred."
        if _wants_json_response():
            return jsonify({"ok": False, "message": msg}), 500
        return render_template("errors/error.html", code=500, title="Internal Server Error", message=msg), 500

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

    @app.teardown_appcontext
    def shutdown_db_session(exception=None):
        db.session.remove()

    # Only run automatic SQLite convenience migrations in local development
    db_uri = str(app.config.get("SQLALCHEMY_DATABASE_URI") or "")
    if (
        not app.config.get("TESTING")
        and not app.config.get("SKIP_STARTUP_MIGRATIONS")
        and not app.config.get("IS_PRODUCTION")
        and not app.config.get("IS_VERCEL")
        and db_uri.startswith("sqlite:///")
    ):
        with app.app_context():
            try:
                if inspect(db.engine).has_table("admins"):
                    run_safe_migrations(create_backup=True, backfill_sessions=True)
            except Exception:
                db.session.rollback()

    return app
