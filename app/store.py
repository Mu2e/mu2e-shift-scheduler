# SPDX-FileCopyrightText: 2026 FermiForward Discovery Group, LLC
# SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations
SQLite persistence for named schedules, classifications (taxonomy), saved
assignments, app settings, and shifter contact info.

All SQL for these tables lives in this module (stdlib sqlite3, same pattern as
app/auth.py). The statements use ``?`` placeholders and ``ON CONFLICT`` upserts
that are also valid Postgres syntax, so a future Postgres migration only needs
to replace ``connect()`` and the pragma block.

Concurrency: gunicorn runs multiple workers against this one file, so
connections enable WAL and a busy timeout. That is only safe with a single
replica (the Helm chart deploys one pod with the Recreate strategy); running
multiple replicas requires switching to Postgres.
"""

from __future__ import annotations
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from flask import current_app

from scheduler.blocks import slugify
from scheduler.loader import Shift, _default_points

DEFAULT_CLASSIFICATIONS = [
    "General Shifts",
    "Run Coordinators",
    "Oncall DAQ Experts",
    "Oncall Cryo Experts",
]

SETTING_DEFAULT_SCHEDULE = "default_schedule_id"
SETTING_PREFERENCES_SCHEDULE = "preferences_schedule_id"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS classifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL COLLATE NOCASE UNIQUE,
    slug       TEXT NOT NULL UNIQUE,
    show_tab   INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedules (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL COLLATE NOCASE UNIQUE,
    slug              TEXT NOT NULL UNIQUE,
    classification_id INTEGER REFERENCES classifications(id) ON DELETE SET NULL,
    source            TEXT NOT NULL DEFAULT 'upload',
    csv_filename      TEXT,
    created_by        TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedule_shifts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id  INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    shift_id     TEXT NOT NULL,
    shift_name   TEXT NOT NULL DEFAULT '',
    block_name   TEXT NOT NULL DEFAULT '',
    block_type   TEXT NOT NULL DEFAULT '',
    week         INTEGER,
    block_number INTEGER,
    days         TEXT NOT NULL DEFAULT '',
    date         TEXT NOT NULL,
    date_end     TEXT NOT NULL DEFAULT '',
    start_time   TEXT NOT NULL,
    end_time     TEXT NOT NULL,
    points       REAL,
    UNIQUE (schedule_id, shift_id)
);
CREATE INDEX IF NOT EXISTS idx_shifts_sched_date ON schedule_shifts(schedule_id, date);

CREATE TABLE IF NOT EXISTS assignments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id  INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    shift_id     TEXT NOT NULL,
    person       TEXT NOT NULL DEFAULT '',
    institution  TEXT NOT NULL DEFAULT '',
    is_preferred INTEGER,
    pref_rank    INTEGER,
    points       REAL,
    saved_by     TEXT NOT NULL DEFAULT '',
    saved_at     TEXT NOT NULL,
    UNIQUE (schedule_id, shift_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL COLLATE NOCASE UNIQUE,
    email       TEXT NOT NULL DEFAULT '',
    phone       TEXT NOT NULL DEFAULT '',
    institution TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS email_templates (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL COLLATE NOCASE UNIQUE,
    classification_id INTEGER REFERENCES classifications(id) ON DELETE SET NULL,
    subject           TEXT NOT NULL DEFAULT '',
    body              TEXT NOT NULL DEFAULT '',
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    label        TEXT NOT NULL DEFAULT '',
    prefix       TEXT NOT NULL,
    token_hash   TEXT NOT NULL UNIQUE,
    created_by   TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    last_used_at TEXT,
    revoked_at   TEXT
);
CREATE TABLE IF NOT EXISTS collab_members (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    collab_id               INTEGER NOT NULL UNIQUE,
    member_number           TEXT NOT NULL DEFAULT '',
    display_name            TEXT NOT NULL DEFAULT '',
    name                    TEXT NOT NULL DEFAULT '',
    match_key               TEXT NOT NULL DEFAULT '',
    email                   TEXT NOT NULL DEFAULT '',
    contact_email           TEXT NOT NULL DEFAULT '',
    fnal_username           TEXT NOT NULL DEFAULT '',
    orcid                   TEXT NOT NULL DEFAULT '',
    institution             TEXT NOT NULL DEFAULT '',
    collaboration_position  TEXT NOT NULL DEFAULT '',
    office_phone            TEXT NOT NULL DEFAULT '',
    mobile_phone            TEXT NOT NULL DEFAULT '',
    is_active               INTEGER NOT NULL DEFAULT 1,
    is_collaboration_member INTEGER NOT NULL DEFAULT 0,
    collab_updated_at       TEXT NOT NULL DEFAULT '',
    synced_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_collab_match ON collab_members(match_key);
CREATE INDEX IF NOT EXISTS idx_collab_contact_email ON collab_members(contact_email);

CREATE TABLE IF NOT EXISTS signup_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    action      TEXT NOT NULL,              -- 'signup' | 'release'
    schedule_id INTEGER REFERENCES schedules(id) ON DELETE SET NULL,
    shift_id    TEXT NOT NULL,
    person      TEXT NOT NULL,
    user_email  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_signup_log_at ON signup_log(at);

CREATE TABLE IF NOT EXISTS email_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sent_at     TEXT NOT NULL,
    recipient   TEXT NOT NULL,
    person      TEXT NOT NULL DEFAULT '',
    subject     TEXT NOT NULL DEFAULT '',
    schedule_id INTEGER,
    shift_id    TEXT NOT NULL DEFAULT '',
    sent_by     TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'sent'
);
"""

