# SPDX-FileCopyrightText: 2026 FermiForward Discovery Group, LLC
# SPDX-License-Identifier: Apache-2.0
"""Full (first + last) display names and the admin user editor."""
import sqlite3

import pytest

from app import auth, collab, store
from tests.conftest import ADMIN_EMAIL


def _row(app, email):
    with sqlite3.connect(app.config["AUTH_DB_PATH"]) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()


def _set_name(app, email, name):
    with sqlite3.connect(app.config["AUTH_DB_PATH"]) as conn:
        conn.execute("UPDATE users SET name = ? WHERE email = ?", (name, email))


def _seed_assignment(app, person):
    with app.app_context():
        cid = store.create_classification("Names Test")
        sid, _ = store.upsert_schedule(
            "Names Sched", cid,
            [{"shift_id": "n1", "shift_type": "Day", "days": "Mon", "date": "2026-12-07",
              "date_end": "2026-12-07", "start_time": "08:00", "end_time": "16:00", "points": "1"}],
            source="upload",
        )
        store.save_assignments(sid, [{"shift_id": "n1", "person": person, "points": 1}], saved_by="t")
    return sid


@pytest.mark.parametrize("name,expected", [
    ("Jane Doe", True), ("Doe, Jane", True), ("Jane Q. Doe", True), ("J. Doe", True),
    ("Jane", False), ("jdoe", False), ("", False), ("  Jane  ", False), ("Doe,", False),
    ("jane@fnal.gov", False),
])
def test_is_full_name(name, expected):
    assert auth.is_full_name(name) is expected


# --- SSO name derivation ----------------------------------------------------

def test_sso_prefers_full_name_claim(app):
    with app.app_context():
        assert auth.sso_display_name({"email": "a@x", "name": "Jane Doe"}) == "Jane Doe"
        assert auth.sso_display_name({"email": "a@x", "name": "Doe, Jane"}) == "Jane Doe"


def test_sso_single_word_name_uses_given_family(app):
    claims = {"sub": "s1", "email": "jdoe@fnal.gov", "name": "jdoe",
              "given_name": "Jane", "family_name": "Doe"}
    with app.app_context():
        assert auth.upsert_oidc_user(claims).name == "Jane Doe"


def test_sso_falls_back_to_collab_directory(app):
    with app.app_context():
        store.upsert_collab_members([collab.normalize_user({
            "schema_version": 1, "id": 42, "display_name": "Doe, Jane", "email": "jane@uni.edu",
            "contact_email": "", "fnal_username": "jdoe", "is_active": True,
            "is_collaboration_member": True, "institution": {"name": "Uni"},
        })])
        # Matched by FNAL username derived from the @fnal.gov login email.
        user = auth.upsert_oidc_user({"sub": "s2", "email": "jdoe@fnal.gov", "name": "Jane"})
        assert user.name == "Jane Doe" and user.sso_name == "Jane Doe"
        assert not user.name_incomplete


def test_sso_incomplete_name_kept_and_flagged(app):
    with app.app_context():
        user = auth.upsert_oidc_user({"sub": "s3", "email": "x@example.gov", "name": "Xavier"})
        assert user.name == "Xavier" and user.name_incomplete


def test_sso_login_upgrades_name_and_renames_records(app):
    with app.app_context():
        auth.upsert_oidc_user({"sub": "s4", "email": "jd@example.gov", "name": "Jane"})
    sid = _seed_assignment(app, "Jane")
    with app.app_context():
        user = auth.upsert_oidc_user({"sub": "s4", "email": "jd@example.gov", "name": "Jane Doe"})
        assert user.name == "Jane Doe"
        assert store.get_assignments(sid)["n1"]["person"] == "Jane Doe"


def test_sso_upgrade_skipped_when_name_belongs_to_another_account(app, user_client):
    with app.app_context():
        auth.upsert_oidc_user({"sub": "s5", "email": "rs2@example.gov", "name": "Regular"})
        user = auth.upsert_oidc_user({"sub": "s5", "email": "rs2@example.gov", "name": "Regular Shifter"})
        assert user.name == "Regular" and user.sso_name == "Regular Shifter"


# --- Self-service enforcement -------------------------------------------------

def test_profile_rejects_single_word_name(user_client, app):
    response = user_client.post("/profile", data={"display_name": "Reggie", "phone": "x1"})
    assert response.status_code == 400
    assert "first and a last name" in response.get_data(as_text=True)
    row = _row(app, "shifter@example.gov")
    assert row["name"] == "Regular Shifter" and row["phone"] == ""


