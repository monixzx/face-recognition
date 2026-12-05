"""SQLAlchemy database models for Shree Ratna Rajya Laxmi Secondary School."""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import TYPE_CHECKING, Optional

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, String, Text, Time
from sqlalchemy.dialects.mysql import MEDIUMBLOB
from sqlalchemy.orm import DynamicMapped, Mapped, mapped_column, relationship
from werkzeug.security import check_password_hash, generate_password_hash

from app.extensions import Base, db
from app.security import decrypt_text, encrypt_text, mask_email, mask_phone

if TYPE_CHECKING:
    from flask_sqlalchemy.model import Model as _FSAModel

    class _BaseModel(_FSAModel, Base):
        """Static-typing bridge combining Flask-SQLAlchemy Query with DeclarativeBase."""
else:
    _BaseModel = db.Model


def utc_now() -> datetime:
    """Return timezone-naive UTC datetime for consistent SQLite/MySQL storage."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class _StaffAccountMixin:
    """Flask-Login user interface compatible with mapped boolean `is_active` columns."""

    is_active: Mapped[bool]

    @property
    def is_authenticated(self) -> bool:
        return bool(self.is_active)

    @property
    def is_anonymous(self) -> bool:
        return False

    def get_id(self) -> str:
        raise NotImplementedError

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _StaffAccountMixin):
            return self.get_id() == other.get_id()
        return NotImplemented

    def __ne__(self, other: object) -> bool:
        equal = self.__eq__(other)
        if equal is NotImplemented:
            return NotImplemented
        return not equal


class Admin(_StaffAccountMixin, _BaseModel):
    """School administrator account."""

    __tablename__ = "admins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    theme_preference: Mapped[str] = mapped_column(String(16), default="system", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    @property
    def role(self) -> str:
        return "admin"

    def get_id(self) -> str:
        return f"admin:{self.id}"

    def set_password(self, raw_password: str) -> None:
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password: str) -> bool:
        return check_password_hash(self.password_hash, raw_password)


class Teacher(_StaffAccountMixin, _BaseModel):
    """Authorized teacher account managed by Administrators."""

    __tablename__ = "teachers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    phone: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    department: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    can_register_students: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    theme_preference: Mapped[str] = mapped_column(String(16), default="system", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    assigned_sections: DynamicMapped["Section"] = relationship(
        "Section", back_populates="class_teacher", lazy="dynamic"
    )
    section_assignments: DynamicMapped["TeacherSectionAssignment"] = relationship(
        "TeacherSectionAssignment",
        back_populates="teacher",
        cascade="all, delete-orphan",
        lazy="dynamic",
    )

    @property
    def role(self) -> str:
        return "teacher"

    def get_id(self) -> str:
        return f"teacher:{self.id}"

    def set_password(self, raw_password: str) -> None:
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password: str) -> bool:
        return check_password_hash(self.password_hash, raw_password)


class AcademicSession(_BaseModel):
    """Academic year/session (e.g., 2083 BS / 2026-2027)."""

    __tablename__ = "academic_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    is_current: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)

    classes: DynamicMapped["SchoolClass"] = relationship(
        "SchoolClass", back_populates="academic_session", lazy="dynamic"
    )


class SchoolClass(_BaseModel):
    """Grade/Class within an academic session."""

    __tablename__ = "classes"
    __table_args__ = (
        db.UniqueConstraint("name", "academic_session_id", name="uq_class_name_session"),
        Index("ix_classes_session_active_level", "academic_session_id", "is_active", "numeric_level"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    numeric_level: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    academic_session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("academic_sessions.id"), nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    academic_session: Mapped["AcademicSession"] = relationship(
        "AcademicSession", back_populates="classes"
    )
    sections: DynamicMapped["Section"] = relationship(
        "Section",
        back_populates="school_class",
        cascade="all, delete-orphan",
        lazy="dynamic",
    )
    students: DynamicMapped["Student"] = relationship(
        "Student", back_populates="school_class", lazy="dynamic"
    )


class Section(_BaseModel):
    """Section belonging to a Class (e.g., Section A, Section B)."""

    __tablename__ = "sections"
    __table_args__ = (
        db.UniqueConstraint("name", "class_id", name="uq_section_name_class"),
        Index("ix_sections_class_active", "class_id", "is_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(30), nullable=False)
    class_id: Mapped[int] = mapped_column(Integer, ForeignKey("classes.id"), nullable=False)
    class_teacher_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("teachers.id"), nullable=True
    )
    room_number: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    school_class: Mapped["SchoolClass"] = relationship("SchoolClass", back_populates="sections")
    class_teacher: Mapped[Optional["Teacher"]] = relationship(
        "Teacher", back_populates="assigned_sections"
    )
    teacher_assignments: DynamicMapped["TeacherSectionAssignment"] = relationship(
        "TeacherSectionAssignment",
        back_populates="section",
        cascade="all, delete-orphan",
        lazy="dynamic",
    )
    students: DynamicMapped["Student"] = relationship(
        "Student", back_populates="section", lazy="dynamic"
    )


class TeacherSectionAssignment(_BaseModel):
    """Explicit many-to-many assignment binding a Teacher to permitted Classes/Sections."""

    __tablename__ = "teacher_section_assignments"
    __table_args__ = (
        db.UniqueConstraint("teacher_id", "section_id", name="uq_teacher_section_assignment"),
        Index("ix_tsa_teacher", "teacher_id"),
        Index("ix_tsa_section", "section_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    teacher_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("teachers.id", ondelete="CASCADE"), nullable=False
    )
    section_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sections.id", ondelete="CASCADE"), nullable=False
    )
    assigned_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)

    teacher: Mapped["Teacher"] = relationship("Teacher", back_populates="section_assignments")
    section: Mapped["Section"] = relationship("Section", back_populates="teacher_assignments")


class Student(_BaseModel):
    """Registered student record with encrypted sensitive contact attributes."""

    __tablename__ = "students"
    __table_args__ = (
        db.UniqueConstraint(
            "class_id",
            "section_id",
            "roll_number",
            "academic_session_id",
            name="uq_student_roll_in_section",
        ),
        Index("ix_students_class_section_active", "class_id", "section_id", "is_active"),
        Index("ix_students_session_active", "academic_session_id", "is_active"),
        Index("ix_students_class_sec_roll_name", "class_id", "section_id", "roll_number", "full_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    class_id: Mapped[int] = mapped_column(Integer, ForeignKey("classes.id"), nullable=False)
    section_id: Mapped[int] = mapped_column(Integer, ForeignKey("sections.id"), nullable=False)
    academic_session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("academic_sessions.id"), nullable=False
    )
    roll_number: Mapped[int] = mapped_column(Integer, nullable=False)
    gender: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    gmail_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    phone_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    photo_filename: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # Privacy and consent fields
    biometric_consent: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    consent_obtained_by: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    consent_recorded_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    alternative_attendance_only: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    registration_date: Mapped[date] = mapped_column(Date, default=date.today, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_by_role: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    created_by_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now, onupdate=utc_now, nullable=False
    )

    school_class: Mapped["SchoolClass"] = relationship("SchoolClass", back_populates="students")
    section: Mapped["Section"] = relationship("Section", back_populates="students")
    academic_session: Mapped["AcademicSession"] = relationship("AcademicSession")
    face_template: Mapped[Optional["FaceTemplate"]] = relationship(
        "FaceTemplate",
        back_populates="student",
        uselist=False,
        cascade="all, delete-orphan",
    )
    attendance_records: DynamicMapped["Attendance"] = relationship(
        "Attendance",
        back_populates="student",
        cascade="all, delete-orphan",
        lazy="dynamic",
    )

    @property
    def gmail(self) -> str:
        return decrypt_text(self.gmail_encrypted)

    @gmail.setter
    def gmail(self, value: Optional[str]) -> None:
        self.gmail_encrypted = encrypt_text(value)

    @property
    def phone(self) -> str:
        return decrypt_text(self.phone_encrypted)

    @phone.setter
    def phone(self, value: Optional[str]) -> None:
        self.phone_encrypted = encrypt_text(value)

    @property
    def masked_gmail(self) -> str:
        return mask_email(self.gmail)

    @property
    def masked_phone(self) -> str:
        return mask_phone(self.phone)

    @property
    def has_face_registered(self) -> bool:
        return self.face_template is not None


class FaceTemplate(_BaseModel):
    """Protected encrypted biometric template linked to a Student's unique ID."""

    __tablename__ = "face_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_pk: Mapped[int] = mapped_column(
        Integer, ForeignKey("students.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    student_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    encrypted_template: Mapped[bytes] = mapped_column(
        LargeBinary().with_variant(MEDIUMBLOB, "mysql"), nullable=False
    )
    template_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(
        String(40), nullable=False, default="opencv-lbphog-v1"
    )
    samples_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    quality_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    consent_verified: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    registered_by_role: Mapped[str] = mapped_column(String(20), nullable=False)
    registered_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    registered_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now, onupdate=utc_now, nullable=False
    )
    retention_expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    student: Mapped["Student"] = relationship("Student", back_populates="face_template")


