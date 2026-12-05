"""End-to-end test suite for Smart Face Recognition Attendance System."""

from __future__ import annotations

import base64
import csv
import io
from datetime import date, datetime, timezone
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
    AuditLog,
    FaceTemplate,
    SchoolClass,
    Section,
    Student,
    Teacher,
)
from app.services.face_service import FaceDetectionResult, face_service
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
    adm = Admin(username=username, full_name="School Principal", email=f"{username}@srrlss.edu.np")
    adm.set_password(password)
    db.session.add(adm)
    db.session.commit()
    return adm


def _create_structure():
    sess = AcademicSession(
        name="2083 BS",
        start_date=date(2026, 4, 14),
        end_date=date(2027, 4, 13),
        is_current=True,
    )
    db.session.add(sess)
    db.session.flush()
    cls = SchoolClass(name="Grade 10", numeric_level=10, academic_session_id=sess.id)
    db.session.add(cls)
    db.session.flush()
    sec = Section(name="A", class_id=cls.id, room_number="301")
    db.session.add(sec)
    db.session.commit()
    return sess, cls, sec


def _login(client, role, username, password):
    return client.post(
        "/auth/login",
        data={"role": role, "username": username, "password": password},
        follow_redirects=True,
    )


def _dummy_jpeg_data_url() -> str:
    img = np.full((200, 200, 3), 180, dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    b64 = base64.b64encode(buf.tobytes()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def test_homepage_and_first_admin_setup(client, app):
    res = client.get("/")
    assert res.status_code == 200
    assert b"Shree Ratna Rajya Laxmi Secondary School" in res.data
    assert b"Smart Face Recognition Attendance System" in res.data

    # Setup first admin
    res = client.post(
        "/auth/setup-admin",
        data={
            "full_name": "Principal Admin",
            "username": "principal",
            "email": "principal@srrlss.edu.np",
            "password": "StrongPassword1!",
            "confirm_password": "StrongPassword1!",
        },
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert b"Administrator account created successfully" in res.data

    # Setup endpoint must now lock out further admin creation
    res2 = client.get("/auth/setup-admin", follow_redirects=True)
    assert b"already initialized" in res2.data


def test_rbac_and_student_registration_authorization(client, app):
    with app.app_context():
        _create_admin()
        _, cls, sec = _create_structure()

        t_unauth = Teacher(
            employee_id="TCH-10",
            username="teacher1",
            full_name="Unauthorized Teacher",
            email="t1@srrlss.edu.np",
            can_register_students=False,
            is_active=True,
        )
        t_unauth.set_password("TeacherPass1!")

        t_auth = Teacher(
            employee_id="TCH-11",
            username="teacher2",
            full_name="Authorized Teacher",
            email="t2@srrlss.edu.np",
            can_register_students=True,
            is_active=True,
        )
        t_auth.set_password("TeacherPass1!")

        t_inactive = Teacher(
            employee_id="TCH-12",
            username="teacher3",
            full_name="Inactive Teacher",
            email="t3@srrlss.edu.np",
            can_register_students=True,
            is_active=False,
        )
        t_inactive.set_password("TeacherPass1!")
        db.session.add_all([t_unauth, t_auth, t_inactive])
        db.session.flush()
        sec.class_teacher_id = t_auth.id
        db.session.commit()
        cls_id, sec_id = cls.id, sec.id

    # Anonymous user redirected from dashboard
    assert client.get("/dashboard/").status_code == 302

    # Inactive teacher blocked
    res = _login(client, "teacher", "teacher3", "TeacherPass1!")
    assert b"deactivated" in res.data

    # Unauthorized teacher blocked from admin & student registration
    _login(client, "teacher", "teacher1", "TeacherPass1!")
    assert client.get("/admin/teachers").status_code == 403
    assert client.get("/students/register").status_code == 403
    client.post("/auth/logout")

    # Authorized teacher can register student, duplicate Student ID blocked
    _login(client, "teacher", "teacher2", "TeacherPass1!")
    res = client.post(
        "/students/register",
        data={
            "student_id": "SRRL-101",
            "full_name": "Nabin Shrestha",
            "class_id": cls_id,
            "section_id": sec_id,
            "roll_number": "1",
            "gender": "Male",
            "gmail": "nabin@gmail.com",
            "phone": "9800000001",
            "registration_date": date.today().isoformat(),
            "biometric_consent": "on",
            "next_action": "list",
        },
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert b"Nabin Shrestha" in res.data

    # Duplicate Student ID prevented
    res_dup = client.post(
        "/students/register",
        data={
            "student_id": "SRRL-101",
            "full_name": "Duplicate Student",
            "class_id": cls_id,
            "section_id": sec_id,
            "roll_number": "2",
            "registration_date": date.today().isoformat(),
        },
        follow_redirects=True,
    )
    assert b"already registered" in res_dup.data

    with app.app_context():
        st = Student.query.filter_by(student_id="SRRL-101").first()
        assert st is not None
        # Contact fields encrypted at rest
        assert st.gmail_encrypted != "nabin@gmail.com"
        assert st.gmail == "nabin@gmail.com"
        assert st.masked_gmail.startswith("na")


def test_face_enrollment_encryption_and_attendance_workflow(client, app):
    with app.app_context():
        _create_admin()
        sess, cls, sec = _create_structure()

        st1 = Student(
            student_id="SRRL-201",
            full_name="Suman Rai",
            class_id=cls.id,
            section_id=sec.id,
            academic_session_id=sess.id,
            roll_number=1,
            biometric_consent=True,
            alternative_attendance_only=False,
        )
        st2 = Student(
            student_id="SRRL-202",
            full_name="Maya Tamang",
            class_id=cls.id,
            section_id=sec.id,
            academic_session_id=sess.id,
            roll_number=2,
            biometric_consent=False,
            alternative_attendance_only=True,
        )
        db.session.add_all([st1, st2])
        db.session.commit()
        st1_pk, st2_pk = st1.id, st2.id
        cls_id, sec_id = cls.id, sec.id

    _login(client, "admin", "admin", "Password@123")

    # Real OpenCV cascade rejects blank frame (0 faces)
    res_blank = client.post("/face/api/validate-frame", json={"frame": _dummy_jpeg_data_url()})
    assert res_blank.status_code == 200
    assert res_blank.get_json()["ok"] is False

    # Opted-out student cannot enroll face
    res_optout = client.post(
        "/face/api/enroll",
        json={"student_pk": st2_pk, "frames": [_dummy_jpeg_data_url()], "consent_confirmed": True},
    )
    assert res_optout.status_code == 400

    # Enroll consented student using consistent deterministic embedding
    vec_a = np.ones(128, dtype=np.float32)
    vec_a /= np.linalg.norm(vec_a)
    mock_det = FaceDetectionResult(
        ok=True,
        message="Single clear face verified.",
        face_count=1,
        quality_score=0.92,
        embedding=vec_a,
        bbox=(20, 20, 100, 100),
    )

    with patch.object(face_service, "detect_single_face", return_value=mock_det):
        res_enroll = client.post(
            "/face/api/enroll",
            json={
                "student_pk": st1_pk,
                "frames": [_dummy_jpeg_data_url(), _dummy_jpeg_data_url()],
                "consent_confirmed": True,
            },
        )
        assert res_enroll.status_code == 200
        assert res_enroll.get_json()["ok"] is True

        with app.app_context():
            tpl = FaceTemplate.query.filter_by(student_pk=st1_pk).first()
            assert tpl is not None
            assert tpl.student_code == "SRRL-201"
            # Verify encrypted payload is not plain JSON
            assert b"opencv-lbphog-v1" not in tpl.encrypted_template

        # Live face recognition marks st1 Present automatically
        today_iso = date.today().isoformat()
        res_rec = client.post(
            "/attendance/api/recognize",
            json={
                "frame": _dummy_jpeg_data_url(),
                "class_id": cls_id,
                "section_id": sec_id,
                "date": today_iso,
            },
        )
        payload = res_rec.get_json()
        assert payload["ok"] is True
        assert payload["status"] == "marked"
        assert payload["student_id"] == "SRRL-201"

        # Second scan same day prevents duplicate entry
        res_dup = client.post(
            "/attendance/api/recognize",
            json={
                "frame": _dummy_jpeg_data_url(),
                "class_id": cls_id,
                "section_id": sec_id,
                "date": today_iso,
            },
        )
        assert res_dup.get_json()["status"] == "already_marked"

    # Before closing session, st2 MUST NOT be auto-marked Absent
    with app.app_context():
        assert Attendance.query.filter_by(student_pk=st2_pk).first() is None

    # Close session -> st2 automatically marked Absent
    res_close = client.post(
        "/attendance/session/close",
        data={"class_id": cls_id, "section_id": sec_id, "date": date.today().isoformat()},
        follow_redirects=True,
    )
    assert res_close.status_code == 200
    with app.app_context():
        att2 = Attendance.query.filter_by(student_pk=st2_pk).first()
        assert att2 is not None
        assert att2.status == "Absent"

    # CSV export contains required exact columns
    res_csv = client.get("/attendance/reports/export")
    assert res_csv.status_code == 200
    text = res_csv.data.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == [
        "Student ID",
        "Student Name",
        "Class",
        "Section",
        "Date",
        "Check-in Time",
        "Attendance Status",
    ]
    assert len(rows) == 3  # header + 2 students

    # Manual correction updates Absent -> Late and writes AuditLog
    res_corr = client.post(
        "/attendance/api/manual",
        json={"student_pk": st2_pk, "status": "Late", "date": date.today().isoformat(), "allow_update": True},
    )
    assert res_corr.status_code == 200
    assert res_corr.get_json()["attendance_status"] == "Late"

    with app.app_context():
        assert AuditLog.query.filter_by(action="ATTENDANCE_MANUAL_CORRECTION").first() is not None
        assert AuditLog.query.filter_by(action="ATTENDANCE_CSV_EXPORTED").first() is not None

    # All core pages render 200 OK with school name displayed
    for path in (
        "/dashboard/",
        "/students/",
        "/students/register",
        "/face/register",
        "/attendance/live",
        "/attendance/reports",
        "/admin/teachers",
        "/admin/academics",
        "/admin/audit-logs",
        "/privacy-policy",
    ):
        page_res = client.get(path)
        assert page_res.status_code == 200, f"Expected 200 on {path}, got {page_res.status_code}"
        assert b"Shree Ratna Rajya Laxmi Secondary School" in page_res.data


def test_multi_face_simultaneous_recognition(client, app):
    with app.app_context():
        _create_admin()
        sess, cls, sec = _create_structure()

        students = []
        for idx, (code, name) in enumerate(
            [("SRRL-301", "Alice Gurung"), ("SRRL-302", "Bob Thapa"), ("SRRL-303", "Charlie Lama")],
            start=1,
        ):
            st = Student(
                student_id=code,
                full_name=name,
                class_id=cls.id,
                section_id=sec.id,
                academic_session_id=sess.id,
                roll_number=idx,
                biometric_consent=True,
                alternative_attendance_only=False,
            )
            db.session.add(st)
            students.append(st)
        db.session.commit()
        st_pks = [s.id for s in students]
        cls_id, sec_id = cls.id, sec.id

    _login(client, "admin", "admin", "Password@123")

    # Verify live page includes multi-face controls
    live_res = client.get("/attendance/live")
    assert live_res.status_code == 200
    assert b'id="multiFaceSwitch"' in live_res.data

    # Blank frame in multi-face mode returns no_face cleanly
    blank_multi = client.post(
        "/attendance/api/recognize",
        json={
            "frame": _dummy_jpeg_data_url(),
            "class_id": cls_id,
            "section_id": sec_id,
            "date": date.today().isoformat(),
            "multi_face": True,
        },
    )
    assert blank_multi.status_code == 200
    blank_json = blank_multi.get_json()
    assert blank_json["ok"] is False
    assert blank_json["multi_face"] is True
    assert blank_json["status"] == "no_face"
    assert blank_json["face_count"] == 0

    # Orthogonal unit embeddings for 3 students + unknown face
    vec_a = np.zeros(128, dtype=np.float32)
    vec_a[0] = 1.0
    vec_b = np.zeros(128, dtype=np.float32)
    vec_b[1] = 1.0
    vec_c = np.zeros(128, dtype=np.float32)
    vec_c[2] = 1.0
    vec_unknown = np.zeros(128, dtype=np.float32)
    vec_unknown[3] = 1.0

    for pk, vec in zip(st_pks, [vec_a, vec_b, vec_c]):
        det = FaceDetectionResult(
            ok=True,
            message="Single clear face verified.",
            face_count=1,
            quality_score=0.95,
            embedding=vec,
            bbox=(10, 10, 90, 90),
        )
        with patch.object(face_service, "detect_single_face", return_value=det):
            enr = client.post(
                "/face/api/enroll",
                json={"student_pk": pk, "frames": [_dummy_jpeg_data_url()], "consent_confirmed": True},
            )
            assert enr.status_code == 200

    # Multi-face scan with Alice, Bob, an unclear face, and an unrecognized face
    det_alice = FaceDetectionResult(ok=True, message="ok", face_count=1, quality_score=0.9, embedding=vec_a, bbox=(10, 10, 80, 80))
    det_bob = FaceDetectionResult(ok=True, message="ok", face_count=1, quality_score=0.9, embedding=vec_b, bbox=(120, 10, 80, 80))
    det_blurry = FaceDetectionResult(ok=False, message="Image is too blurry.", face_count=1, quality_score=0.1, bbox=(230, 10, 80, 80))
    det_unknown = FaceDetectionResult(ok=True, message="ok", face_count=1, quality_score=0.85, embedding=vec_unknown, bbox=(340, 10, 80, 80))

    today_iso = date.today().isoformat()
    with patch.object(
        face_service,
        "detect_multiple_faces",
        return_value=(True, "Detected 4 face(s).", [det_alice, det_bob, det_blurry, det_unknown]),
    ):
        res_multi = client.post(
            "/attendance/api/recognize",
            json={
                "frame": _dummy_jpeg_data_url(),
                "class_id": cls_id,
                "section_id": sec_id,
                "date": today_iso,
                "multi_face": True,
            },
        )
        assert res_multi.status_code == 200
        payload = res_multi.get_json()
        assert payload["ok"] is True
        assert payload["multi_face"] is True
        assert payload["face_count"] == 4
        assert payload["marked_count"] == 2
        assert payload["already_marked_count"] == 0
        assert payload["unrecognized_count"] == 2
        assert payload["results"][0]["status"] == "marked"
        assert payload["results"][0]["student_id"] == "SRRL-301"
        assert payload["results"][1]["status"] == "marked"
        assert payload["results"][1]["student_id"] == "SRRL-302"
        assert payload["results"][2]["status"] == "low_quality"
        assert payload["results"][3]["status"] == "unrecognized"

        # Rescanning the same faces prevents duplicate attendance entries
        res_repeat = client.post(
            "/attendance/api/recognize",
            json={
                "frame": _dummy_jpeg_data_url(),
                "class_id": cls_id,
                "section_id": sec_id,
                "date": today_iso,
                "multi_face": True,
            },
        )
        repeat_payload = res_repeat.get_json()
        assert repeat_payload["ok"] is True
        assert repeat_payload["marked_count"] == 0
        assert repeat_payload["already_marked_count"] == 2
        assert repeat_payload["status"] == "already_marked"

    # Verify same-frame conflict prevention and needs_verification handling
    vec_charlie_uncertain = np.zeros(128, dtype=np.float32)
    vec_charlie_uncertain[2] = 0.64
    vec_charlie_uncertain[4] = float(np.sqrt(1.0 - 0.64 ** 2))
    det_alice_dup = FaceDetectionResult(ok=True, message="ok", face_count=1, quality_score=0.9, embedding=vec_a, bbox=(220, 10, 80, 80))
    det_charlie_review = FaceDetectionResult(ok=True, message="ok", face_count=1, quality_score=0.88, embedding=vec_charlie_uncertain, bbox=(330, 10, 80, 80))

    with patch.object(
        face_service,
        "detect_multiple_faces",
        return_value=(True, "Detected 3 face(s).", [det_alice, det_alice_dup, det_charlie_review]),
    ):
        res_conflict = client.post(
            "/attendance/api/recognize",
            json={
                "frame": _dummy_jpeg_data_url(),
                "class_id": cls_id,
                "section_id": sec_id,
                "date": today_iso,
                "multi_face": True,
            },
        )
        conflict_payload = res_conflict.get_json()
        assert conflict_payload["face_count"] == 3
        assert conflict_payload["already_marked_count"] == 1
        assert conflict_payload["needs_verification_count"] == 1
        assert conflict_payload["unrecognized_count"] == 1
        assert conflict_payload["results"][1]["status"] == "unrecognized"
        assert conflict_payload["results"][2]["status"] == "needs_verification"
        assert conflict_payload["results"][2]["student_id"] == "SRRL-303"

    with app.app_context():
        assert Attendance.query.filter_by(student_pk=st_pks[0]).count() == 1
        assert Attendance.query.filter_by(student_pk=st_pks[1]).count() == 1
        assert Attendance.query.filter_by(student_pk=st_pks[2]).count() == 0


def test_class_wise_attendance_reports_and_csv_export(client, app):
    from app.services.attendance_service import mark_student_attendance

    with app.app_context():
        _create_admin()
        sess, cls10, sec10a = _create_structure()
        sec10b = Section(name="B", class_id=cls10.id, room_number="302")
        cls8 = SchoolClass(name="Grade 8", numeric_level=8, academic_session_id=sess.id)
        db.session.add_all([sec10b, cls8])
        db.session.flush()
        sec8a = Section(name="A", class_id=cls8.id, room_number="201")
        db.session.add(sec8a)
        db.session.flush()

        s10b = Student(
            student_id="SRRL-401",
            full_name="Zara Khadka",
            class_id=cls10.id,
            section_id=sec10b.id,
            academic_session_id=sess.id,
            roll_number=2,
        )
        s10a = Student(
            student_id="SRRL-402",
            full_name="Aarav Basnet",
            class_id=cls10.id,
            section_id=sec10a.id,
            academic_session_id=sess.id,
            roll_number=1,
        )
        s8a = Student(
            student_id="SRRL-403",
            full_name="Bina Magar",
            class_id=cls8.id,
            section_id=sec8a.id,
            academic_session_id=sess.id,
            roll_number=1,
        )
        db.session.add_all([s10b, s10a, s8a])
        db.session.commit()

        today = date.today()
        # Mark out of class order (Grade 10B -> Grade 10A -> Grade 8A)
        mark_student_attendance(s10b, today, "admin", "School Principal", "manual_entry", explicit_status="Present")
        mark_student_attendance(s10a, today, "admin", "School Principal", "manual_entry", explicit_status="Late")
        mark_student_attendance(s8a, today, "admin", "School Principal", "manual_entry", explicit_status="Present")

        cls8_id, cls10_id = cls8.id, cls10.id

    _login(client, "admin", "admin", "Password@123")

    # Reports page displays class-wise overview and grouped class tables in numeric_level order
    rep_res = client.get("/attendance/reports")
    assert rep_res.status_code == 200
    html = rep_res.data.decode("utf-8")
    assert "Class-Wise Attendance Overview" in html
    assert f'id="class-group-{cls8_id}"' in html
    assert f'id="class-group-{cls10_id}"' in html
    assert html.index(f'id="class-group-{cls8_id}"') < html.index(f'id="class-group-{cls10_id}"')

    # Full CSV export is arranged class-wise: Grade 8 (A) -> Grade 10 (A) -> Grade 10 (B)
    csv_all = client.get("/attendance/reports/export")
    assert csv_all.status_code == 200
    rows_all = list(csv.reader(io.StringIO(csv_all.data.decode("utf-8-sig"))))
    assert rows_all[0] == [
        "Student ID",
        "Student Name",
        "Class",
        "Section",
        "Date",
        "Check-in Time",
        "Attendance Status",
    ]
    assert [r[0] for r in rows_all[1:]] == ["SRRL-403", "SRRL-402", "SRRL-401"]
    assert [r[2] for r in rows_all[1:]] == ["Grade 8", "Grade 10", "Grade 10"]

    # Class-filtered CSV export exports only Grade 8 with class name in filename
    csv_cls8 = client.get(f"/attendance/reports/export?class_id={cls8_id}")
    assert csv_cls8.status_code == 200
    assert "Grade_8" in csv_cls8.headers.get("Content-Disposition", "")
    rows_cls8 = list(csv.reader(io.StringIO(csv_cls8.data.decode("utf-8-sig"))))
    assert len(rows_cls8) == 2
    assert rows_cls8[1][0] == "SRRL-403"
    assert rows_cls8[1][2] == "Grade 8"


def test_nursery_to_grade12_dynamic_dashboard_sessions_and_themes(client, app):
    from app.models import AttendanceSession
    from app.services.attendance_service import mark_student_attendance
    from app.services.migration_service import run_safe_migrations

    with app.app_context():
        _create_admin()
        sess, cls10, sec10a = _create_structure()

        # Two teachers assigned to different sections for strict RBAC scoping tests
        t_a = Teacher(
            employee_id="TCH-201",
            username="teacher_a",
            full_name="Teacher Alpha",
            email="ta@srrlss.edu.np",
            can_register_students=False,
            is_active=True,
        )
        t_a.set_password("TeacherPass1!")
        db.session.add(t_a)
        db.session.flush()
        sec10a.class_teacher_id = t_a.id
        db.session.commit()
        sess_id = sess.id
        cls10_id = cls10.id
        sec10a_id = sec10a.id

    # Admin provisions Nursery to Grade 12 without duplicating existing Grade 10
    _login(client, "admin", "admin", "Password@123")
    prov_res = client.post(
        "/admin/academics/provision-classes",
        data={"academic_session_id": sess_id},
        follow_redirects=True,
    )
    assert prov_res.status_code == 200
    assert b"Nursery to Grade 12 synced" in prov_res.data

    with app.app_context():
        all_classes = (
            SchoolClass.query.filter_by(academic_session_id=sess_id)
            .order_by(SchoolClass.numeric_level.asc())
            .all()
        )
        names = [c.name for c in all_classes]
        assert names[0] == "Nursery"
        assert names[1] == "LKG"
        assert names[2] == "UKG"
        assert names[3] == "Grade 1"
        assert names[-1] == "Grade 12"
        assert len(names) == 15

        nursery = next(c for c in all_classes if c.name == "Nursery")
        nursery_sec = Section.query.filter_by(class_id=nursery.id).first()
        assert nursery_sec is not None

        st_10 = Student(
            student_id="SRRL-501",
            full_name="Kiran Rai",
            class_id=cls10_id,
            section_id=sec10a_id,
            academic_session_id=sess_id,
            roll_number=1,
        )
        st_nur = Student(
            student_id="SRRL-502",
            full_name="Sana Lama",
            class_id=nursery.id,
            section_id=nursery_sec.id,
            academic_session_id=sess_id,
            roll_number=1,
        )
        db.session.add_all([st_10, st_nur])
        db.session.commit()

        today = date.today()
        mark_student_attendance(st_10, today, "admin", "School Principal", "face_auto", explicit_status="Present")
        mark_student_attendance(st_nur, today, "admin", "School Principal", "manual_entry", explicit_status="Late")
        nursery_id = nursery.id
        nursery_sec_id = nursery_sec.id

    # Dynamic filter APIs return expected dependent classes, sections, and sessions
    cls_api = client.get(f"/attendance/api/filters/classes?academic_session_id={sess_id}")
    assert cls_api.status_code == 200
    assert len(cls_api.get_json()["classes"]) == 15

    sec_api = client.get(f"/attendance/api/filters/sections?class_id={nursery_id}")
    assert sec_api.status_code == 200
    secs = sec_api.get_json()["sections"]
    assert len(secs) == 3
    assert [s["name"] for s in secs] == ["A", "B", "C"]

    att_sess_api = client.get(
        f"/attendance/api/filters/attendance-sessions?academic_session_id={sess_id}&class_id={cls10_id}&date={date.today().isoformat()}"
    )
    assert att_sess_api.status_code == 200
    assert len(att_sess_api.get_json()["sessions"]) == 1

    # Dynamic dashboard API filters cleanly
    dash_all = client.get(f"/dashboard/api/data?academic_session_id={sess_id}&date={date.today().isoformat()}")
    assert dash_all.status_code == 200
    d_json = dash_all.get_json()
    assert d_json["kpis"]["total_students"] == 2
    assert d_json["kpis"]["total_present"] == 1
    assert d_json["kpis"]["total_late"] == 1
    assert d_json["kpis"]["active_sessions"] == 2

    dash_nur = client.get(
        f"/dashboard/api/data?academic_session_id={sess_id}&class_id={nursery_id}&verification_method=manual&date={date.today().isoformat()}"
    )
    assert dash_nur.status_code == 200
    dn_json = dash_nur.get_json()
    assert dn_json["kpis"]["total_students"] == 1
    assert dn_json["kpis"]["total_late"] == 1
    assert dn_json["records"][0]["student_id"] == "SRRL-502"

    # Session management: open new session for Grade 1, prevent duplicate, view details
    with app.app_context():
        g1 = SchoolClass.query.filter_by(academic_session_id=sess_id, name="Grade 1").first()
        g1_sec = Section.query.filter_by(class_id=g1.id).first()
        g1_id, g1_sec_id = g1.id, g1_sec.id

    open_res = client.post(
        "/attendance/sessions/open",
        data={"class_id": g1_id, "section_id": g1_sec_id, "date": date.today().isoformat(), "late_cutoff_time": "09:15"},
        follow_redirects=True,
    )
    assert open_res.status_code == 200
    assert b"Opened session" in open_res.data

    dup_open = client.post(
        "/attendance/sessions/open",
        data={"class_id": g1_id, "section_id": g1_sec_id, "date": date.today().isoformat()},
        follow_redirects=True,
    )
    assert b"already exists" in dup_open.data

    with app.app_context():
        g1_att_sess = AttendanceSession.query.filter_by(class_id=g1_id, section_id=g1_sec_id).first()
        assert g1_att_sess is not None
        g1_att_sess_id = g1_att_sess.id

    # New pages render 200 OK with school name
    for path in (
        "/attendance/sessions",
        f"/attendance/sessions/{g1_att_sess_id}",
        "/attendance/classes",
        f"/attendance/classes/{nursery_id}",
    ):
        r = client.get(path)
        assert r.status_code == 200
        assert b"Shree Ratna Rajya Laxmi Secondary School" in r.data

    # Theme persistence & per-user independence
    bad_theme = client.post("/auth/theme", json={"theme": "neon"})
    assert bad_theme.status_code == 400

    set_dark = client.post("/auth/theme", json={"theme": "dark"})
    assert set_dark.status_code == 200
    assert set_dark.get_json()["theme"] == "dark"

    # Logout and re-login as admin -> dark preference restored from DB
    client.post("/auth/logout")
    _login(client, "admin", "admin", "Password@123")
    dash_html = client.get("/dashboard/").data.decode("utf-8")
    assert 'serverPref: "dark"' in dash_html or '"dark"' in dash_html
    with app.app_context():
        adm = Admin.query.filter_by(username="admin").first()
        assert adm.theme_preference == "dark"

    # Logout and login as Teacher Alpha (scoped strictly to Grade 10-A, default system theme)
    client.post("/auth/logout")
    _login(client, "teacher", "teacher_a", "TeacherPass1!")
    t_dash_html = client.get("/dashboard/").data.decode("utf-8")
    assert "system" in t_dash_html

    # Scoped teacher can access Grade 10-A, but gets 403 on Nursery
    assert client.get(f"/attendance/api/roster?class_id={cls10_id}&section_id={sec10a_id}").status_code == 200
    assert client.get(f"/attendance/api/roster?class_id={nursery_id}&section_id={nursery_sec_id}").status_code == 403
    assert client.get(f"/dashboard/api/data?class_id={nursery_id}").status_code == 403
    assert client.get(f"/attendance/classes/{nursery_id}").status_code == 403
    assert client.get(f"/attendance/sessions/{g1_att_sess_id}").status_code == 403

    # Safe migration helper is idempotent and non-destructive
    with app.app_context():
        mig_summary = run_safe_migrations(create_backup=False, backfill_sessions=True)
        assert mig_summary["columns_added"] == []
        assert Student.query.count() == 2


def test_student_directory_profile_calendar_corrections_and_daily_session_view(client, app):
    from datetime import timedelta
    from app.models import AttendanceSession
    from app.services.attendance_service import mark_student_attendance
    from app.services.seed_service import ensure_standard_classes

    with app.app_context():
        _create_admin()
        sess, cls10, sec10a = _create_structure()
        ensure_standard_classes(sess.id, default_sections=("A",))

        nursery = SchoolClass.query.filter_by(academic_session_id=sess.id, name="Nursery").first()
        nursery_sec = Section.query.filter_by(class_id=nursery.id).first()

        # Assign teacher_a strictly to Grade 10 Section A
        t_a = Teacher(
            employee_id="TCH-301",
            username="teacher_sec10a",
            full_name="Section 10A Teacher",
            email="t10a@srrlss.edu.np",
            can_register_students=False,
            is_active=True,
        )
        t_a.set_password("TeacherPass1!")
        db.session.add(t_a)
        db.session.flush()
        sec10a.class_teacher_id = t_a.id

        # Same roll number test/ordering by roll then name across Grade 10 & Nursery
        st_10_2 = Student(
            student_id="SRRL-602",
            full_name="Zebra Lama",
            class_id=cls10.id,
            section_id=sec10a.id,
            academic_session_id=sess.id,
            roll_number=2,
            biometric_consent=True,
        )
        st_10_1 = Student(
            student_id="SRRL-601",
            full_name="Aarav Thapa",
            class_id=cls10.id,
            section_id=sec10a.id,
            academic_session_id=sess.id,
            roll_number=1,
            biometric_consent=True,
        )
        st_nur_1 = Student(
            student_id="SRRL-603",
            full_name="Baby Gurung",
            class_id=nursery.id,
            section_id=nursery_sec.id,
            academic_session_id=sess.id,
            roll_number=1,
        )
        db.session.add_all([st_10_2, st_10_1, st_nur_1])
        db.session.commit()

        today = date.today()
        yesterday = today - timedelta(days=1)

        # Record attendance on two different dates
        mark_student_attendance(st_10_1, today, "admin", "School Principal", "face_auto", explicit_status="Late")
        mark_student_attendance(st_10_2, today, "admin", "School Principal", "face_auto", explicit_status="Present")
        mark_student_attendance(st_10_1, yesterday, "admin", "School Principal", "manual_entry", explicit_status="Absent")

        st1_pk = st_10_1.id
        st3_pk = st_nur_1.id
        cls10_id = cls10.id
        sess_obj = AttendanceSession.query.filter_by(
            session_date=today, class_id=cls10.id, section_id=sec10a.id
        ).first()
        assert sess_obj is not None
        today_sess_id = sess_obj.id

    _login(client, "admin", "admin", "Password@123")

    # 1. Student Directory groups Nursery before Grade 10, then sorts by roll number
    dir_res = client.get("/students/")
    assert dir_res.status_code == 200
    dir_html = dir_res.data.decode("utf-8")
    assert dir_html.index("SRRL-603") < dir_html.index("SRRL-601") < dir_html.index("SRRL-602")

    # 2. Student Profile & Calendar API return real historical data
    prof_res = client.get(f"/students/{st1_pk}")
    assert prof_res.status_code == 200
    assert b"Aarav Thapa" in prof_res.data
    assert b"Monthly Attendance Calendar" in prof_res.data

    cal_res = client.get(f"/students/{st1_pk}/calendar?year={today.year}&month={today.month}")
    assert cal_res.status_code == 200
    cal_json = cal_res.get_json()
    assert cal_json["ok"] is True
    assert cal_json["summary"]["total"] >= 1

    # 3. Teacher-controlled attendance correction updates status, check-in time, and logs audit detail
    corr_res = client.post(
        "/attendance/api/manual",
        json={
            "student_pk": st1_pk,
            "date": today.isoformat(),
            "status": "Present",
            "check_in_time": "08:50:00",
            "remarks": "Camera missed entry; verified on time",
            "verification_method": "manual_corrected",
            "allow_update": True,
        },
    )
    assert corr_res.status_code == 200
    c_json = corr_res.get_json()
    assert c_json["ok"] is True
    assert c_json["attendance_status"] == "Present"
    assert c_json["check_in_time"] == "08:50:00"
    assert c_json["verification_method"] == "manual_corrected"

    # Also test Excused status support & no duplicates created
    exc_res = client.post(
        "/attendance/api/manual",
        json={
            "student_pk": st1_pk,
            "date": yesterday.isoformat(),
            "status": "Excused",
            "remarks": "Approved medical leave",
            "verification_method": "manual_corrected",
            "allow_update": True,
        },
    )
    assert exc_res.status_code == 200
    assert exc_res.get_json()["attendance_status"] == "Excused"

    with app.app_context():
        assert Attendance.query.filter_by(student_pk=st1_pk, attendance_date=today).count() == 1
        assert Attendance.query.filter_by(student_pk=st1_pk, attendance_date=yesterday).count() == 1
        audit_entry = (
            AuditLog.query.filter_by(action="ATTENDANCE_MANUAL_CORRECTION")
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert audit_entry is not None
        assert "Approved medical leave" in audit_entry.details

    # 4. Daily Attendance Session View shows ONE date at a time & sorts by roll number
    ses_today = client.get(f"/attendance/sessions?date={today.isoformat()}&class_id={cls10_id}")
    assert ses_today.status_code == 200
    ses_html = ses_today.data.decode("utf-8")
    assert f"Daily Attendance View &mdash; {today.isoformat()}" in ses_html
    assert ses_html.index("SRRL-601") < ses_html.index("SRRL-602")

    ses_detail = client.get(f"/attendance/sessions/{today_sess_id}")
    assert ses_detail.status_code == 200
    assert b"Manually Corrected" in ses_detail.data

    # 5. Scoped teacher RBAC on student profile, calendar, and corrections
    client.post("/auth/logout")
    _login(client, "teacher", "teacher_sec10a", "TeacherPass1!")
    assert client.get(f"/students/{st1_pk}").status_code == 200
    assert client.get(f"/students/{st3_pk}").status_code == 403
    assert client.get(f"/students/{st3_pk}/calendar").status_code == 403
    unauth_corr = client.post(
        "/attendance/api/manual",
        json={"student_pk": st3_pk, "date": today.isoformat(), "status": "Present"},
    )
    assert unauth_corr.status_code == 403


def test_template_progress_bars_and_json_data_attributes(client, app):
    import html as html_lib
    import json
    import re
    from app.services.attendance_service import open_daily_session

    with app.app_context():
        _create_admin()
        sess, cls10, sec10a = _create_structure()
        empty_cls = SchoolClass(name="Grade 1", numeric_level=1, academic_session_id=sess.id)
        db.session.add(empty_cls)
        db.session.flush()
        empty_sec = Section(name="A", class_id=empty_cls.id, room_number="101")
        db.session.add(empty_sec)
        db.session.commit()

        _, _, empty_att_sess = open_daily_session(
            date.today(), empty_cls.id, empty_sec.id, "admin", "School Principal"
        )
        empty_sess_id = empty_att_sess.id
        cls10_id, sec10a_id = cls10.id, sec10a.id
        sess_id = sess.id

    _login(client, "admin", "admin", "Password@123")

    # Empty dashboard state still produces valid JSON in data-initial attribute
    dash_html = client.get("/dashboard/").data.decode("utf-8")
    m_dash = re.search(r'id="dashInitialData"[^>]*data-initial="([^"]*)"', dash_html)
    assert m_dash is not None
    parsed_dash = json.loads(html_lib.unescape(m_dash.group(1)))
    assert parsed_dash["kpis"]["total_students"] == 0
    assert parsed_dash["records"] == []

    # Empty session (0 students) renders valid data-progress-width="0.0" without inline Jinja CSS
    empty_ses_html = client.get(f"/attendance/sessions/{empty_sess_id}").data.decode("utf-8")
    assert 'data-progress-width="0.0"' in empty_ses_html
    assert 'style="width: {{' not in empty_ses_html

    # Populated session (1 of 2 students marked -> 50.0%) renders valid data-progress-width="50.0"
    with app.app_context():
        st1 = Student(
            student_id="SRRL-701",
            full_name="Test One",
            class_id=cls10_id,
            section_id=sec10a_id,
            academic_session_id=sess_id,
            roll_number=1,
        )
        st2 = Student(
            student_id="SRRL-702",
            full_name="Test Two",
            class_id=cls10_id,
            section_id=sec10a_id,
            academic_session_id=sess_id,
            roll_number=2,
        )
        db.session.add_all([st1, st2])
        db.session.commit()
        st1_pk = st1.id

    client.post(
        "/attendance/api/manual",
        json={"student_pk": st1_pk, "date": date.today().isoformat(), "status": "Present"},
    )
    from app.models import AttendanceSession
    with app.app_context():
        pop_sess = AttendanceSession.query.filter_by(class_id=cls10_id, section_id=sec10a_id).first()
        pop_sess_id = pop_sess.id

    pop_ses_html = client.get(f"/attendance/sessions/{pop_sess_id}").data.decode("utf-8")
    assert 'data-progress-width="50.0"' in pop_ses_html

    # Student profile and class overview pages render valid JSON data attributes
    prof_html = client.get(f"/students/{st1_pk}").data.decode("utf-8")
    m_prof = re.search(r'id="studentProfileConfig"[^>]*data-calendar="([^"]*)"', prof_html)
    assert m_prof is not None
    parsed_cal = json.loads(html_lib.unescape(m_prof.group(1)))
    assert "weeks" in parsed_cal

    cls_html = client.get("/attendance/classes").data.decode("utf-8")
    m_cls = re.search(r'id="classesOverviewConfig"[^>]*data-chart="([^"]*)"', cls_html)
    assert m_cls is not None
    parsed_chart = json.loads(html_lib.unescape(m_cls.group(1)))
    assert "labels" in parsed_chart


def test_vercel_serverless_config_validation_and_storage(client, app, tmp_path):
    import json as json_lib
    from cryptography.fernet import Fernet
    from config import Config, _build_engine_options, normalize_database_url

    # 1) Database URL normalization and MySQL pooling options
    assert normalize_database_url("mysql://u:p@host:3306/db") == "mysql+pymysql://u:p@host:3306/db?charset=utf8mb4"
    mysql_opts = _build_engine_options("mysql+pymysql://u:p@host:3306/db")
    assert mysql_opts["pool_pre_ping"] is True
    assert mysql_opts["connect_args"]["connect_timeout"] == 10

    # 2) Production/Vercel validation rejects missing DB, SQLite, weak secret, missing bio key
    class BaseProdCheck(Config):
        TESTING = False
        IS_VERCEL = True
        IS_PRODUCTION = True
        INSTANCE_DIR = str(tmp_path / "vercel_tmp_inst")
        UPLOAD_FOLDER = str(tmp_path / "vercel_tmp_uploads")

    class MissingDbProd(BaseProdCheck):
        SQLALCHEMY_DATABASE_URI = ""

    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        create_app(MissingDbProd)

    class SqliteProd(BaseProdCheck):
        SQLALCHEMY_DATABASE_URI = "sqlite:///bad.db"

    with pytest.raises(RuntimeError, match="SQLite"):
        create_app(SqliteProd)

    class WeakSecretProd(BaseProdCheck):
        SQLALCHEMY_DATABASE_URI = "mysql+pymysql://u:p@db.example.com:3306/att"
        SECRET_KEY = "dev-only-change-in-production-srrlss-key"
        BIOMETRIC_ENCRYPTION_KEY = Fernet.generate_key().decode("utf-8")

    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app(WeakSecretProd)

    class MissingBioProd(BaseProdCheck):
        SQLALCHEMY_DATABASE_URI = "mysql+pymysql://u:p@db.example.com:3306/att"
        SECRET_KEY = "strong-prod-secret-value"
        BIOMETRIC_ENCRYPTION_KEY = ""

    with pytest.raises(RuntimeError, match="BIOMETRIC_ENCRYPTION_KEY"):
        create_app(MissingBioProd)

    class ValidProd(BaseProdCheck):
        SQLALCHEMY_DATABASE_URI = "mysql+pymysql://u:p@db.example.com:3306/att"
        SQLALCHEMY_ENGINE_OPTIONS = _build_engine_options("mysql+pymysql://u:p@db.example.com:3306/att")
        SECRET_KEY = "strong-prod-secret-value"
        BIOMETRIC_ENCRYPTION_KEY = Fernet.generate_key().decode("utf-8")

    prod_app = create_app(ValidProd)
    assert prod_app.config["IS_VERCEL"] is True
    assert not (tmp_path / "vercel_tmp_inst").exists()
    assert not (tmp_path / "vercel_tmp_uploads").exists()

    # 3) Local photo upload, auth protection, edit replacement, and deletion
    img_bytes_io = io.BytesIO()
    cv2_img = np.full((120, 120, 3), 200, dtype=np.uint8)
    ok_enc, buf_enc = cv2.imencode(".png", cv2_img)
    assert ok_enc
    img_bytes_io.write(buf_enc.tobytes())
    img_bytes_io.seek(0)

    app.config["UPLOAD_FOLDER"] = str(tmp_path / "local_photos")
    with app.app_context():
        _create_admin()
        sess, cls, sec = _create_structure()
        t_other = Teacher(
            employee_id="TCH-999",
            username="teacher_scoped",
            full_name="Other Section Teacher",
            email="other@srrlss.edu.np",
            can_register_students=False,
            is_active=True,
        )
        t_other.set_password("TeacherPass1!")
        cls_other = SchoolClass(name="Grade 7", numeric_level=7, academic_session_id=sess.id)
        db.session.add_all([t_other, cls_other])
        db.session.flush()
        sec_other = Section(name="A", class_id=cls_other.id)
        db.session.add(sec_other)
        db.session.flush()
        sec_other.class_teacher_id = t_other.id
        db.session.commit()
        cls_id, sec_id = cls.id, sec.id

    _login(client, "admin", "admin", "Password@123")
    reg_photo_res = client.post(
        "/students/register",
        data={
            "student_id": "SRRL-801",
            "full_name": "Photo Student",
            "class_id": cls_id,
            "section_id": sec_id,
            "roll_number": "1",
            "registration_date": date.today().isoformat(),
            "photo": (img_bytes_io, "student.png"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert reg_photo_res.status_code == 200
    assert b"Photo Student" in reg_photo_res.data

    with app.app_context():
        st = Student.query.filter_by(student_id="SRRL-801").first()
        assert st is not None and st.photo_filename is not None
        st_pk = st.id
        saved_file = tmp_path / "local_photos" / st.photo_filename
        assert saved_file.is_file()

    # Authorized admin retrieves photo -> 200
    assert client.get(f"/students/{st_pk}/photo").status_code == 200

    # Scoped teacher outside student's class gets 403
    client.post("/auth/logout")
    _login(client, "teacher", "teacher_scoped", "TeacherPass1!")
    assert client.get(f"/students/{st_pk}/photo").status_code == 403
    client.post("/auth/logout")

    # Anonymous user redirected
    assert client.get(f"/students/{st_pk}/photo").status_code == 302

    # 4) Serverless storage: missing BLOB_READ_WRITE_TOKEN fails clearly; configured token uses Blob API
    _login(client, "admin", "admin", "Password@123")
    app.config["IS_VERCEL"] = True
    app.config["BLOB_READ_WRITE_TOKEN"] = ""

    img_bytes_io2 = io.BytesIO(buf_enc.tobytes())
    no_blob_res = client.post(
        "/students/register",
        data={
            "student_id": "SRRL-802",
            "full_name": "Serverless NoBlob",
            "class_id": cls_id,
            "section_id": sec_id,
            "roll_number": "2",
            "registration_date": date.today().isoformat(),
            "photo": (img_bytes_io2, "student2.png"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert b"BLOB_READ_WRITE_TOKEN" in no_blob_res.data

    # Mocked Vercel Blob upload, read, and delete
    app.config["BLOB_READ_WRITE_TOKEN"] = "vercel_blob_rw_test_token"

    class _FakeResp:
        def __init__(self, payload_bytes: bytes, content_type: str = "application/json"):
            self._bytes = payload_bytes
            self.headers = {"Content-Type": content_type}

        def read(self):
            return self._bytes

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    fake_blob_url = "https://store.public.blob.vercel-storage.com/student-photos/test.jpg"

    def _fake_urlopen(req, timeout=12):
        if req.full_url.startswith("https://blob.vercel-storage.com/student-photos/"):
            return _FakeResp(json_lib.dumps({"url": fake_blob_url}).encode("utf-8"))
        if req.full_url == fake_blob_url:
            return _FakeResp(b"fake-jpeg-bytes", content_type="image/jpeg")
        if req.full_url == "https://blob.vercel-storage.com/delete":
            return _FakeResp(b"{}")
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    img_bytes_io3 = io.BytesIO(buf_enc.tobytes())
    with patch("app.services.storage_service.urllib.request.urlopen", side_effect=_fake_urlopen):
        blob_res = client.post(
            "/students/register",
            data={
                "student_id": "SRRL-803",
                "full_name": "Blob Student",
                "class_id": cls_id,
                "section_id": sec_id,
                "roll_number": "3",
                "registration_date": date.today().isoformat(),
                "photo": (img_bytes_io3, "blob.png"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert blob_res.status_code == 200
        with app.app_context():
            st_blob = Student.query.filter_by(student_id="SRRL-803").first()
            assert st_blob is not None
            assert st_blob.photo_filename == f"blob:{fake_blob_url}"
            st_blob_pk = st_blob.id

        photo_proxy = client.get(f"/students/{st_blob_pk}/photo")
        assert photo_proxy.status_code == 200
        assert photo_proxy.data == b"fake-jpeg-bytes"

        del_res = client.post(f"/students/{st_blob_pk}/delete", follow_redirects=True)
        assert del_res.status_code == 200