# Draft reminder templates seeded on first start. Placeholders use Python
# str.format field names; unknown fields render as empty strings.
DEFAULT_EMAIL_TEMPLATES = [
    {
        "name": "General Shifts",
        "subject": "Mu2e shift reminder: {shift_name} on {date}",
        "body": (
            "Dear {name},\n"
            "\n"
            "This is a reminder that you are scheduled for an upcoming Mu2e "
            "control-room shift:\n"
            "\n"
            "    Schedule:  {schedule}\n"
            "    Shift:     {shift_name}\n"
            "    Dates:     {date}{date_end_suffix}\n"
            "    Time:      {start_time}-{end_time}\n"
            "\n"
            "Please arrive in the control room about 15 minutes before your "
            "shift for the handoff, review the current run plan and checklist, "
            "and make sure your control-room account works before your first "
            "shift of the block. If you cannot take this shift, arrange a swap "
            "and notify the run coordinator as soon as possible.\n"
            "\n"
            "The full calendar is available at https://mu2e-shifts.fnal.gov/\n"
            "\n"
            "Thank you for supporting Mu2e operations.\n"
        ),
    },
    {
        "name": "Run Coordinators",
        "subject": "Mu2e run coordinator reminder: week of {date}",
        "body": (
            "Dear {name},\n"
            "\n"
            "This is a reminder that you are the scheduled Mu2e run "
            "coordinator:\n"
            "\n"
            "    Schedule:  {schedule}\n"
            "    Role:      {shift_name}\n"
            "    Dates:     {date}{date_end_suffix}\n"
            "\n"
            "As run coordinator you are expected to chair the daily operations "
            "meeting, review the shift schedule and logbook each day, "
            "coordinate accesses and expert interventions, and prepare the "
            "handoff summary for the next coordinator. Please confirm you have "
            "current contact info for the on-call experts before your period "
            "begins.\n"
            "\n"
            "The full calendar is available at https://mu2e-shifts.fnal.gov/\n"
            "\n"
            "Thank you for supporting Mu2e operations.\n"
        ),
    },
    {
        "name": "Oncall DAQ Experts",
        "subject": "Mu2e on-call DAQ expert reminder: {date}{date_end_suffix}",
        "body": (
            "Dear {name},\n"
            "\n"
            "This is a reminder that you are the scheduled on-call DAQ expert "
            "for Mu2e:\n"
            "\n"
            "    Schedule:  {schedule}\n"
            "    Role:      {shift_name}\n"
            "    Dates:     {date}{date_end_suffix}\n"
            "\n"
            "While on call you should be reachable by phone, able to connect "
            "to the DAQ cluster remotely within about 30 minutes, and prepared "
            "to respond to calls from the control room at any hour. Please "
            "verify your remote access (VPN, gateway, and DAQ node logins) and "
            "your contact info on your profile page before the on-call period "
            "starts.\n"
            "\n"
            "The full calendar is available at https://mu2e-shifts.fnal.gov/\n"
            "\n"
            "Thank you for supporting Mu2e operations.\n"
        ),
    },
]


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_path() -> Path:
    return Path(current_app.config["APP_DB_PATH"])


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_app_db(app) -> None:
    """Create tables and seed the default taxonomy (idempotent)."""
    path = Path(app.config["APP_DB_PATH"])
    with connect(path) as conn:
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('schema_version', '1')"
        )
        # Migration: extended profile fields mirrored from user accounts.
        existing = {row[1] for row in conn.execute("PRAGMA table_info(contacts)")}
        for column in CONTACT_EXTRA_FIELDS:
            if column not in existing:
                conn.execute(f"ALTER TABLE contacts ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        # Migration: shift self-signup. assignments.source records who wrote
        # the row ('solver' | 'admin' | 'signup'; '' = pre-migration), and
        # schedules.signup_open lets admins close a schedule to self-signup.
        existing = {row[1] for row in conn.execute("PRAGMA table_info(assignments)")}
        if "source" not in existing:
            conn.execute("ALTER TABLE assignments ADD COLUMN source TEXT NOT NULL DEFAULT ''")
        existing = {row[1] for row in conn.execute("PRAGMA table_info(schedules)")}
        if "signup_open" not in existing:
            conn.execute("ALTER TABLE schedules ADD COLUMN signup_open INTEGER NOT NULL DEFAULT 1")
        now = _utcnow()
        for order, name in enumerate(DEFAULT_CLASSIFICATIONS):
            conn.execute(
                """
                INSERT OR IGNORE INTO classifications (name, slug, show_tab, sort_order, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?, ?)
                """,
                (name, slugify(name), order, now, now),
            )
        for template in DEFAULT_EMAIL_TEMPLATES:
            classification = conn.execute(
                "SELECT id FROM classifications WHERE name = ?", (template["name"],)
            ).fetchone()
            conn.execute(
                """
                INSERT OR IGNORE INTO email_templates (name, classification_id, subject, body, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    template["name"],
                    classification["id"] if classification else None,
                    template["subject"],
                    template["body"],
                    now,
                ),
            )
    # Context-manager commit only wraps transactions; close explicitly.


# ---------------------------------------------------------------------------
# Classifications (taxonomy)
# ---------------------------------------------------------------------------

def list_classifications(visible_only: bool = False) -> list[dict]:
    query = """
        SELECT c.*, (SELECT count(*) FROM schedules s WHERE s.classification_id = c.id) AS n_schedules
          FROM classifications c
    """
    if visible_only:
        query += " WHERE c.show_tab = 1"
    query += " ORDER BY c.sort_order, c.name COLLATE NOCASE"
    with connect() as conn:
        return [dict(row) for row in conn.execute(query).fetchall()]


def get_classification(cid: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM classifications WHERE id = ?", (cid,)).fetchone()
    return dict(row) if row else None


def get_classification_by_slug(slug: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM classifications WHERE slug = ?", (slug,)).fetchone()
    return dict(row) if row else None


def create_classification(name: str) -> int:
    name = (name or "").strip()
    if not name:
        raise ValueError("Enter a classification name.")
    now = _utcnow()
    with connect() as conn:
        slug = _unique_slug(conn, "classifications", slugify(name))
        max_order = conn.execute("SELECT coalesce(max(sort_order), -1) FROM classifications").fetchone()[0]
        try:
            cur = conn.execute(
                """
                INSERT INTO classifications (name, slug, show_tab, sort_order, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?, ?)
                """,
                (name, slug, max_order + 1, now, now),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"A classification named '{name}' already exists.")
        return cur.lastrowid


def update_classification(cid: int, *, name: str | None = None,
                          show_tab: bool | None = None,
                          sort_order: int | None = None) -> None:
    sets = []
    params: list = []
    if name is not None:
        name = name.strip()
        if not name:
            raise ValueError("Enter a classification name.")
        sets += ["name = ?"]
        params += [name]
    if show_tab is not None:
        sets += ["show_tab = ?"]
        params += [1 if show_tab else 0]
    if sort_order is not None:
        sets += ["sort_order = ?"]
        params += [sort_order]
    if not sets:
        return
    sets += ["updated_at = ?"]
    params += [_utcnow(), cid]
    with connect() as conn:
        try:
            conn.execute(f"UPDATE classifications SET {', '.join(sets)} WHERE id = ?", params)
        except sqlite3.IntegrityError:
            raise ValueError(f"A classification named '{name}' already exists.")


def delete_classification(cid: int) -> None:
    with connect() as conn:
        n = conn.execute(
            "SELECT count(*) FROM schedules WHERE classification_id = ?", (cid,)
        ).fetchone()[0]
        if n:
            raise ValueError(
                f"Cannot delete: {n} schedule(s) still use this classification."
            )
        conn.execute("DELETE FROM classifications WHERE id = ?", (cid,))


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------

_SHIFT_COLUMNS = (
    "shift_id", "shift_name", "block_name", "block_type", "week",
    "block_number", "days", "date", "date_end", "start_time", "end_time", "points",
)


def _unique_slug(conn: sqlite3.Connection, table: str, base: str, exclude_id: int | None = None) -> str:
    slug = base
    counter = 2
    while True:
        if exclude_id is None:
            row = conn.execute(f"SELECT id FROM {table} WHERE slug = ?", (slug,)).fetchone()
        else:
            row = conn.execute(
                f"SELECT id FROM {table} WHERE slug = ? AND id != ?", (slug, exclude_id)
            ).fetchone()
        if row is None:
            return slug
        slug = f"{base}-{counter}"
        counter += 1


def _normalize_shift_row(row: dict) -> dict:
    def _int(value):
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    def _float(value):
        text = str(value).strip() if value is not None else ""
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None

    return {
        "shift_id": str(row.get("shift_id", "")).strip(),
        "shift_name": str(row.get("shift_name") or row.get("shift_type") or "").strip(),
        "block_name": str(row.get("block_name", "")).strip(),
        "block_type": str(row.get("block_type", "")).strip(),
        "week": _int(row.get("week")),
        "block_number": _int(row.get("block_number")),
        "days": str(row.get("days", "")).strip(),
        "date": str(row.get("date", "")).strip(),
        "date_end": str(row.get("date_end", "")).strip(),
        "start_time": str(row.get("start_time", "")).strip(),
        "end_time": str(row.get("end_time", "")).strip(),
        "points": _float(row.get("points")),
    }


def upsert_schedule(name: str, classification_id: int | None, shifts: list[dict],
                    *, source: str, created_by: str = "",
                    csv_filename: str | None = None) -> tuple[int, int]:
    """Create or overwrite (by case-insensitive name) a named schedule.

    Returns (schedule_id, n_dropped_assignments) where the second value counts
    saved assignments whose shift_id no longer exists in the new shift list.
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("Enter a schedule name.")
    normalized = [_normalize_shift_row(r) for r in shifts]
    normalized = [r for r in normalized if r["shift_id"]]
    if not normalized:
        raise ValueError("The schedule contains no shifts.")
    ids = [r["shift_id"] for r in normalized]
    if len(ids) != len(set(ids)):
        raise ValueError("The schedule contains duplicate shift IDs.")

    now = _utcnow()
    with connect() as conn:
        existing = conn.execute(
            "SELECT id, slug FROM schedules WHERE name = ?", (name,)
        ).fetchone()
        if existing:
            schedule_id = existing["id"]
            conn.execute(
                """
                UPDATE schedules
                   SET name = ?, classification_id = ?, source = ?, csv_filename = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (name, classification_id, source, csv_filename, now, schedule_id),
            )
        else:
            slug = _unique_slug(conn, "schedules", slugify(name))
            cur = conn.execute(
                """
                INSERT INTO schedules
                    (name, slug, classification_id, source, csv_filename, created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (name, slug, classification_id, source, csv_filename, created_by, now, now),
            )
            schedule_id = cur.lastrowid

        conn.execute("DELETE FROM schedule_shifts WHERE schedule_id = ?", (schedule_id,))
        conn.executemany(
            f"""
            INSERT INTO schedule_shifts (schedule_id, {', '.join(_SHIFT_COLUMNS)})
            VALUES (?, {', '.join('?' for _ in _SHIFT_COLUMNS)})
            """,
            [tuple([schedule_id] + [r[c] for c in _SHIFT_COLUMNS]) for r in normalized],
        )

        placeholders = ",".join("?" for _ in ids)
        dropped = conn.execute(
            f"SELECT count(*) FROM assignments WHERE schedule_id = ? AND shift_id NOT IN ({placeholders})",
            [schedule_id] + ids,
        ).fetchone()[0]
        if dropped:
            conn.execute(
                f"DELETE FROM assignments WHERE schedule_id = ? AND shift_id NOT IN ({placeholders})",
                [schedule_id] + ids,
            )
        return schedule_id, dropped


def list_schedules(classification_id: int | None = None) -> list[dict]:
    query = """
        SELECT s.*, c.name AS classification_name, c.slug AS classification_slug,
               (SELECT count(*) FROM schedule_shifts ss WHERE ss.schedule_id = s.id) AS n_shifts,
               (SELECT count(*) FROM assignments a
                 WHERE a.schedule_id = s.id
                   AND a.person != '' AND a.person != 'UNASSIGNED') AS n_assigned
          FROM schedules s
          LEFT JOIN classifications c ON c.id = s.classification_id
    """
    params: tuple = ()
    if classification_id is not None:
        query += " WHERE s.classification_id = ?"
        params = (classification_id,)
    query += " ORDER BY s.updated_at DESC, s.name COLLATE NOCASE"
    with connect() as conn:
        return [dict(row) for row in conn.execute(query, params).fetchall()]


def get_schedule(schedule_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT s.*, c.name AS classification_name, c.slug AS classification_slug
              FROM schedules s
              LEFT JOIN classifications c ON c.id = s.classification_id
             WHERE s.id = ?
            """,
            (schedule_id,),
        ).fetchone()
    return dict(row) if row else None


def get_schedule_by_name(name: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT s.*, c.name AS classification_name, c.slug AS classification_slug
              FROM schedules s
              LEFT JOIN classifications c ON c.id = s.classification_id
             WHERE s.name = ?
            """,
            ((name or "").strip(),),
        ).fetchone()
    return dict(row) if row else None


def get_schedule_shifts(schedule_id: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM schedule_shifts
             WHERE schedule_id = ?
             ORDER BY date, start_time, shift_id
            """,
            (schedule_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def delete_schedule(schedule_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))


def schedule_to_shift_objects(schedule_id: int, config: dict) -> list:
    """Build solver-ready Shift objects; NULL points get the loader defaults."""
    sp_config = (config or {}).get("shift_points", {})
    shifts = []
    for row in get_schedule_shifts(schedule_id):
        points = row["points"]
        if points is None:
            points = _default_points(row["start_time"], sp_config)
        shifts.append(
            Shift(
                shift_id=row["shift_id"],
                date=row["date"],
                start_time=row["start_time"],
                end_time=row["end_time"],
                points=float(points),
            )
        )
    return shifts


# ---------------------------------------------------------------------------
# Assignments
# ---------------------------------------------------------------------------

def save_assignments(schedule_id: int, results: list[dict], saved_by: str,
                     source: str = "solver") -> None:
    # Assignment rows may carry email/phone from the people CSV; record them so
    # calendar contact links keep working after the in-session results expire.
    bulk_upsert_contacts(results)
    now = _utcnow()
    with connect() as conn:
        conn.executemany(
            """
            INSERT INTO assignments
                (schedule_id, shift_id, person, institution, is_preferred, pref_rank, points,
                 saved_by, saved_at, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(schedule_id, shift_id) DO UPDATE SET
                person = excluded.person,
                institution = excluded.institution,
                is_preferred = excluded.is_preferred,
                pref_rank = excluded.pref_rank,
                points = excluded.points,
                saved_by = excluded.saved_by,
                saved_at = excluded.saved_at,
                source = excluded.source
            """,
            [
                (
                    schedule_id,
                    str(r.get("shift_id", "")).strip(),
                    str(r.get("person", "")).strip(),
                    str(r.get("institution", "")).strip(),
                    1 if r.get("is_preferred") else 0,
                    r.get("pref_rank"),
                    r.get("points"),
                    saved_by,
                    now,
                    source,
                )
                for r in results
                if str(r.get("shift_id", "")).strip()
            ],
        )


def assign_person(schedule_id: int, shift_id: str, person: str, saved_by: str) -> dict:
    """Manually assign (or clear, with an empty person) one shift.

    Returns the shift row for confirmation messages. Contact details for the
    person are filled from the contacts/users tables when known.
    """
    shift_id = (shift_id or "").strip()
    person = (person or "").strip()
    with connect() as conn:
        shift = conn.execute(
            "SELECT * FROM schedule_shifts WHERE schedule_id = ? AND shift_id = ?",
            (schedule_id, shift_id),
        ).fetchone()
    if shift is None:
        raise ValueError("That shift does not exist in the selected schedule.")

    contact = get_contact(person) if person else None
    save_assignments(
        schedule_id,
        [{
            "shift_id": shift_id,
            "person": person,
            "institution": contact.get("institution", "") if contact else "",
            "email": contact.get("email", "") if contact else "",
            "phone": contact.get("phone", "") if contact else "",
            "is_preferred": None,
            "pref_rank": None,
            "points": shift["points"],
        }],
        saved_by=saved_by,
        source="admin",
    )
    return dict(shift)


def list_people_names() -> list[str]:
    """Known people for assignment suggestions: contacts plus user accounts."""
    names: dict[str, str] = {}
    with connect() as conn:
        for row in conn.execute("SELECT name FROM contacts"):
            names.setdefault(row["name"].strip().lower(), row["name"].strip())
    from app import auth

    with auth.connect() as conn:
        for row in conn.execute("SELECT name FROM users WHERE name != ''"):
            names.setdefault(row["name"].strip().lower(), row["name"].strip())
    # Collaboration members the scheduler does not already know under some
    # spelling (matched on first+last name, ignoring middle names/initials).
    known_keys = {person_match_key(n) for n in names.values()}
    for member in list_collab_members(assignable_only=True):
        key = member["match_key"]
        if member["name"] and key and key not in known_keys:
            known_keys.add(key)
            names.setdefault(member["name"].lower(), member["name"])
    return sorted(names.values(), key=str.lower)


def get_assignments(schedule_id: int) -> dict[str, dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM assignments WHERE schedule_id = ?", (schedule_id,)
        ).fetchall()
    return {row["shift_id"]: dict(row) for row in rows}


# ---------------------------------------------------------------------------
# Email templates, reminder queries, send log
# ---------------------------------------------------------------------------

def list_email_templates() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT t.*, c.name AS classification_name
              FROM email_templates t
              LEFT JOIN classifications c ON c.id = t.classification_id
             ORDER BY t.name COLLATE NOCASE
            """
        ).fetchall()
    return [dict(row) for row in rows]


def get_email_template(template_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM email_templates WHERE id = ?", (template_id,)
        ).fetchone()
    return dict(row) if row else None


def template_for_classification(classification_id: int | None) -> dict | None:
    """Template bound to the classification, else the first template."""
    with connect() as conn:
        row = None
        if classification_id is not None:
            row = conn.execute(
                "SELECT * FROM email_templates WHERE classification_id = ?",
                (classification_id,),
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM email_templates ORDER BY name COLLATE NOCASE LIMIT 1"
            ).fetchone()
    return dict(row) if row else None


def update_email_template(template_id: int, *, subject: str, body: str,
                          classification_id: int | None) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE email_templates
               SET subject = ?, body = ?, classification_id = ?, updated_at = ?
             WHERE id = ?
            """,
            (subject.strip(), body, classification_id, _utcnow(), template_id),
        )


def create_email_template(name: str) -> int:
    name = (name or "").strip()
    if not name:
        raise ValueError("Enter a template name.")
    with connect() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO email_templates (name, subject, body, updated_at) VALUES (?, '', '', ?)",
                (name, _utcnow()),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"A template named '{name}' already exists.")
        return cur.lastrowid


def delete_email_template(template_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM email_templates WHERE id = ?", (template_id,))


def upcoming_assignments(days_ahead: int) -> list[dict]:
    """Assigned shifts starting within the next days_ahead days (inclusive),
    across all stored schedules, joined with schedule metadata."""
    from datetime import date, timedelta

    today = date.today()
    horizon = today + timedelta(days=max(0, days_ahead))
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT ss.*, a.person, a.institution AS assigned_institution,
                   s.name AS schedule_name, s.classification_id,
                   c.name AS classification_name
              FROM assignments a
              JOIN schedule_shifts ss
                ON ss.schedule_id = a.schedule_id AND ss.shift_id = a.shift_id
              JOIN schedules s ON s.id = a.schedule_id
              LEFT JOIN classifications c ON c.id = s.classification_id
             WHERE a.person != '' AND a.person != 'UNASSIGNED'
               AND ss.date >= ? AND ss.date <= ?
             ORDER BY ss.date, ss.start_time, s.name, ss.shift_id
            """,
            (today.isoformat(), horizon.isoformat()),
        ).fetchall()
    return [dict(row) for row in rows]


def resolve_reminder_email(person: str) -> str:
    """Email for a reminder: the registered user account's address first,
    then the contacts table, then the collaboration directory."""
    person = (person or "").strip()
    if not person:
        return ""
    from app import auth

    with auth.connect() as conn:
        user = conn.execute(
            "SELECT * FROM users WHERE name = ? COLLATE NOCASE", (person,)
        ).fetchone()
    if user:
        contact_email = user["contact_email"] if "contact_email" in user.keys() else ""
        if contact_email or user["email"]:
            return contact_email or user["email"]
    with connect() as conn:
        row = conn.execute("SELECT email FROM contacts WHERE name = ?", (person,)).fetchone()
    if row and row["email"]:
        return row["email"]
    member = find_collab_member(person)
    return (member["contact_email"] or member["email"]) if member else ""


def log_email(recipient: str, person: str, subject: str, schedule_id: int | None,
              shift_id: str, sent_by: str, status: str = "sent") -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO email_log (sent_at, recipient, person, subject, schedule_id, shift_id, sent_by, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (_utcnow(), recipient, person, subject, schedule_id, shift_id, sent_by, status),
        )


def recent_email_log(limit: int = 50) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM email_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def get_setting(key: str, default: str | None = None) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, _utcnow()),
        )


def get_default_schedule_id() -> int | None:
    value = get_setting(SETTING_DEFAULT_SCHEDULE)
    try:
        return int(value) if value else None
    except ValueError:
        return None


def set_default_schedule_id(schedule_id: int | None) -> None:
    set_setting(SETTING_DEFAULT_SCHEDULE, str(schedule_id) if schedule_id else "")


def get_preferences_schedule_id() -> int | None:
    value = get_setting(SETTING_PREFERENCES_SCHEDULE)
    try:
        return int(value) if value else None
    except ValueError:
        return None


def set_preferences_schedule_id(schedule_id: int | None) -> None:
    set_setting(SETTING_PREFERENCES_SCHEDULE, str(schedule_id) if schedule_id else "")


# ---------------------------------------------------------------------------
# Contacts
# ---------------------------------------------------------------------------

# Profile-only contact columns (set from a user's own profile, never from CSVs).
CONTACT_EXTRA_FIELDS = (
    "mobile_phone",
    "alt_contact_name",
    "alt_contact_phone",
    "chat_handle",
    "timezone",
)


def upsert_contact(name: str, *, email: str = "", phone: str = "", institution: str = "",
                   replace: bool = False, extra: dict | None = None) -> None:
    """Insert or update a contact.

    By default blank fields never erase stored values (CSV rows are often
    partial). With replace=True the fields are set verbatim — used when a
    person edits their own profile, which is authoritative. *extra* carries
    CONTACT_EXTRA_FIELDS and is only honored with replace=True.
    """
    name = (name or "").strip()
    if not name:
        return
    with connect() as conn:
        if replace:
            extra = extra or {}
            extras = [str(extra.get(k, "") or "").strip() for k in CONTACT_EXTRA_FIELDS]
            cols = ", ".join(CONTACT_EXTRA_FIELDS)
            marks = ", ".join("?" for _ in CONTACT_EXTRA_FIELDS)
            sets = ",\n                    ".join(f"{k} = excluded.{k}" for k in CONTACT_EXTRA_FIELDS)
            conn.execute(
                f"""
                INSERT INTO contacts (name, email, phone, institution, {cols}, updated_at)
                VALUES (?, ?, ?, ?, {marks}, ?)
                ON CONFLICT(name) DO UPDATE SET
                    email = excluded.email,
                    phone = excluded.phone,
                    institution = excluded.institution,
                    {sets},
                    updated_at = excluded.updated_at
                """,
                (name, email.strip(), phone.strip(), institution.strip(), *extras, _utcnow()),
            )
            return
        conn.execute(
            """
            INSERT INTO contacts (name, email, phone, institution, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                email = CASE WHEN excluded.email != '' THEN excluded.email ELSE contacts.email END,
                phone = CASE WHEN excluded.phone != '' THEN excluded.phone ELSE contacts.phone END,
                institution = CASE WHEN excluded.institution != '' THEN excluded.institution ELSE contacts.institution END,
                updated_at = excluded.updated_at
            """,
            (name, email.strip(), phone.strip(), institution.strip(), _utcnow()),
        )


def bulk_upsert_contacts(rows: list[dict]) -> None:
    for row in rows:
        email = str(row.get("email", "") or "").strip()
        phone = str(row.get("phone", "") or "").strip()
        if not email and not phone:
            continue
        upsert_contact(
            str(row.get("person") or row.get("name") or "").strip(),
            email=email,
            phone=phone,
            institution=str(row.get("institution", "") or "").strip(),
        )


def get_contact(name: str) -> dict | None:
    """Contact for a person: contacts, then user accounts, with blank fields
    filled from the synced collaboration directory (lowest precedence)."""
    contact = _get_contact_local(name)
    member = None
    if (name or "").strip() and (name or "").strip().upper() != "UNASSIGNED":
        member = find_collab_member(name, emails=[contact["email"]] if contact else [])
    if not member:
        return contact
    if contact is None:
        contact = {"name": name.strip(), "email": "", "phone": "", "institution": "",
                   **{k: "" for k in CONTACT_EXTRA_FIELDS}, "source": "collaboration"}
    fills = {
        "email": member["contact_email"] or member["email"],
        "phone": member["office_phone"] or member["mobile_phone"],
        "institution": member["institution"],
        "mobile_phone": member["mobile_phone"] if member["office_phone"] else "",
    }
    for key, value in fills.items():
        if not contact.get(key) and value:
            contact[key] = value
    contact["collab_member_number"] = member["member_number"]
    return contact


def _get_contact_local(name: str) -> dict | None:
    """Contact for a person: contacts table first, then the auth users table."""
    name = (name or "").strip()
    if not name or name.upper() == "UNASSIGNED":
        return None
    with connect() as conn:
        row = conn.execute("SELECT * FROM contacts WHERE name = ?", (name,)).fetchone()
    if row and (row["email"] or row["phone"]):
        return {
            "name": row["name"],
            "email": row["email"],
            "phone": row["phone"],
            "institution": row["institution"],
            **{k: row[k] or "" for k in CONTACT_EXTRA_FIELDS},
            "source": "contacts",
        }

    # Fallback: a user account (name match, or email local part).
    from app import auth

    with auth.connect() as conn:
        user = conn.execute(
            "SELECT * FROM users WHERE name = ? COLLATE NOCASE",
            (name,),
        ).fetchone()
        if user is None:
            local_part = name.lower().replace(" ", ".")
            user = conn.execute(
                "SELECT * FROM users WHERE lower(email) = ? OR lower(email) LIKE ?",
                (name.lower(), f"{local_part}@%"),
            ).fetchone()
    if user:
        keys = user.keys()
        return {
            "name": name,
            "email": (user["contact_email"] if "contact_email" in keys else "") or user["email"],
            "phone": user["phone"] or "",
            "institution": user["institution"] or (row["institution"] if row else ""),
            **{k: (user[k] if k in keys else "") or "" for k in CONTACT_EXTRA_FIELDS},
            "source": "users",
        }
    if row and row["institution"]:
        return {
            "name": row["name"],
            "email": "",
            "phone": "",
            "institution": row["institution"],
            **{k: "" for k in CONTACT_EXTRA_FIELDS},
            "source": "contacts",
        }
    return None


def contact_name_conflict(name: str, own_emails: set[str]) -> bool:
    """True when a contacts row named *name* carries an email that is not one
    of *own_emails* — i.e. the name belongs to somebody else."""
    with connect() as conn:
        row = conn.execute("SELECT email FROM contacts WHERE name = ?", ((name or "").strip(),)).fetchone()
    if not row or not row["email"]:
        return False
    return row["email"].strip().lower() not in {e.strip().lower() for e in own_emails if e}


def rename_person(old: str, new: str) -> dict:
    """Rename a person across stored app records in one transaction.

    Rewrites assignments.person and the contacts row. If a contacts row for
    *new* already exists (e.g. imported from a CSV under that spelling) the
    old row is dropped and the caller's profile sync overwrites the new one.
    email_log is an audit trail and is left unchanged. Returns row counts.
    """
    old, new = (old or "").strip(), (new or "").strip()
    if not old or not new or old == new:
        return {"assignments": 0, "contacts": 0}
    with connect() as conn:
        assignments = conn.execute(
            "UPDATE assignments SET person = ? WHERE person = ? COLLATE NOCASE", (new, old)
        ).rowcount
        if old.lower() != new.lower() and conn.execute(
            "SELECT 1 FROM contacts WHERE name = ?", (new,)
        ).fetchone():
            contacts = conn.execute("DELETE FROM contacts WHERE name = ?", (old,)).rowcount
        else:
            contacts = conn.execute(
                "UPDATE contacts SET name = ?, updated_at = ? WHERE name = ?", (new, _utcnow(), old)
            ).rowcount
    return {"assignments": assignments, "contacts": contacts}


# ---------------------------------------------------------------------------
# API tokens (bearer credentials for /api/v1, managed by administrators)
# ---------------------------------------------------------------------------

API_TOKEN_PREFIX = "mu2e_"


def _hash_token(token: str) -> str:
    import hashlib

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_api_token(label: str, created_by: str) -> tuple[int, str]:
    """Mint a new bearer token. Returns (row id, plaintext token).

    Only the SHA-256 of the token is stored; the plaintext is shown to the
    administrator exactly once and cannot be recovered afterwards."""
    import secrets

    label = (label or "").strip()
    if not label:
        raise ValueError("A label is required so the token can be identified later.")
    token = API_TOKEN_PREFIX + secrets.token_urlsafe(32)
    with connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO api_tokens (label, prefix, token_hash, created_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (label, token[: len(API_TOKEN_PREFIX) + 8], _hash_token(token), created_by, _utcnow()),
        )
        conn.commit()
        return int(cur.lastrowid), token


def list_api_tokens() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT id, label, prefix, created_by, created_at, last_used_at, revoked_at
              FROM api_tokens
             ORDER BY revoked_at IS NOT NULL, id DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def revoke_api_token(token_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (_utcnow(), token_id),
        )
        conn.commit()
        return cur.rowcount > 0


def verify_api_token(token: str) -> dict | None:
    """Return the token row for a live token (and stamp last_used_at), else None."""
    token = (token or "").strip()
    if not token.startswith(API_TOKEN_PREFIX):
        return None
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM api_tokens WHERE token_hash = ? AND revoked_at IS NULL",
            (_hash_token(token),),
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (_utcnow(), row["id"])
        )
        conn.commit()
    return dict(row)


