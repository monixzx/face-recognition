# Smart Face Recognition Attendance System

**School:** Shree Ratna Rajya Laxmi Secondary School  
**Application:** Smart Face Recognition Attendance System

A secure, modular, responsive web-based Student Attendance Management System built with Python (Flask), Bootstrap 5, Chart.js, Pandas, SQLAlchemy (SQLite / MySQL), Cryptography (Fernet), and OpenCV.

---

## Key Features

- **Role-Based Access Control (RBAC)**
  - **Administrator:** Manage teacher accounts (create, edit, activate/deactivate, grant student-registration permission), manage academic sessions, classes, and sections, manage students, update/remove face templates, view dashboards, inspect security audit logs, and export CSV reports.
  - **Teacher:** Register students (when authorized by an Administrator), register consented student face templates, run live webcam attendance, manually mark/correct attendance, close daily attendance sessions, filter attendance reports, and export CSVs.
  - **Students:** Strictly denied access to the attendance management dashboard and other students' records.
- **Privacy-First Biometric Face Registration & Live Attendance**
  - Verifies school authorization and informed student/guardian consent before enrollment.
  - Supports an **Alternative Manual Attendance Only** opt-out for students who do not consent or cannot use facial recognition.
  - Validates that every capture contains **one** clear frontal face (rejecting 0 faces, multiple faces, overly dark, or blurry frames).
  - Extracts a mathematical OpenCV biometric feature vector (spatial LBP + HOG + normalized appearance descriptor), hashes it with SHA-256, and encrypts it at rest with Fernet (`cryptography`). Raw webcam capture frames are discarded immediately.
  - Enforces dual confidence thresholds (`FACE_CONFIDENCE_AUTO_THRESHOLD` and `FACE_CONFIDENCE_REVIEW_THRESHOLD`) with a **Manual Verification Modal** for uncertain matches.
  - Prevents duplicate attendance entries (1 record per student per daily session) and never auto-marks unmarked students as **Absent** until an authorized teacher/admin closes the attendance session.
- **Analytics Dashboard & CSV Documentation**
  - KPI summary cards (Total Students, Total Teachers, Present/Absent/Late Today, Overall Attendance Rate).
  - Interactive Chart.js visualizations (Daily breakdown, Weekly trend, Monthly attendance rate, Class-wise table).
  - Multi-filter Attendance Reports & Pandas/CSV export (`Student ID, Student Name, Class, Section, Date, Check-in Time, Attendance Status`).

---

## Project Structure

```text
├── app/
│   ├── __init__.py              # Application factory, security headers, CLI commands
│   ├── extensions.py            # SQLAlchemy, Flask-Login, CSRFProtect singletons
│   ├── models.py                # Admin, Teacher, Student, Classes, Sections, FaceTemplates, Attendance, AcademicSessions, AuditLog
│   ├── security.py              # Fernet field/biometric encryption, RBAC decorators, audit logger
│   ├── routes/
│   │   ├── main.py              # Public homepage & biometric privacy policy
│   │   ├── auth.py              # Staff login, logout, first-time admin setup
│   │   ├── dashboard.py         # KPI & Chart.js dashboard
│   │   ├── admin.py             # Teacher accounts, classes/sections/sessions, audit logs
│   │   ├── students.py          # Student registration, edit, protected photo serving
│   │   ├── face.py              # Webcam face enrollment & admin removal
│   │   └── attendance.py        # Live attendance, manual correction, session close, reports & CSV export
│   ├── services/
│   │   ├── face_service.py      # OpenCV Haar detection & encrypted template matching
│   │   ├── attendance_service.py# Daily session & attendance business rules + analytics
│   │   ├── export_service.py    # Pandas/CSV sanitization & export
│   │   └── seed_service.py      # Demonstration data seeder
│   ├── static/
│   │   ├── css/style.css        # Clean blue-and-white responsive theme
│   │   ├── img/school-logo.svg  # School crest SVG
│   │   └── js/                  # App utilities, face registration, live attendance
│   └── templates/               # Modular Jinja2 Bootstrap 5 templates
├── tests/
│   └── test_app.py              # Automated pytest suite
├── config.py                    # SQLite/MySQL & security configuration
├── requirements.txt
├── .env.example
└── run.py
```

---

## Setup & Usage Guide

### 1. Installing Python Dependencies

Create and activate a virtual environment (Python 3.10–3.13), then install dependencies:

```bash
python -m venv venv
# Windows PowerShell:
.\venv\Scripts\Activate.ps1
# Linux / macOS:
source venv/bin/activate

pip install -r requirements.txt
```

Copy `.env.example` to `.env` and configure strong random keys for `SECRET_KEY` and `BIOMETRIC_ENCRYPTION_KEY`:

```bash
python -c "from cryptography.fernet import Fernet; import secrets; print('SECRET_KEY=' + secrets.token_hex(32)); print('BIOMETRIC_ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
```

### 2. Creating and Initializing the Database

#### Option A: SQLite (Default for Development)

```bash
flask --app run init-db
```

To populate demonstration data (sample classes, teachers, students, and 10 days of sample attendance):

```bash
flask --app run seed-demo
```

#### Option B: Migrating to MySQL (Production)

1. Create a MySQL database (e.g. `srrlss_attendance`) with `utf8mb4` encoding:
   ```sql
   CREATE DATABASE srrlss_attendance CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
   ```
2. Update `DATABASE_URL` in `.env`:
   ```env
   DATABASE_URL=mysql+pymysql://db_user:db_password@localhost:3306/srrlss_attendance?charset=utf8mb4
   ```
