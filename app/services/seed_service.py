"""Database initialization and demonstration sample data seeder."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from flask import current_app, has_app_context

from app.extensions import db
from app.models import (
    AcademicSession,
    Admin,
    Attendance,
    AttendanceSession,
    AuditLog,
    SchoolClass,
    Section,
    Student,
    Teacher,
    TeacherSectionAssignment,
)


STANDARD_CLASSES: list[tuple[str, int]] = [
    ("Nursery", -2),
    ("LKG", -1),
    ("UKG", 0),
    ("Grade 1", 1),
    ("Grade 2", 2),
    ("Grade 3", 3),
    ("Grade 4", 4),
    ("Grade 5", 5),
    ("Grade 6", 6),
    ("Grade 7", 7),
    ("Grade 8", 8),
    ("Grade 9", 9),
    ("Grade 10", 10),
    ("Grade 11", 11),
    ("Grade 12", 12),
]


STANDARD_SECTIONS: tuple[str, ...] = ("A", "B", "C")


def get_standard_sections() -> tuple[str, ...]:
    """Return centrally configured standard section names (A, B, C)."""
    if has_app_context():
        configured = current_app.config.get("STANDARD_SECTIONS")
        if configured:
            return tuple(str(s).strip().upper() for s in configured if str(s).strip())
    return STANDARD_SECTIONS


def ensure_class_sections(
    school_class: SchoolClass,
    section_names: tuple[str, ...] | None = None,
) -> int:
    """Idempotently ensure a SchoolClass has all configured standard sections (A, B, C)."""
    targets = section_names or get_standard_sections()
    existing_secs = {
        s.name.upper(): s for s in Section.query.filter_by(class_id=school_class.id).all()
    }
    level = school_class.numeric_level if school_class.numeric_level is not None else 1
    room_prefix = max(1, level + 3) if level < 1 else level
    added = 0
    for idx, sec_name in enumerate(targets):
        clean_name = sec_name.strip().upper()
        if not clean_name or clean_name in existing_secs:
            continue
        sec = Section(
            name=clean_name,
            class_id=school_class.id,
            room_number=f"{room_prefix}0{idx + 1}",
            is_active=True,
        )
        db.session.add(sec)
        existing_secs[clean_name] = sec
        added += 1
    return added


def ensure_standard_classes(
    academic_session_id: int,
    default_sections: tuple[str, ...] | None = None,
) -> dict[str, int]:
    """
    Idempotently provision all classes from Nursery to Grade 12 for an academic session
    and ensure each class has Sections A, B, and C.
    Existing classes and sections are preserved untouched.
    """
    classes_added = 0
    sections_added = 0
    target_sections = default_sections or get_standard_sections()

    existing_classes = {
        c.name: c
        for c in SchoolClass.query.filter_by(academic_session_id=academic_session_id).all()
    }

    for class_name, level in STANDARD_CLASSES:
        cls = existing_classes.get(class_name)
        if cls is None:
            cls = SchoolClass(
                name=class_name,
                numeric_level=level,
                academic_session_id=academic_session_id,
                is_active=True,
            )
            db.session.add(cls)
            db.session.flush()
            existing_classes[class_name] = cls
            classes_added += 1
        elif cls.numeric_level is None:
            cls.numeric_level = level

        sections_added += ensure_class_sections(cls, section_names=target_sections)

    db.session.flush()
    return {"classes_added": classes_added, "sections_added": sections_added}


def seed_demo_data(create_sample_records: bool = True) -> None:
    """
    Initialize baseline school structure, demo admin/teacher accounts,
    and sample students/attendance records if the database is empty.
    """
    if Admin.query.first() is None:
        admin = Admin(
            username="admin",
            full_name="Principal Ram Bahadur Shrestha",
            email="admin@srrlss.edu.np",
            is_active=True,
        )
        admin.set_password("Admin@1234")
        db.session.add(admin)

    if AcademicSession.query.first() is None:
        session = AcademicSession(
            name="2083 BS (2026-2027)",
            start_date=date(2026, 4, 14),
            end_date=date(2027, 4, 13),
            is_current=True,
            is_active=True,
        )
        db.session.add(session)
        db.session.flush()
    else:
        session = AcademicSession.query.filter_by(is_current=True).first() or AcademicSession.query.first()

    if session is None:
        raise RuntimeError("Failed to resolve an AcademicSession during seeding.")

    if not create_sample_records:
        db.session.commit()
        return

    if Teacher.query.first() is None:
        t1 = Teacher(
            employee_id="TCH-001",
            username="sita.sharma",
            full_name="Sita Devi Sharma",
            email="sita.sharma@srrlss.edu.np",
            phone="9841000101",
            department="Computer Science",
            can_register_students=True,
            is_active=True,
        )
        t1.set_password("Teacher@1234")

        t2 = Teacher(
            employee_id="TCH-002",
            username="hari.adhikari",
            full_name="Hari Prasad Adhikari",
            email="hari.adhikari@srrlss.edu.np",
            phone="9841000102",
            department="Mathematics",
            can_register_students=False,
            is_active=True,
        )
        t2.set_password("Teacher@1234")
        db.session.add_all([t1, t2])
        db.session.flush()
    else:
        t1 = Teacher.query.first()
        t2 = Teacher.query.order_by(Teacher.id.desc()).first()

    if SchoolClass.query.first() is None:
        c8 = SchoolClass(name="Grade 8", numeric_level=8, academic_session_id=session.id)
        c9 = SchoolClass(name="Grade 9", numeric_level=9, academic_session_id=session.id)
        c10 = SchoolClass(name="Grade 10", numeric_level=10, academic_session_id=session.id)
        db.session.add_all([c8, c9, c10])
        db.session.flush()

        sec_8a = Section(name="A", class_id=c8.id, class_teacher_id=t1.id if t1 else None, room_number="201")
        sec_9a = Section(name="A", class_id=c9.id, class_teacher_id=t2.id if t2 else None, room_number="204")
        sec_10a = Section(name="A", class_id=c10.id, class_teacher_id=t1.id if t1 else None, room_number="301")
        sec_10b = Section(name="B", class_id=c10.id, class_teacher_id=t2.id if t2 else None, room_number="302")
        sec_10c = Section(name="C", class_id=c10.id, class_teacher_id=t1.id if t1 else None, room_number="303")
        db.session.add_all([sec_8a, sec_9a, sec_10a, sec_10b, sec_10c])
        db.session.flush()
        for sec in (sec_8a, sec_9a, sec_10a, sec_10b, sec_10c):
            if sec.class_teacher_id:
                db.session.add(TeacherSectionAssignment(teacher_id=sec.class_teacher_id, section_id=sec.id))
        ensure_standard_classes(session.id)
    else:
        ensure_standard_classes(session.id)
        c8 = SchoolClass.query.filter_by(name="Grade 8").first() or SchoolClass.query.first()
        if c8 is None:
            db.session.commit()
            return
        c9 = SchoolClass.query.filter_by(name="Grade 9").first() or c8
        c10 = SchoolClass.query.filter_by(name="Grade 10").first() or c8
        sec_8a = Section.query.filter_by(class_id=c8.id).first()
        if sec_8a is None:
            db.session.commit()
            return
        sec_9a = Section.query.filter_by(class_id=c9.id).first() or sec_8a
        sec_10a = Section.query.filter_by(class_id=c10.id, name="A").first() or sec_8a
        sec_10b = Section.query.filter_by(class_id=c10.id, name="B").first() or sec_10a

    if Student.query.first() is None:
        sample_students = [
            ("SRRL-2083-001", "Aarav Gurung", c10.id, sec_10a.id, 1, "Male", "aarav.gurung@gmail.com", "9801112201", True, False),
            ("SRRL-2083-002", "Anisha Karki", c10.id, sec_10a.id, 2, "Female", "anisha.karki@gmail.com", "9801112202", True, False),
            ("SRRL-2083-003", "Bikash Tamang", c10.id, sec_10a.id, 3, "Male", "bikash.tamang@gmail.com", "9801112203", True, False),
            ("SRRL-2083-004", "Prakriti Thapa", c10.id, sec_10b.id, 1, "Female", "prakriti.thapa@gmail.com", "9801112204", False, True),
            ("SRRL-2083-005", "Roshan Magar", c9.id, sec_9a.id, 1, "Male", "roshan.magar@gmail.com", "9801112205", True, False),
            ("SRRL-2083-006", "Sneha Poudel", c9.id, sec_9a.id, 2, "Female", "sneha.poudel@gmail.com", "9801112206", True, False),
            ("SRRL-2083-007", "Dipesh Rai", c8.id, sec_8a.id, 1, "Male", "dipesh.rai@gmail.com", "9801112207", True, False),
            ("SRRL-2083-008", "Kriti Basnet", c8.id, sec_8a.id, 2, "Female", "kriti.basnet@gmail.com", "9801112208", True, False),
        ]

        created_students = []
        for sid, name, cid, secid, roll, gender, gmail, phone, consent, alt_only in sample_students:
            st = Student(
                student_id=sid,
                full_name=name,
                class_id=cid,
                section_id=secid,
                academic_session_id=session.id,
                roll_number=roll,
                gender=gender,
                biometric_consent=consent,
                consent_obtained_by="Principal Ram Bahadur Shrestha" if consent else None,
                consent_recorded_at=datetime.now(timezone.utc).replace(tzinfo=None) if consent else None,
                alternative_attendance_only=alt_only,
                registration_date=date.today() - timedelta(days=30),
                is_active=True,
                created_by_role="admin",
                created_by_id=1,
            )
            st.gmail = gmail
            st.phone = phone
            db.session.add(st)
            created_students.append(st)
        db.session.flush()

        # Seed realistic attendance records for the past 10 school days (excluding today so today is clean or partial)
        today = date.today()
        pattern = [
            ("Present", time(8, 55, 12)),
            ("Present", time(8, 59, 4)),
            ("Late", time(9, 22, 41)),
            ("Present", time(9, 3, 18)),
            ("Present", time(8, 51, 33)),
            ("Absent", None),
            ("Present", time(9, 1, 9)),
            ("Late", time(9, 19, 55)),
        ]

        for day_offset in range(10, 0, -1):
            att_date = today - timedelta(days=day_offset)
            # Create closed session records per class/section
            for idx, st in enumerate(created_students):
                status, chk_time = pattern[(idx + day_offset) % len(pattern)]
                att = Attendance(
                    attendance_code=f"ATT-{att_date.strftime('%Y%m%d')}-{st.id:04d}",
                    student_pk=st.id,
                    student_code=st.student_id,
                    student_name=st.full_name,
                    class_id=st.class_id,
                    section_id=st.section_id,
                    academic_session_id=session.id,
                    attendance_date=att_date,
                    check_in_time=chk_time,
                    status=status,
                    verification_method="manual_entry" if st.alternative_attendance_only else "face_auto",
                    confidence_score=0.89 if (status != "Absent" and not st.alternative_attendance_only) else None,
                    marked_by_role="teacher",
                    marked_by_name="Sita Devi Sharma",
                    remarks="Demo sample attendance record",
                )
                db.session.add(att)

        # Add one partial open day for today (leaving some students unmarked so teacher can test live attendance!)
        for st in created_students[:3]:
            att = Attendance(
                attendance_code=f"ATT-{today.strftime('%Y%m%d')}-{st.id:04d}",
                student_pk=st.id,
                student_code=st.student_id,
                student_name=st.full_name,
                class_id=st.class_id,
                section_id=st.section_id,
                academic_session_id=session.id,
                attendance_date=today,
                check_in_time=time(8, 58, 10),
                status="Present",
                verification_method="manual_entry",
                marked_by_role="teacher",
                marked_by_name="Sita Devi Sharma",
                remarks="Sample check-in for today",
            )
            db.session.add(att)

        db.session.add(
            AuditLog(
                actor_role="system",
                actor_username="system",
                action="DEMO_DATABASE_INITIALIZED",
                target_type="AcademicSession",
                target_id=str(session.id),
                details="Initialized Shree Ratna Rajya Laxmi Secondary School demo data.",
            )
        )

    db.session.commit()
