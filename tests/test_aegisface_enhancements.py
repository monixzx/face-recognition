"""Comprehensive tests for AegisFace AI enhancements (Phases 2-8)."""

from __future__ import annotations

import base64
from datetime import date, time, timedelta
from unittest.mock import patch

import cv2
import numpy as np
import pytest

from app import create_app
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
from app.services.attendance_service import checkout_student_attendance, mark_student_attendance
from app.services.face_service import FaceDetectionResult, face_service
from app.services.seed_service import ensure_standard_classes
from app.timezone import get_app_today
from config import TestingConfig


@pytest.fixture()
def app():
    application = create_app(TestingConfig)
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app):
    return app.test_client()


def _create_admin(username="admin", password="Password@123"):
    adm = Admin(username=username, full_name="Principal Admin", email=f"{username}@srrlss.edu.np")
    adm.set_password(password)
    db.session.add(adm)
    db.session.commit()
    return adm


def _login(client, role, username, password):
    return client.post(
        "/auth/login",
        data={"role": role, "username": username, "password": password},
        follow_redirects=True,
    )


def _dummy_jpeg_data_url() -> str:
    img = np.full((180, 180, 3), 180, dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    b64 = base64.b64encode(buf.tobytes()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _setup_school_with_sections():
    sess = AcademicSession(
        name="2083 BS",
        start_date=date(2026, 4, 14),
        end_date=date(2027, 4, 13),
        is_current=True,
        is_active=True,
    )
    db.session.add(sess)
    db.session.flush()
    ensure_standard_classes(sess.id)
    db.session.commit()
    g10 = SchoolClass.query.filter_by(academic_session_id=sess.id, name="Grade 10").first()
    g9 = SchoolClass.query.filter_by(academic_session_id=sess.id, name="Grade 9").first()
    g10_secs = {
        s.name: s for s in Section.query.filter_by(class_id=g10.id).order_by(Section.name.asc()).all()
    }
    g9_secs = {
        s.name: s for s in Section.query.filter_by(class_id=g9.id).order_by(Section.name.asc()).all()
    }
    return sess, g10, g10_secs, g9, g9_secs


def test_teacher_multi_class_assignment_and_strict_access_control(client, app):
    with app.app_context():
        _create_admin()
        sess, g10, g10_secs, g9, g9_secs = _setup_school_with_sections()

        # Students in 10A, 10C, and 9A
        st_10a = Student(
            student_id="SRRL-T01",
            full_name="Student Ten A",
            class_id=g10.id,
            section_id=g10_secs["A"].id,
            academic_session_id=sess.id,
            roll_number=1,
            biometric_consent=True,
        )
        st_10c = Student(
            student_id="SRRL-T02",
            full_name="Student Ten C",
            class_id=g10.id,
            section_id=g10_secs["C"].id,
            academic_session_id=sess.id,
            roll_number=1,
            biometric_consent=True,
        )
        st_9a = Student(
            student_id="SRRL-T03",
            full_name="Student Nine A",
            class_id=g9.id,
            section_id=g9_secs["A"].id,
            academic_session_id=sess.id,
            roll_number=1,
            biometric_consent=True,
        )
        db.session.add_all([st_10a, st_10c, st_9a])
        db.session.commit()

        g10_id, g9_id = g10.id, g9.id
        sec10a_id, sec10b_id, sec10c_id = g10_secs["A"].id, g10_secs["B"].id, g10_secs["C"].id
        sec9a_id = g9_secs["A"].id
        st10a_pk, st10c_pk, st9a_pk = st_10a.id, st_10c.id, st_9a.id

    # Admin creates an unassigned teacher first
    _login(client, "admin", "admin", "Password@123")
    res_create = client.post(
        "/admin/teachers",
        data={
            "employee_id": "TCH-501",
            "full_name": "Scoped Teacher",
            "username": "scoped_teacher",
            "email": "scoped@srrlss.edu.np",
            "password": "StrongPass1!",
            "can_register_students": "on",
            "assigned_section_ids": [str(sec10a_id), str(sec10b_id)],
        },
        follow_redirects=True,
    )
    assert res_create.status_code == 200
    assert b"Scoped Teacher" in res_create.data

    with app.app_context():
        teacher = Teacher.query.filter_by(username="scoped_teacher").first()
        assert teacher is not None
        teacher_id = teacher.id
        assigned = {r.section_id for r in TeacherSectionAssignment.query.filter_by(teacher_id=teacher_id).all()}
        assert assigned == {sec10a_id, sec10b_id}

    client.post("/auth/logout")
    _login(client, "teacher", "scoped_teacher", "StrongPass1!")

    # Teacher sees assigned 10A student, NOT 10C or 9A
    dir_html = client.get("/students/").data.decode("utf-8")
    assert "Student Ten A" in dir_html
    assert "Student Ten C" not in dir_html
    assert "Student Nine A" not in dir_html

    # Allowed routes succeed
    assert client.get(f"/students/{st10a_pk}").status_code == 200
    assert client.get(f"/attendance/api/roster?class_id={g10_id}&section_id={sec10a_id}").status_code == 200
    assert client.get(f"/attendance/live?class_id={g10_id}&section_id={sec10b_id}").status_code == 200

    # Unauthorized direct URLs & API calls return 403
    assert client.get(f"/students/{st10c_pk}").status_code == 403
    assert client.get(f"/students/{st9a_pk}").status_code == 403
    assert client.get(f"/students/{st9a_pk}/edit").status_code == 403
    assert client.get(f"/attendance/live?class_id={g9_id}&section_id={sec9a_id}").status_code == 403
    assert client.get(f"/attendance/api/roster?class_id={g10_id}&section_id={sec10c_id}").status_code == 403
    assert client.get(f"/attendance/reports?class_id={g9_id}").status_code == 403
    assert client.get(f"/attendance/reports/export?class_id={g9_id}").status_code == 403
    assert client.get(f"/attendance/classes/{g9_id}").status_code == 403
    assert client.get(f"/dashboard/api/data?class_id={g9_id}").status_code == 403

    # Registration dropdown only lists assigned classes/sections (Grade 10, Sections A & B, NOT Grade 9 or 10C)
    reg_html = client.get("/students/register").data.decode("utf-8")
    assert f'value="{sec10a_id}"' in reg_html
    assert f'value="{sec10b_id}"' in reg_html
    assert f'value="{sec10c_id}"' not in reg_html
    assert f'value="{sec9a_id}"' not in reg_html

    # Admin updates teacher assignment: removes 10A/10B, assigns 9A ONLY
    client.post("/auth/logout")
    _login(client, "admin", "admin", "Password@123")
    res_edit = client.post(
        f"/admin/teachers/{teacher_id}/edit",
        data={
            "full_name": "Scoped Teacher",
            "email": "scoped@srrlss.edu.np",
            "can_register_students": "on",
            "assigned_section_ids": [str(sec9a_id)],
        },
        follow_redirects=True,
    )
    assert res_edit.status_code == 200

    client.post("/auth/logout")
    _login(client, "teacher", "scoped_teacher", "StrongPass1!")
    # Immediately loses 10A access and gains 9A access
    assert client.get(f"/students/{st10a_pk}").status_code == 403
    assert client.get(f"/students/{st9a_pk}").status_code == 200

    # Admin removes ALL assignments -> teacher gets NO access (never unrestricted!)
    client.post("/auth/logout")
    _login(client, "admin", "admin", "Password@123")
    client.post(
        f"/admin/teachers/{teacher_id}/edit",
        data={
            "full_name": "Scoped Teacher",
            "email": "scoped@srrlss.edu.np",
            "can_register_students": "on",
        },
        follow_redirects=True,
    )
    client.post("/auth/logout")
    _login(client, "teacher", "scoped_teacher", "StrongPass1!")
    empty_dir = client.get("/students/").data.decode("utf-8")
    assert "Student Ten A" not in empty_dir
    assert "Student Nine A" not in empty_dir
    assert client.get(f"/students/{st9a_pk}").status_code == 403
    assert client.get(f"/attendance/api/roster?class_id={g9_id}&section_id={sec9a_id}").status_code == 403


def test_sections_abc_in_both_portals_and_class_creation(client, app):
    with app.app_context():
        _create_admin()
        sess, g10, g10_secs, _, _ = _setup_school_with_sections()
        t = Teacher(
            employee_id="TCH-SEC",
            username="sec_teacher",
            full_name="Section Teacher",
            email="sec@srrlss.edu.np",
            can_register_students=True,
            is_active=True,
        )
        t.set_password("TeacherPass1!")
        db.session.add(t)
        db.session.flush()
        for sec in g10_secs.values():
            db.session.add(TeacherSectionAssignment(teacher_id=t.id, section_id=sec.id))
        db.session.commit()
        sess_id, g10_id = sess.id, g10.id
        sec_a, sec_b, sec_c = g10_secs["A"].id, g10_secs["B"].id, g10_secs["C"].id

    _login(client, "admin", "admin", "Password@123")
    # Newly created class via Admin automatically gets Sections A, B, C
    client.post(
        "/admin/academics/class",
        data={"academic_session_id": sess_id, "name": "Grade 11 Science", "numeric_level": "11"},
        follow_redirects=True,
    )
    with app.app_context():
        new_cls = SchoolClass.query.filter_by(name="Grade 11 Science").first()
        assert new_cls is not None
        new_secs = sorted([s.name for s in Section.query.filter_by(class_id=new_cls.id).all()])
        assert new_secs == ["A", "B", "C"]

    # Admin registration form shows Section A, B, C
    adm_reg = client.get("/students/register").data.decode("utf-8")
    assert "Section A" in adm_reg
    assert "Section B" in adm_reg
    assert "Section C" in adm_reg

    # Admin registers student in Section C
    res_adm_c = client.post(
        "/students/register",
        data={
            "student_id": "SRRL-SEC-C1",
            "full_name": "Section C Admin Student",
            "class_id": g10_id,
            "section_id": sec_c,
            "roll_number": "1",
            "registration_date": date.today().isoformat(),
            "next_action": "list",
        },
        follow_redirects=True,
    )
    assert res_adm_c.status_code == 200
    assert b"Section C Admin Student" in res_adm_c.data

    # Teacher registration form shows Section A, B, C and saves Section B
    client.post("/auth/logout")
    _login(client, "teacher", "sec_teacher", "TeacherPass1!")
    tch_reg = client.get("/students/register").data.decode("utf-8")
    assert f'value="{sec_a}"' in tch_reg
    assert f'value="{sec_b}"' in tch_reg
    assert f'value="{sec_c}"' in tch_reg

    res_tch_b = client.post(
        "/students/register",
        data={
            "student_id": "SRRL-SEC-B1",
            "full_name": "Section B Teacher Student",
            "class_id": g10_id,
            "section_id": sec_b,
            "roll_number": "1",
            "registration_date": date.today().isoformat(),
            "next_action": "list",
        },
        follow_redirects=True,
    )
    assert res_tch_b.status_code == 200
    with app.app_context():
        sb = Student.query.filter_by(student_id="SRRL-SEC-B1").first()
        sc = Student.query.filter_by(student_id="SRRL-SEC-C1").first()
        assert sb is not None and sb.section.name == "B"
        assert sc is not None and sc.section.name == "C"


def test_teacher_registration_permission_and_face_proceed_workflow(client, app):
    with app.app_context():
        _create_admin()
        sess, g10, g10_secs, _, _ = _setup_school_with_sections()

        t_att_only = Teacher(
            employee_id="TCH-NO-REG",
            username="att_only",
            full_name="Attendance Only Teacher",
            email="attonly@srrlss.edu.np",
            can_register_students=False,
            is_active=True,
        )
        t_att_only.set_password("TeacherPass1!")

        t_auth = Teacher(
            employee_id="TCH-YES-REG",
            username="can_reg",
            full_name="Authorized Reg Teacher",
            email="canreg@srrlss.edu.np",
            can_register_students=True,
            is_active=True,
        )
        t_auth.set_password("TeacherPass1!")
        db.session.add_all([t_att_only, t_auth])
        db.session.flush()

        sec10a = g10_secs["A"]
        db.session.add(TeacherSectionAssignment(teacher_id=t_att_only.id, section_id=sec10a.id))
        db.session.add(TeacherSectionAssignment(teacher_id=t_auth.id, section_id=sec10a.id))

        st = Student(
            student_id="SRRL-PERM-1",
            full_name="Existing Student",
            class_id=g10.id,
            section_id=sec10a.id,
            academic_session_id=sess.id,
            roll_number=1,
            biometric_consent=True,
        )
        db.session.add(st)
        db.session.commit()
        g10_id, sec10a_id, st_pk = g10.id, sec10a.id, st.id

    # 1) Unauthorized (Attendance Only) teacher cannot register, edit, or enroll face,
    #    but CAN view students and manage attendance in assigned section.
    _login(client, "teacher", "att_only", "TeacherPass1!")
    assert client.get("/students/").status_code == 200
    assert client.get(f"/students/{st_pk}").status_code == 200
    assert client.get("/students/register").status_code == 403
    assert client.post("/students/register", data={"student_id": "SRRL-X", "full_name": "X"}).status_code == 403
    assert client.get(f"/students/{st_pk}/edit").status_code == 403
    assert client.post(f"/students/{st_pk}/edit", data={"full_name": "Hacked"}).status_code == 403
    assert client.get(f"/face/register/{st_pk}").status_code == 403
    assert client.post("/face/api/enroll", json={"student_pk": st_pk, "frames": [], "consent_confirmed": True}).status_code == 403
    # Attendance management still allowed
    assert client.post("/attendance/api/manual", json={"student_pk": st_pk, "status": "Present"}).status_code == 200

    with app.app_context():
        assert db.session.get(Student, st_pk).full_name == "Existing Student"

    # 2) Authorized teacher: "Save & Proceed to Face Registration" without consent fails cleanly with NO duplicate
    client.post("/auth/logout")
    _login(client, "teacher", "can_reg", "TeacherPass1!")
    no_consent = client.post(
        "/students/register",
        data={
            "student_id": "SRRL-PERM-2",
            "full_name": "No Consent Face Attempt",
            "class_id": g10_id,
            "section_id": sec10a_id,
            "roll_number": "2",
            "registration_date": date.today().isoformat(),
            "next_action": "face",
        },
        follow_redirects=False,
    )
    assert no_consent.status_code == 200
    assert b"Biometric consent must be checked" in no_consent.data
    with app.app_context():
        assert Student.query.filter_by(student_id="SRRL-PERM-2").first() is None

    # 3) Authorized teacher: "Save & Proceed to Face Registration" WITH consent redirects cleanly to /face/register/<id> (NO 403!)
    with_consent = client.post(
        "/students/register",
        data={
            "student_id": "SRRL-PERM-2",
            "full_name": "Consented Face Student",
            "class_id": g10_id,
            "section_id": sec10a_id,
            "roll_number": "2",
            "registration_date": date.today().isoformat(),
            "biometric_consent": "on",
            "next_action": "face",
        },
        follow_redirects=False,
    )
    assert with_consent.status_code == 302
    with app.app_context():
        created = Student.query.filter_by(student_id="SRRL-PERM-2").first()
        assert created is not None
        created_pk = created.id
    assert f"/face/register/{created_pk}" in with_consent.headers["Location"]

    face_page = client.get(with_consent.headers["Location"])
    assert face_page.status_code == 200
    assert b"Consented Face Student" in face_page.data

    # 4) Authorized teacher can enroll face samples for newly registered student
    vec = np.ones(128, dtype=np.float32)
    vec /= np.linalg.norm(vec)
    mock_det = FaceDetectionResult(
        ok=True, message="ok", face_count=1, quality_score=0.95, embedding=vec, bbox=(10, 10, 80, 80)
    )
    with patch.object(face_service, "detect_single_face", return_value=mock_det):
        enr = client.post(
            "/face/api/enroll",
            json={"student_pk": created_pk, "frames": [_dummy_jpeg_data_url()], "consent_confirmed": True},
        )
        assert enr.status_code == 200
        assert enr.get_json()["ok"] is True


def test_smart_checkin_and_checkout_rules_and_concurrency(client, app):
    with app.app_context():
        _create_admin()
        sess, g10, g10_secs, _, _ = _setup_school_with_sections()
        sec10a = g10_secs["A"]

        st1 = Student(
            student_id="SRRL-CHK-1",
            full_name="Checkin Student",
            class_id=g10.id,
            section_id=sec10a.id,
            academic_session_id=sess.id,
            roll_number=1,
            biometric_consent=True,
        )
        st2 = Student(
            student_id="SRRL-CHK-2",
            full_name="Unchecked Student",
            class_id=g10.id,
            section_id=sec10a.id,
            academic_session_id=sess.id,
            roll_number=2,
            biometric_consent=True,
        )
        db.session.add_all([st1, st2])
        db.session.commit()
        st1_pk, st2_pk = st1.id, st2.id
        cls_id, sec_id = g10.id, sec10a.id

    _login(client, "admin", "admin", "Password@123")
    today_iso = get_app_today().isoformat()
    yesterday_iso = (get_app_today() - timedelta(days=1)).isoformat()

    # Historical attendance yesterday must stay untouched
    with app.app_context():
        s1 = db.session.get(Student, st1_pk)
        mark_student_attendance(
            s1,
            date.fromisoformat(yesterday_iso),
            "admin",
            "Principal Admin",
            "manual_entry",
            explicit_status="Present",
            explicit_check_in_time=time(8, 55, 0),
            explicit_check_out_time=time(15, 30, 0),
        )

    # Check-Out before Check-In is rejected
    pre_out = client.post("/attendance/api/checkout", json={"student_pk": st2_pk, "date": today_iso})
    assert pre_out.status_code == 400
    assert pre_out.get_json()["status"] == "not_checked_in"

    # Enroll st1 face
    vec = np.ones(128, dtype=np.float32)
    vec /= np.linalg.norm(vec)
    mock_det = FaceDetectionResult(
        ok=True, message="ok", face_count=1, quality_score=0.95, embedding=vec, bbox=(15, 15, 90, 90)
    )
    with patch.object(face_service, "detect_single_face", return_value=mock_det):
        assert client.post(
            "/face/api/enroll",
            json={"student_pk": st1_pk, "frames": [_dummy_jpeg_data_url()], "consent_confirmed": True},
        ).status_code == 200

        # 1st scan -> Check-In
        scan1 = client.post(
            "/attendance/api/recognize",
            json={"frame": _dummy_jpeg_data_url(), "class_id": cls_id, "section_id": sec_id, "date": today_iso},
        )
        j1 = scan1.get_json()
        assert scan1.status_code == 200
        assert j1["status"] == "marked"
        assert j1["can_checkout"] is True
        assert j1["checked_out"] is False

        # 2nd scan -> Duplicate prevented, shows exact message + Check-Out availability
        scan2 = client.post(
            "/attendance/api/recognize",
            json={"frame": _dummy_jpeg_data_url(), "class_id": cls_id, "section_id": sec_id, "date": today_iso},
        )
        j2 = scan2.get_json()
        assert j2["status"] == "already_marked"
        assert j2["message"] == "Attendance Already Marked — This student has already checked in today."
        assert j2["can_checkout"] is True
        assert j2["check_in_time"] != "-"

        with app.app_context():
            assert Attendance.query.filter_by(student_pk=st1_pk, attendance_date=date.fromisoformat(today_iso)).count() == 1

        # Adjust check_in_time to 08:30:00 so explicit checkout at 15:45:00 yields 7h 15m
        client.post(
            "/attendance/api/manual",
            json={
                "student_pk": st1_pk,
                "date": today_iso,
                "status": "Present",
                "check_in_time": "08:30:00",
                "allow_update": True,
            },
        )

        # Invalid Check-Out earlier than Check-In rejected
        early_out = client.post(
            "/attendance/api/checkout",
            json={"student_pk": st1_pk, "date": today_iso, "check_out_time": "08:00:00"},
        )
        assert early_out.status_code == 400
        assert early_out.get_json()["status"] == "invalid_time"

        # Valid Check-Out succeeds and updates existing record
        chk_out = client.post(
            "/attendance/api/checkout",
            json={"student_pk": st1_pk, "date": today_iso, "check_out_time": "15:45:00"},
        )
        jo = chk_out.get_json()
        assert chk_out.status_code == 200
        assert jo["ok"] is True
        assert jo["status"] == "checked_out"
        assert jo["message"] == "Check-Out Successful — Attendance session completed."
        assert jo["check_in_time"] == "08:30:00"
        assert jo["check_out_time"] == "15:45:00"
        assert jo["total_duration"] == "7h 15m"

        # Double Check-Out rejected with 409
        dup_out = client.post(
            "/attendance/api/checkout",
            json={"student_pk": st1_pk, "date": today_iso, "check_out_time": "16:00:00"},
        )
        assert dup_out.status_code == 409
        assert dup_out.get_json()["status"] == "already_checked_out"

        # 3rd face scan after Check-Out returns already_checked_out, does not overwrite
        scan3 = client.post(
            "/attendance/api/recognize",
            json={"frame": _dummy_jpeg_data_url(), "class_id": cls_id, "section_id": sec_id, "date": today_iso},
        )
        j3 = scan3.get_json()
        assert j3["status"] == "already_checked_out"
        assert j3["check_out_time"] == "15:45:00"
        assert j3["can_checkout"] is False

    # Verify DB integrity, audit log, and historical preservation
    with app.app_context():
        today_recs = Attendance.query.filter_by(student_pk=st1_pk, attendance_date=date.fromisoformat(today_iso)).all()
        assert len(today_recs) == 1
        assert today_recs[0].check_out_time == time(15, 45, 0)
        hist_rec = Attendance.query.filter_by(student_pk=st1_pk, attendance_date=date.fromisoformat(yesterday_iso)).first()
        assert hist_rec is not None and hist_rec.check_out_time == time(15, 30, 0)
        assert AuditLog.query.filter_by(action="ATTENDANCE_CHECK_IN").first() is not None
        assert AuditLog.query.filter_by(action="ATTENDANCE_CHECK_OUT").first() is not None

        # Direct service double-checkout guard
        s1 = db.session.get(Student, st1_pk)
        ok_again, _, _, code_again = checkout_student_attendance(
            s1, date.fromisoformat(today_iso), "admin", "Principal Admin"
        )
        assert ok_again is False
        assert code_again == "already_checked_out"


def test_daily_attendance_date_navigation_and_boundaries(client, app):
    with app.app_context():
        _create_admin()
        sess, g10, g10_secs, _, _ = _setup_school_with_sections()
        sec10a = g10_secs["A"]
        st = Student(
            student_id="SRRL-NAV-1",
            full_name="Nav Student",
            class_id=g10.id,
            section_id=sec10a.id,
            academic_session_id=sess.id,
            roll_number=1,
        )
        db.session.add(st)
        db.session.commit()
        mark_student_attendance(st, date(2026, 2, 28), "admin", "Principal Admin", "manual_entry", explicit_status="Present")
        mark_student_attendance(st, date(2026, 3, 1), "admin", "Principal Admin", "manual_entry", explicit_status="Late")
        mark_student_attendance(st, date(2025, 12, 31), "admin", "Principal Admin", "manual_entry", explicit_status="Present")
        g10_id, sec10a_id = g10.id, sec10a.id

    _login(client, "admin", "admin", "Password@123")
    today_iso = get_app_today().isoformat()

    # Month boundary: 2026-03-01 -> Prev Day is 2026-02-28
    res_mar1 = client.get(f"/attendance/sessions?date=2026-03-01&class_id={g10_id}&section_id={sec10a_id}")
    html_mar1 = res_mar1.data.decode("utf-8")
    assert res_mar1.status_code == 200
    assert "Daily Attendance View &mdash; 2026-03-01" in html_mar1
    assert "date=2026-02-28" in html_mar1
    assert "date=2026-03-02" in html_mar1
    assert "Late" in html_mar1

    # Year boundary: 2026-01-01 -> Prev Day is 2025-12-31
    res_jan1 = client.get("/attendance/sessions?date=2026-01-01")
    html_jan1 = res_jan1.data.decode("utf-8")
    assert "date=2025-12-31" in html_jan1

    # Today disables Next Day button
    res_today = client.get(f"/attendance/sessions?date={today_iso}")
    html_today = res_today.data.decode("utf-8")
    assert f"Daily Attendance View &mdash; {today_iso}" in html_today
    assert 'id="nextDayBtn" disabled' in html_today

    # Future date query is clamped to Today
    future_iso = (get_app_today() + timedelta(days=10)).isoformat()
    res_future = client.get(f"/attendance/sessions?date={future_iso}")
    html_future = res_future.data.decode("utf-8")
    assert f"Daily Attendance View &mdash; {today_iso}" in html_future
    assert "Future dates cannot be viewed" in html_future

    # All Academic Sessions filter ("") is preserved in Prev/Today links
    res_all_sess = client.get(f"/attendance/sessions?academic_session_id=&date=2026-03-01&class_id={g10_id}")
    html_all = res_all_sess.data.decode("utf-8")
    assert "academic_session_id=&amp;" in html_all or "academic_session_id=" in html_all