# ---------------------------------------------------------------------------
# Who is on duty right now (served by /api/v1/on-duty)
# ---------------------------------------------------------------------------

def _parse_hhmm(text: str):
    from datetime import time

    try:
        hh, mm = str(text).strip().split(":")[:2]
        return time(int(hh), int(mm))
    except (TypeError, ValueError):
        return None


def shift_intervals(row: dict) -> list[tuple]:
    """Naive-local [start, end) datetimes for every day a shift row covers.

    Multi-day blocks expand via expand_shift_days; end_time <= start_time
    wraps past midnight. Rows with unparseable times yield no intervals.
    """
    from datetime import datetime, timedelta

    from scheduler.blocks import expand_shift_days

    start_t = _parse_hhmm(row.get("start_time", ""))
    end_t = _parse_hhmm(row.get("end_time", ""))
    if start_t is None or end_t is None:
        return []
    out = []
    for day in expand_shift_days(str(row.get("date", "")), str(row.get("date_end", "") or ""),
                                 str(row.get("days", "") or "")):
        starts = datetime.combine(day, start_t)
        ends = datetime.combine(day, end_t)
        if ends <= starts:
            ends += timedelta(days=1)
        out.append((starts, ends))
    return out


def on_duty(at) -> list[dict]:
    """Every assigned shift, across all stored schedules, whose time window
    covers the naive local datetime ``at``.

    Multi-day blocks are expanded with expand_shift_days; a shift whose
    end_time is at or before its start_time wraps past midnight, so a
    20:00-04:00 night shift dated D covers [D 20:00, D+1 04:00). Rows are
    ordered by classification sort order, then schedule name, then start.
    """
    from datetime import timedelta

    at_date = at.date()
    # A shift can only cover ``at`` if it starts today or yesterday (wrap),
    # or is a multi-day block spanning today.
    earliest = (at_date - timedelta(days=1)).isoformat()
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT ss.*, a.person, a.institution AS assigned_institution,
                   s.id AS schedule_id, s.name AS schedule_name, s.slug AS schedule_slug,
                   c.name AS classification_name, c.slug AS classification_slug,
                   c.sort_order AS classification_order
              FROM assignments a
              JOIN schedule_shifts ss
                ON ss.schedule_id = a.schedule_id AND ss.shift_id = a.shift_id
              JOIN schedules s ON s.id = a.schedule_id
              LEFT JOIN classifications c ON c.id = s.classification_id
             WHERE a.person != '' AND a.person != 'UNASSIGNED'
               AND ss.date <= ?
               AND ((ss.date_end != '' AND ss.date_end >= ?) OR (ss.date_end = '' AND ss.date >= ?))
            """,
            (at_date.isoformat(), earliest, earliest),
        ).fetchall()

    contact_cache: dict = {}
    hits = []
    for row in rows:
        row = dict(row)
        for starts, ends in shift_intervals(row):
            if starts <= at < ends:
                name = row["person"]
                if name not in contact_cache:
                    contact_cache[name] = get_contact(name) or {}
                contact = contact_cache[name]
                hits.append({
                    "classification": row["classification_name"] or "",
                    "classification_slug": row["classification_slug"] or "",
                    "classification_order": row["classification_order"] or 0,
                    "schedule": row["schedule_name"],
                    "schedule_id": row["schedule_id"],
                    "shift_id": row["shift_id"],
                    "shift_name": row["shift_name"] or row["block_type"] or row["shift_id"],
                    "date": row["date"],
                    "date_end": row.get("date_end", ""),
                    "start_time": row["start_time"],
                    "end_time": row["end_time"],
                    "starts_at": starts.isoformat(timespec="minutes"),
                    "ends_at": ends.isoformat(timespec="minutes"),
                    "person": {
                        "name": name,
                        "email": contact.get("email", ""),
                        "phone": contact.get("phone", ""),
                        "institution": row.get("assigned_institution") or contact.get("institution", ""),
                    },
                })
                break  # one covering day is enough for this shift
    hits.sort(key=lambda h: (h["classification_order"], h["classification"], h["schedule"], h["starts_at"], h["shift_id"]))
    for h in hits:
        h.pop("classification_order", None)
    return hits


# ---------------------------------------------------------------------------
# Shift self-signup (shifters claim open shifts / release their own)
# ---------------------------------------------------------------------------

_EMPTY_PERSON = "(a.person IS NULL OR a.person = '' OR upper(a.person) = 'UNASSIGNED')"


class SignupConflict(ValueError):
    """A claim or release could not be applied; the message is user-facing."""


def set_signup_open(schedule_id: int, is_open: bool) -> None:
    with connect() as conn:
        conn.execute("UPDATE schedules SET signup_open = ? WHERE id = ?", (1 if is_open else 0, schedule_id))


def signup_shift_rows(schedule_id: int) -> list[dict]:
    """Every shift of a schedule with its current assignment (person,
    institution, source; blank when open), ordered by date and start."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT ss.*, COALESCE(a.person, '') AS person,
                   COALESCE(a.institution, '') AS assigned_institution,
                   COALESCE(a.source, '') AS assignment_source,
                   COALESCE(a.saved_by, '') AS assignment_saved_by
              FROM schedule_shifts ss
              LEFT JOIN assignments a
                ON a.schedule_id = ss.schedule_id AND a.shift_id = ss.shift_id
             WHERE ss.schedule_id = ?
             ORDER BY ss.date, ss.start_time, ss.shift_id
            """,
            (schedule_id,),
        ).fetchall()
    out = []
    for row in rows:
        row = dict(row)
        if row["person"].strip().upper() == "UNASSIGNED":
            row["person"] = ""
        out.append(row)
    return out


def block_key(row: dict) -> tuple | None:
    """Identity of the Shift Setup block a shift belongs to: shifts generated
    for the same block occurrence share week, block_number and date range.
    None when the row carries no block numbering (e.g. a plain shifts CSV)."""
    if row.get("week") in (None, "") or row.get("block_number") in (None, ""):
        return None
    return (int(row["week"]), int(row["block_number"]), row.get("date", ""), row.get("date_end", "") or "")


def block_shift_ids(schedule_id: int, shift_id: str) -> list[str]:
    """shift_ids in the same block as *shift_id* (just itself when unblocked)."""
    rows = signup_shift_rows(schedule_id)
    target = next((r for r in rows if r["shift_id"] == shift_id), None)
    if target is None:
        return []
    key = block_key(target)
    if key is None:
        return [shift_id]
    return [r["shift_id"] for r in rows if block_key(r) == key]


def _overlaps(a: list[tuple], b: list[tuple]) -> bool:
    return any(s1 < e2 and s2 < e1 for s1, e1 in a for s2, e2 in b)


def claim_shifts(schedule_id: int, shift_ids: list[str], person: str, *, institution: str,
                 aliases: set[str], saved_by: str, not_before=None) -> list[dict]:
    """Assign *person* to every shift in *shift_ids*, all or nothing.

    Raises SignupConflict when a shift is unknown, already assigned, starts
    before *not_before* (naive local datetime), or overlaps a shift that
    *person* (any of *aliases*, lower-case) already holds in this schedule.
    The availability check and the writes run inside one BEGIN IMMEDIATE
    transaction, and each upsert is additionally conditional on the row
    still being empty, so two concurrent claims cannot both succeed.
    Returns the claimed shift rows.
    """
    person = (person or "").strip()
    wanted = list(dict.fromkeys(s.strip() for s in shift_ids if s and s.strip()))
    if not person:
        raise SignupConflict("Your account has no display name; set one on My Profile first.")
    if not wanted:
        raise SignupConflict("No shift was selected.")
    aliases = {a.lower() for a in aliases | {person} if a}
    now = _utcnow()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = [dict(r) for r in conn.execute(
                f"""
                SELECT ss.*, COALESCE(a.person, '') AS person, {_EMPTY_PERSON} AS is_open
                  FROM schedule_shifts ss
                  LEFT JOIN assignments a
                    ON a.schedule_id = ss.schedule_id AND a.shift_id = ss.shift_id
                 WHERE ss.schedule_id = ?
                """,
                (schedule_id,),
            ).fetchall()]
            by_id = {r["shift_id"]: r for r in rows}
            missing = [s for s in wanted if s not in by_id]
            if missing:
                raise SignupConflict(f"Shift {missing[0]} does not exist in this schedule.")
            claim = [by_id[s] for s in wanted]
            taken = [r for r in claim if not r["is_open"]]
            if taken:
                labels = ", ".join(f"{r['shift_name'] or r['shift_id']} ({r['date']}: {r['person']})"
                                   for r in taken)
                raise SignupConflict(f"Already assigned: {labels}.")
            intervals = {r["shift_id"]: shift_intervals(r) for r in claim}
            if not_before is not None:
                started = [r for r in claim
                           if not intervals[r["shift_id"]] or intervals[r["shift_id"]][0][0] <= not_before]
                if started:
                    raise SignupConflict(
                        f"{started[0]['shift_name'] or started[0]['shift_id']} ({started[0]['date']}) "
                        "has already started or is past the sign-up cutoff.")
            held = [r for r in rows if r["person"].strip().lower() in aliases]
            for r in claim:
                for h in held:
                    if _overlaps(intervals[r["shift_id"]], shift_intervals(h)):
                        raise SignupConflict(
                            f"{r['shift_name'] or r['shift_id']} ({r['date']} {r['start_time']}) overlaps "
                            f"{h['shift_name'] or h['shift_id']} ({h['date']} {h['start_time']}), "
                            "which you already hold.")
            for r in claim:
                cur = conn.execute(
                    f"""
                    INSERT INTO assignments
                        (schedule_id, shift_id, person, institution, is_preferred, pref_rank, points,
                         saved_by, saved_at, source)
                    VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?, 'signup')
                    ON CONFLICT(schedule_id, shift_id) DO UPDATE SET
                        person = excluded.person,
                        institution = excluded.institution,
                        is_preferred = NULL,
                        pref_rank = NULL,
                        points = excluded.points,
                        saved_by = excluded.saved_by,
                        saved_at = excluded.saved_at,
                        source = excluded.source
                     WHERE {_EMPTY_PERSON.replace('a.', 'assignments.')}
                    """,
                    (schedule_id, r["shift_id"], person, institution, r["points"], saved_by, now),
                )
                if cur.rowcount != 1:
                    raise SignupConflict(f"{r['shift_name'] or r['shift_id']} was just taken by someone else.")
                conn.execute(
                    "INSERT INTO signup_log (at, action, schedule_id, shift_id, person, user_email) "
                    "VALUES (?, 'signup', ?, ?, ?, ?)",
                    (now, schedule_id, r["shift_id"], person, saved_by),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return claim


def release_shift(schedule_id: int, shift_id: str, *, aliases: set[str], saved_by: str,
                  sources: tuple | None = None, not_before=None) -> dict:
    """Clear a shift held by one of *aliases* (lower-case names).

    *sources* restricts which assignment sources may be released (e.g.
    ('signup',) when shifters may only drop their own sign-ups); None allows
    any. *not_before*: refuse when the shift starts at or before it.
    Returns the shift row. Raises SignupConflict otherwise.
    """
    aliases = {a.lower() for a in aliases if a}
    now = _utcnow()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                """
                SELECT ss.*, COALESCE(a.person, '') AS person, COALESCE(a.source, '') AS source
                  FROM schedule_shifts ss
                  LEFT JOIN assignments a
                    ON a.schedule_id = ss.schedule_id AND a.shift_id = ss.shift_id
                 WHERE ss.schedule_id = ? AND ss.shift_id = ?
                """,
                (schedule_id, shift_id),
            ).fetchone()
            if row is None:
                raise SignupConflict("That shift does not exist in this schedule.")
            row = dict(row)
            label = f"{row['shift_name'] or row['shift_id']} ({row['date']})"
            if row["person"].strip().lower() not in aliases:
                raise SignupConflict(f"You are not assigned to {label}.")
            if sources is not None and row["source"] not in sources:
                raise SignupConflict(
                    f"{label} was assigned by the scheduler or an administrator; "
                    "ask a run coordinator to release it.")
            intervals = shift_intervals(row)
            if not_before is not None and (not intervals or intervals[0][0] <= not_before):
                raise SignupConflict(f"{label} has already started or is inside the release cutoff.")
            conn.execute(
                """
                UPDATE assignments
                   SET person = '', institution = '', is_preferred = NULL, pref_rank = NULL,
                       saved_by = ?, saved_at = ?, source = ''
                 WHERE schedule_id = ? AND shift_id = ?
                """,
                (saved_by, now, schedule_id, shift_id),
            )
            conn.execute(
                "INSERT INTO signup_log (at, action, schedule_id, shift_id, person, user_email) "
                "VALUES (?, 'release', ?, ?, ?, ?)",
                (now, schedule_id, shift_id, row["person"], saved_by),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return row


def recent_signup_log(limit: int = 50) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT l.*, s.name AS schedule_name, ss.shift_name, ss.date, ss.start_time
              FROM signup_log l
              LEFT JOIN schedules s ON s.id = l.schedule_id
              LEFT JOIN schedule_shifts ss ON ss.schedule_id = l.schedule_id AND ss.shift_id = l.shift_id
             ORDER BY l.id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Collaboration directory (synced from mu2e-collaboration.fnal.gov, read-only)
# ---------------------------------------------------------------------------

SETTING_COLLAB_SINCE = "collab_sync_updated_since"
SETTING_COLLAB_STATUS = "collab_sync_status"
SETTING_COLLAB_LEASE = "collab_sync_lease"

_COLLAB_COLUMNS = (
    "member_number", "display_name", "name", "match_key", "email", "contact_email",
    "fnal_username", "orcid", "institution", "collaboration_position",
    "office_phone", "mobile_phone", "is_active", "is_collaboration_member",
    "collab_updated_at",
)


def collab_display_to_name(display_name: str) -> str:
    """'Last, First Middle' -> 'First Middle Last'; other forms unchanged."""
    display_name = " ".join((display_name or "").split())
    if "," in display_name:
        last, _, first = display_name.partition(",")
        if first.strip() and last.strip():
            return f"{first.strip()} {last.strip()}"
    return display_name


def person_match_key(name: str) -> str:
    """Normalized 'first last' key: handles 'Last, First', drops middle names
    and initials, punctuation and case. '' when fewer than two name parts."""
    name = collab_display_to_name(name)
    parts = ["".join(ch for ch in w if ch.isalnum()).lower() for w in name.split()]
    parts = [w for w in parts if w]
    if len(parts) < 2:
        return parts[0] if parts else ""
    return f"{parts[0]} {parts[-1]}"


def upsert_collab_members(records: list[dict]) -> int:
    """Insert or update directory records (already normalized by app.collab)."""
    if not records:
        return 0
    now = _utcnow()
    cols = ", ".join(_COLLAB_COLUMNS)
    marks = ", ".join("?" for _ in _COLLAB_COLUMNS)
    sets = ", ".join(f"{c} = excluded.{c}" for c in _COLLAB_COLUMNS)
    with connect() as conn:
        for rec in records:
            conn.execute(
                f"""
                INSERT INTO collab_members (collab_id, {cols}, synced_at)
                VALUES (?, {marks}, ?)
                ON CONFLICT(collab_id) DO UPDATE SET {sets}, synced_at = excluded.synced_at
                """,
                (rec["collab_id"], *[rec.get(c, "") for c in _COLLAB_COLUMNS], now),
            )
    return len(records)


def list_collab_members(*, assignable_only: bool = False, q: str = "") -> list[dict]:
    """Directory rows; assignable_only = active (and members, per settings)."""
    where, params = [], []
    if assignable_only:
        where.append("is_active = 1")
        from flask import current_app
        if current_app.config.get("COLLAB", {}).get("members_only", True):
            where.append("is_collaboration_member = 1")
    if q:
        like = f"%{q.strip().lower()}%"
        where.append("(lower(display_name) LIKE ? OR lower(name) LIKE ? OR lower(institution) LIKE ?"
                     " OR lower(contact_email) LIKE ? OR member_number LIKE ?)")
        params += [like, like, like, like, like]
    sql = "SELECT * FROM collab_members"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY display_name COLLATE NOCASE"
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, params)]


def collab_member_counts() -> dict:
    with connect() as conn:
        row = conn.execute(
            """SELECT count(*) AS total,
                      coalesce(sum(is_active), 0) AS active,
                      coalesce(sum(is_active AND is_collaboration_member), 0) AS members
                 FROM collab_members"""
        ).fetchone()
    return dict(row)


def find_collab_member(name: str = "", emails: list[str] | None = None,
                       fnal_username: str = "") -> dict | None:
    """Match a scheduler person to a directory record.

    Order: email (contact or login), FNAL username, then normalized
    first+last name. Active records win over inactive ones; a name key that
    matches more than one active record is treated as ambiguous (no match).
    """
    emails = [e.strip().lower() for e in (emails or []) if e and e.strip()]
    with connect() as conn:
        for email in emails:
            row = conn.execute(
                """SELECT * FROM collab_members
                    WHERE lower(contact_email) = ? OR lower(email) = ?
                    ORDER BY is_active DESC LIMIT 1""",
                (email, email),
            ).fetchone()
            if row:
                return dict(row)
            if email.endswith("@fnal.gov") and not fnal_username:
                fnal_username = email.split("@", 1)[0]
        if fnal_username:
            row = conn.execute(
                "SELECT * FROM collab_members WHERE lower(fnal_username) = ? ORDER BY is_active DESC LIMIT 1",
                (fnal_username.strip().lower(),),
            ).fetchone()
            if row:
                return dict(row)
        key = person_match_key(name)
        if not key or " " not in key:
            return None
        rows = conn.execute(
            "SELECT * FROM collab_members WHERE match_key = ? ORDER BY is_active DESC", (key,)
        ).fetchall()
    active = [r for r in rows if r["is_active"]]
    candidates = active or rows
    return dict(candidates[0]) if len(candidates) == 1 else None


def get_collab_status() -> dict:
    import json as _json
    raw = get_setting(SETTING_COLLAB_STATUS, "")
    try:
        return _json.loads(raw) if raw else {}
    except ValueError:
        return {}


def set_collab_status(status: dict) -> None:
    import json as _json
    set_setting(SETTING_COLLAB_STATUS, _json.dumps(status, sort_keys=True))


def acquire_collab_lease(owner: str, ttl_seconds: int, min_interval_seconds: int = 0) -> bool:
    """Take the single-writer sync lease (one gunicorn worker at a time).

    Fails while another unexpired lease exists, or when min_interval_seconds
    is set and the last successful sync finished more recently than that.
    """
    from datetime import datetime, timedelta, timezone as _tz
    now = datetime.now(_tz.utc)
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (SETTING_COLLAB_LEASE,)).fetchone()
        if row and row["value"]:
            holder, _, expires = row["value"].partition("|")
            try:
                if datetime.fromisoformat(expires) > now and holder != owner:
                    conn.execute("ROLLBACK")
                    return False
            except ValueError:
                pass
        if min_interval_seconds:
            status_row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (SETTING_COLLAB_STATUS,)
            ).fetchone()
            import json as _json
            try:
                finished = _json.loads(status_row["value"]).get("finished_at") if status_row else None
                ok = _json.loads(status_row["value"]).get("ok") if status_row else False
            except ValueError:
                finished, ok = None, False
            if ok and finished and datetime.fromisoformat(finished) > now - timedelta(seconds=min_interval_seconds):
                conn.execute("ROLLBACK")
                return False
        value = f"{owner}|{(now + timedelta(seconds=ttl_seconds)).isoformat()}"
        conn.execute(
            """INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
            (SETTING_COLLAB_LEASE, value, now.isoformat()),
        )
        conn.execute("COMMIT")
    return True


def release_collab_lease(owner: str) -> None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (SETTING_COLLAB_LEASE,)).fetchone()
        if row and row["value"].partition("|")[0] == owner:
            conn.execute("DELETE FROM settings WHERE key = ?", (SETTING_COLLAB_LEASE,))
