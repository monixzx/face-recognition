"""Flask extension singletons."""

from __future__ import annotations

from typing import Optional

from flask_login import LoginManager
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Typed SQLAlchemy 2.0 declarative base preserving Flask-SQLAlchemy compatibility."""


class _StaffLoginManager(LoginManager):
    """LoginManager subclass providing explicit type hints for configuration attributes."""

    login_view: Optional[str]


db = SQLAlchemy(model_class=Base)
login_manager = _StaffLoginManager()
csrf = CSRFProtect()

login_manager.login_view = "auth.login"
login_manager.login_message = "Please sign in with an authorized staff account to continue."
login_manager.login_message_category = "warning"
login_manager.session_protection = "strong"