3. Run `flask --app run init-db` to create all tables in MySQL via SQLAlchemy.

### 3. Running the Application Locally

```bash
python run.py
```

Open `http://127.0.0.1:5000` in your browser.
*(Note: Browsers allow `getUserMedia` webcam access on `http://127.0.0.1` / `localhost` or over `https://`.)*

If you initialized with `seed-demo` (or auto-seeded on `python run.py`), demo staff accounts are available:
- **Demo Admin:** username `admin` / password `Admin@1234` *(change immediately for real use)*
- **Demo Authorized Teacher:** username `sita.sharma` / password `Teacher@1234`
- **Demo Standard Teacher:** username `hari.adhikari` / password `Teacher@1234`

### 4. Creating the First Administrator Account

If starting with a clean database (`init-db` without `seed-demo`):
- **Via Web UI:** Visit `http://127.0.0.1:5000/auth/setup-admin` (automatically available when zero admins exist, and locks itself afterward).
- **Via CLI:**
  ```bash
  flask --app run create-admin
  ```

### 5. Registering Teachers and Students

1. Sign in as **Administrator** and open **Classes & Sessions** to verify the active Academic Session, Classes, and Sections.
2. Open **Teachers & Access** to create teacher accounts and check **Authorize to register/edit students** for trusted teachers.
3. Open **Register Student**, enter unique **Student ID**, **Full Name**, **Class**, **Section**, **Roll Number**, optional **Gender**, optional **Gmail Address** and **Phone Number**, optional **Student Photograph**, and record **Biometric Consent** (or select **Alternative Manual Attendance Only**).

### 6. Registering Student Face Templates

1. Open **Face Registration** from the sidebar.
2. Select a student with recorded biometric consent.
3. Click **Start Webcam**, ensure only **one** student is clearly lit and facing the camera, and click **Capture Face Sample** 2–3 times (or use the image upload fallback).
4. Confirm the consent checkbox and click **Generate & Save Encrypted Biometric Template**.
5. Administrators can later update or remove templates from the **Students Directory**.

### 7. Using the Attendance System

1. Open **Live Attendance**.
2. Select **Class**, **Section**, and **Date**.
3. Click **Start Camera** (or upload a snapshot). Recognized students are automatically marked **Present** or **Late** (based on `LATE_ARRIVAL_CUTOFF_TIME`, default `09:15`).
4. Uncertain matches open a **Verify Uncertain Recognition** modal for teacher confirmation.
5. Teachers can use the **P / L / A** buttons in the class roster for manual attendance or corrections at any time.
6. When roll call finishes, click **Close Session** to automatically mark remaining unmarked active students as **Absent**.

### 8. Exporting Attendance Reports

1. Open **Reports & CSV Export** from the sidebar.
2. Filter by **Exact Date**, **Date Range**, **Student ID**, **Student Name**, **Class**, **Section**, and/or **Attendance Status**.
3. Click **Export CSV** to download an UTF-8 CSV file with columns:
   `Student ID, Student Name, Class, Section, Date, Check-in Time, Attendance Status`.

---

## Known Limitations & Operational Notes

- **Face Recognition Engine (OpenCV Haar + LBP/HOG):** To guarantee zero C++ compilation failures across Python 3.13/Windows environments, this project uses OpenCV's bundled Haar Cascade detector paired with an encrypted multi-region LBP + HOG + appearance descriptor rather than `dlib`/`face_recognition`. Accuracy works best with frontal faces and consistent classroom lighting; extreme angles, heavy occlusions, or dim backlighting may trigger manual verification or require manual roll call.
- **Browser Webcam Permissions:** Live webcam capture requires `localhost`/`127.0.0.1` or HTTPS in production deployments. An image-upload fallback is included for environments without a webcam.
- **Data Retention Maintenance:** Expired biometric templates (`DATA_RETENTION_DAYS`, default 1095 days) can be purged via:
  ```bash
  flask --app run purge-expired-templates
  ```

---

## Running Automated Tests

```bash
pytest -v
```

---

## Migrating Local SQLite Data to TiDB Cloud (MySQL-Compatible) & Deploying on Vercel

1. **Create a TiDB Cloud Serverless database** (e.g. `srrlss_attendance` with `utf8mb4` collation).
2. **Run a dry-run check first** (opens `instance/attendance.db` strictly read-only without modifying it):
   ```bash
   python scripts/migrate_sqlite_to_mysql.py --source-sqlite instance/attendance.db --target-url "$TARGET_DATABASE_URL" --dry-run
   ```
3. **Run the full migration** (creates an atomic backup in `instance/backups/`, initializes schema, preserves all IDs/relationships/encrypted values, resets `AUTO_INCREMENT`, and validates row counts, digests, and foreign keys):
   ```bash
   python scripts/migrate_sqlite_to_mysql.py --source-sqlite instance/attendance.db --target-url "$TARGET_DATABASE_URL"
   ```
4. **Configure Vercel Environment Variables** (`DATABASE_URL`, `SECRET_KEY`, `BIOMETRIC_ENCRYPTION_KEY` from your existing `instance/.biometric.key`, `MYSQL_SSL=true`, `SESSION_COOKIE_SECURE=true`, and optionally `BLOB_READ_WRITE_TOKEN` for persistent student photo uploads and `TZ=Asia/Kathmandu`).
5. **Deploy on Vercel** using `[tool.vercel] entrypoint = "run:app"` in `pyproject.toml`.