class AttendanceSession(_BaseModel):
    """Daily class/section attendance roll-call session."""

    __tablename__ = "attendance_sessions"
    __table_args__ = (
        db.UniqueConstraint(
            "session_date",
            "class_id",
            "section_id",
            name="uq_attendance_session_daily",
        ),
        Index("ix_att_sessions_date_status", "session_date", "status"),
        Index("ix_att_sessions_session_class_sec", "academic_session_id", "class_id", "section_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    class_id: Mapped[int] = mapped_column(Integer, ForeignKey("classes.id"), nullable=False)
    section_id: Mapped[int] = mapped_column(Integer, ForeignKey("sections.id"), nullable=False)
    academic_session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("academic_sessions.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), default="open", nullable=False)
    late_cutoff_time: Mapped[str] = mapped_column(String(8), default="09:15", nullable=False)
    opened_by_role: Mapped[str] = mapped_column(String(20), nullable=False)
    opened_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)
    closed_by_role: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    closed_by_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    school_class: Mapped["SchoolClass"] = relationship("SchoolClass")
    section: Mapped["Section"] = relationship("Section")
    academic_session: Mapped["AcademicSession"] = relationship("AcademicSession")


class Attendance(_BaseModel):
    """Student daily attendance record (one record per student per session/date)."""

    __tablename__ = "attendance"
    __table_args__ = (
        db.UniqueConstraint(
            "student_pk",
            "attendance_date",
            "academic_session_id",
            name="uq_student_daily_attendance",
        ),
        Index(
            "ix_attendance_session_date_class_sec",
            "academic_session_id",
            "attendance_date",
            "class_id",
            "section_id",
        ),
        Index("ix_attendance_att_session_id", "attendance_session_id"),
        Index("ix_attendance_method", "verification_method"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attendance_code: Mapped[str] = mapped_column(
        String(32), unique=True, nullable=False, index=True
    )
    student_pk: Mapped[int] = mapped_column(
        Integer, ForeignKey("students.id", ondelete="CASCADE"), nullable=False
    )
    student_code: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    student_name: Mapped[str] = mapped_column(String(120), nullable=False)
    class_id: Mapped[int] = mapped_column(Integer, ForeignKey("classes.id"), nullable=False)
    section_id: Mapped[int] = mapped_column(Integer, ForeignKey("sections.id"), nullable=False)
    academic_session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("academic_sessions.id"), nullable=False
    )
    attendance_session_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("attendance_sessions.id"), nullable=True
    )
    attendance_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    check_in_time: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    check_out_time: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    verification_method: Mapped[str] = mapped_column(
        String(32), nullable=False, default="manual_entry"
    )
    confidence_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    marked_by_role: Mapped[str] = mapped_column(String(20), nullable=False)
    marked_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    check_out_by_role: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    check_out_by_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    remarks: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now, onupdate=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship("Student", back_populates="attendance_records")
    school_class: Mapped["SchoolClass"] = relationship("SchoolClass")
    section: Mapped["Section"] = relationship("Section")
    academic_session: Mapped["AcademicSession"] = relationship("AcademicSession")
    attendance_session: Mapped[Optional["AttendanceSession"]] = relationship("AttendanceSession")

    @property
    def is_checked_out(self) -> bool:
        return self.check_out_time is not None

    @property
    def duration_seconds(self) -> Optional[int]:
        if self.check_in_time is None or self.check_out_time is None:
            return None
        dt_in = datetime.combine(self.attendance_date, self.check_in_time)
        dt_out = datetime.combine(self.attendance_date, self.check_out_time)
        diff = int((dt_out - dt_in).total_seconds())
        return max(0, diff)

    @property
    def formatted_duration(self) -> str:
        secs = self.duration_seconds
        if secs is None:
            return "-"
        hours, rem = divmod(secs, 3600)
        minutes, seconds = divmod(rem, 60)
        if hours > 0:
            return f"{hours}h {minutes:02d}m"
        if minutes > 0:
            return f"{minutes}m {seconds:02d}s"
        return f"{seconds}s"


class AuditLog(_BaseModel):
    """Audit trail of administrative and sensitive biometric/attendance actions."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_role: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    actor_username: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    target_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    target_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now, nullable=False, index=True
    )