def test_incomplete_name_banner_and_fix(user_client, app):
    _set_name(app, "shifter@example.gov", "Regular")
    html = user_client.get("/about").get_data(as_text=True)
    assert 'id="name-incomplete-banner"' in html
    assert 'id="name-incomplete"' in user_client.get("/profile").get_data(as_text=True)
    assert user_client.post("/profile", data={"display_name": "Regular Shifter"}).status_code == 302
    assert 'id="name-incomplete-banner"' not in user_client.get("/about").get_data(as_text=True)


def test_local_admin_exempt_from_full_name(admin_client):
    html = admin_client.get("/about").get_data(as_text=True)
    assert 'id="name-incomplete-banner"' not in html


# --- Admin user editor --------------------------------------------------------

def test_users_page_has_edit_link_and_flags_incomplete(admin_client, user_client, app):
    _set_name(app, "shifter@example.gov", "Regular")
    row = _row(app, "shifter@example.gov")
    html = admin_client.get("/admin/users").get_data(as_text=True)
    assert f'href="/admin/users/{row["id"]}/edit"' in html
    assert "needs full name" in html


def test_admin_edit_page_renders(admin_client, user_client, app):
    row = _row(app, "shifter@example.gov")
    html = admin_client.get(f"/admin/users/{row['id']}/edit").get_data(as_text=True)
    assert "Edit User" in html
    assert "shifter@example.gov" in html
    assert 'value="Regular Shifter"' in html
    assert 'name="role"' in html


def test_admin_edits_any_user(admin_client, user_client, app):
    sid = _seed_assignment(app, "Regular Shifter")
    row = _row(app, "shifter@example.gov")
    response = admin_client.post(f"/admin/users/{row['id']}/edit", data={
        "display_name": "Regina Shifter", "phone": "x5555", "institution": "Fermilab",
        "contact_email": "regina@example.gov", "mobile_phone": "+1 630 555 0100",
        "alt_contact_name": "", "alt_contact_phone": "", "chat_handle": "@regina",
        "timezone": "America/Chicago", "role": "user",
    })
    assert response.status_code == 302
    row = _row(app, "shifter@example.gov")
    assert row["name"] == "Regina Shifter" and row["name_custom"] == 1
    assert row["phone"] == "x5555" and row["chat_handle"] == "@regina"
    with app.app_context():
        assert store.get_assignments(sid)["n1"]["person"] == "Regina Shifter"
        contact = store.get_contact("Regina Shifter")
        assert contact["email"] == "regina@example.gov" and contact["phone"] == "x5555"
    # The admin-chosen name survives the user's next SSO login.
    with app.app_context():
        user = auth.upsert_oidc_user({"sub": "s9", "email": "shifter@example.gov", "name": "Regular Shifter"})
        assert user.name == "Regina Shifter"


def test_admin_edit_promotes_role(admin_client, user_client, app):
    row = _row(app, "shifter@example.gov")
    admin_client.post(f"/admin/users/{row['id']}/edit",
                      data={"display_name": "Regular Shifter", "role": "admin"})
    assert _row(app, "shifter@example.gov")["role"] == "admin"


def test_admin_edit_validates(admin_client, user_client, app):
    row = _row(app, "shifter@example.gov")
    for data in ({"display_name": "Reggie"}, {"display_name": "Regular Shifter", "contact_email": "bad"},
                 {"display_name": "mu2e-admin"}):
        response = admin_client.post(f"/admin/users/{row['id']}/edit", data=data)
        assert response.status_code == 400, data
    assert _row(app, "shifter@example.gov")["name"] == "Regular Shifter"


def test_admin_cannot_demote_last_admin(admin_client, app):
    row = _row(app, ADMIN_EMAIL)
    response = admin_client.post(f"/admin/users/{row['id']}/edit",
                                 data={"display_name": row["name"], "role": "user"})
    assert response.status_code == 400
    assert _row(app, ADMIN_EMAIL)["role"] == "admin"


def test_admin_edit_requires_admin(user_client, app):
    row = _row(app, ADMIN_EMAIL)
    assert user_client.get(f"/admin/users/{row['id']}/edit").status_code == 302
    response = user_client.post(f"/admin/users/{row['id']}/edit", data={"display_name": "Hax Or"})
    assert response.status_code == 302
    assert _row(app, ADMIN_EMAIL)["name"] != "Hax Or"


def test_admin_edit_unknown_user(admin_client):
    response = admin_client.get("/admin/users/99999/edit")
    assert response.status_code == 302
