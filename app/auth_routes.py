# SPDX-FileCopyrightText: 2026 FermiForward Discovery Group, LLC
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import re
from functools import lru_cache

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_user, logout_user

from .auth import (
    PREVIEW_SESSION_KEY,
    PROFILE_FIELDS,
    ROLE_LABELS,
    ROLES,
    authenticate_local,
    admin_required,
    find_user_by_name,
    get_user,
    is_full_name,
    list_users,
    oidc_authorize_callback,
    oidc_authorize_redirect,
    oidc_enabled,
    set_display_name,
    update_user_contact,
    update_user_profile,
    update_user_role,
)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^[0-9+().\-/\s#xXext]*$")
_MAX_LEN = {"display_name": 120, "alt_contact_name": 120, "chat_handle": 100,
            "contact_email": 254, "institution": 200, "timezone": 64}
_PHONE_FIELDS = ("phone", "mobile_phone", "alt_contact_phone")


@lru_cache(maxsize=1)
def timezone_names() -> tuple:
    try:
        from zoneinfo import available_timezones
        return tuple(sorted(available_timezones()))
    except Exception:  # pragma: no cover - zoneinfo/tzdata unavailable
        return ()


def _valid_timezone(name: str) -> bool:
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(name)
        return True
    except Exception:
        return False


def _validate_profile(form: dict) -> list[str]:
    errors = []
    for field, value in form.items():
        limit = 64 if field in _PHONE_FIELDS else _MAX_LEN.get(field, 200)
        if len(value) > limit:
            errors.append(f"{field.replace('_', ' ').capitalize()} is longer than {limit} characters.")
    for field in _PHONE_FIELDS:
        if form.get(field) and not _PHONE_RE.match(form[field]):
            errors.append(f"{field.replace('_', ' ').capitalize()} may only contain digits, spaces, + ( ) - . / # and ext.")
    if form.get("contact_email") and not _EMAIL_RE.match(form["contact_email"]):
        errors.append("Contact email is not a valid email address.")
    if form.get("timezone") and not _valid_timezone(form["timezone"]):
        errors.append(f"Unknown timezone '{form['timezone']}'. Use an IANA name such as America/Chicago.")
    return errors


def _collab_member_for(user):
    """The user's collaboration directory record, if one matches."""
    from app import store

    return store.find_collab_member(
        user.name, emails=[user.email, getattr(user, "contact_email", "")]
    )


FULL_NAME_ERROR = "Display name must include both a first and a last name (for example 'Jane Doe')."


def _rename_user(user, new_name: str, acting_user_id: str | None = None) -> str | None:
    """Change *user*'s display name and rename their stored records.

    Used by /profile (the user themself) and the admin user editor. Returns an
    error message, or None on success. Blank reverts to the SSO name. SSO
    accounts must end up with a first and last name. Refuses names held by
    another account, or by a contact whose email is not one of the user's.
    """
    from app import preferences, store

    custom = True
    if not new_name:
        if not user.sso_name:
            return "Display name cannot be blank."
        new_name, custom = user.sso_name, False
    elif user.sso_name and new_name == user.sso_name:
        custom = False
    if user.auth_provider != "local" and not is_full_name(new_name):
        return FULL_NAME_ERROR
    if new_name == user.name:
        if custom != user.name_custom:
            set_display_name(user.get_id(), new_name, custom)
        return None

    other = find_user_by_name(new_name, exclude_id=user.get_id())
    if other:
        return f"The name '{new_name}' is already used by another account."
    if new_name.lower() != user.name.lower() and store.contact_name_conflict(
        new_name, {user.email, user.contact_email}
    ):
        return (f"The name '{new_name}' belongs to an existing contact with a different email. "
                "Ask an administrator to merge the records.")

    counts = store.rename_person(user.name, new_name)
    prefs = preferences.rename_submissions(user.name, new_name)
    set_display_name(user.get_id(), new_name, custom)
    current_app.logger.info(
        "user %s renamed %r -> %r by %s (assignments=%d contacts=%d preferences=%d)",
        user.get_id(), user.name, new_name, acting_user_id or user.get_id(),
        counts["assignments"], counts["contacts"], prefs,
    )
    return None


def _save_profile(user_id: str, form: dict, acting_user_id: str) -> list[str]:
    """Validate and store profile *form* (display name + contact fields) for
    *user_id*; mirrors the result into contacts. Returns error messages."""
    errors = _validate_profile(form)
    user = get_user(user_id)
    if user is None:
        return ["User not found."]
    if not errors and "display_name" in form:
        error = _rename_user(user, form["display_name"], acting_user_id)
        if error:
            errors.append(error)
    if errors:
        return errors
    fields = {k: v for k, v in form.items() if k != "display_name"}
    updated = update_user_profile(user_id, fields)
    if not updated:
        return ["Could not update the profile."]
    _sync_contact(updated)
    return []


_PROFILE_FORM_FIELDS = ("display_name", "phone", "institution") + PROFILE_FIELDS


def _sync_contact(user) -> None:
    """Mirror a user's account contact fields into the calendar contacts table."""
    from app import store

    store.upsert_contact(
        user.name,
        email=user.contact_address,
        phone=user.phone,
        institution=user.institution,
        replace=True,
        extra={k: getattr(user, k, "") for k in store.CONTACT_EXTRA_FIELDS},
    )

bp = Blueprint("auth", __name__)


@bp.route("/login")
def login():
    return render_template(
        "login.html",
        oidc_enabled=oidc_enabled(),
        show_admin_login=current_app.config.get("SHOW_ADMIN_LOGIN", False),
    )


@bp.route("/login/local", methods=["POST"])
def local_login():
    user = authenticate_local(
        request.form.get("email", ""),
        request.form.get("password", ""),
    )
    if not user or not user.is_admin:
        flash("Invalid administrator credentials.", "danger")
        return redirect(url_for("auth.login"))

    login_user(user)
    return redirect(request.args.get("next") or url_for("main.calendar_view"))


@bp.route("/login/oidc")
def oidc_login():
    if not oidc_enabled():
        flash("Fermilab SSO is not configured.", "warning")
        return redirect(url_for("auth.login"))
    return oidc_authorize_redirect()


@bp.route("/oidc/callback")
def oidc_callback():
    try:
        user = oidc_authorize_callback()
    except Exception as exc:
        flash(f"Fermilab SSO login failed: {exc}", "danger")
        return redirect(url_for("auth.login"))
    login_user(user)
    from flask import session
    return redirect(session.pop("oidc_next", None) or url_for("main.calendar_view"))


@bp.route("/logout", methods=["POST", "GET"])
def logout():
    logout_user()
    flash("You have been logged out.", "info")
    return redirect(url_for("auth.login"))


@bp.route("/profile", methods=["GET", "POST"])
def profile():
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login", next="/profile"))
    if request.method == "POST":
        form = {k: request.form.get(k, "").strip() for k in _PROFILE_FORM_FIELDS if k in request.form}
        errors = _save_profile(current_user.get_id(), form, current_user.get_id())
        if errors:
            for message in errors:
                flash(message, "danger")
            return render_template("profile.html", nav_active="profile", form=form,
                                   subject=get_user(current_user.get_id()),
                                   timezones=timezone_names(),
                                   collab_member=_collab_member_for(current_user)), 400
        flash("Profile updated.", "success")
        return redirect(url_for("auth.profile"))
    return render_template("profile.html", nav_active="profile", form=None, subject=current_user,
                           timezones=timezone_names(), collab_member=_collab_member_for(current_user))


def _safe_next(default_endpoint: str) -> str:
    """Local redirect target from the form, or the default page."""
    target = request.form.get("next", "")
    if target.startswith("/") and not target.startswith("//"):
        return target
    return url_for(default_endpoint)


@bp.route("/admin/preview", methods=["POST"])
@admin_required
def start_preview():
    role = request.form.get("role", "")
    if role not in ROLES or role == "admin":
        flash("Choose a non-administrator role to preview.", "danger")
        return redirect(_safe_next("main.welcome"))
    session[PREVIEW_SESSION_KEY] = role
    current_app.logger.info("user %s started role preview as %s", current_user.get_id(), role)
    flash(f"Previewing the site as {ROLE_LABELS[role]}.", "info")
    # Admin pages would bounce a previewing user, so land on the home page.
    return redirect(url_for("main.welcome"))


@bp.route("/preview/exit", methods=["POST"])
def exit_preview():
    if session.pop(PREVIEW_SESSION_KEY, None):
        current_app.logger.info("user %s ended role preview", current_user.get_id())
        flash("Role preview ended.", "info")
    return redirect(_safe_next("main.welcome"))


@bp.route("/admin/users")
@admin_required
def users():
    return render_template("admin_users.html", users=list_users())


@bp.route("/admin/users/<int:user_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_user(user_id: int):
    """Admin editor for any account: display name, contact/profile fields, role."""
    subject = get_user(str(user_id))
    if subject is None:
        flash("User not found.", "danger")
        return redirect(url_for("auth.users"))
    if request.method == "POST":
        form = {k: request.form.get(k, "").strip() for k in _PROFILE_FORM_FIELDS if k in request.form}
        role = request.form.get("role", "")
        errors = _save_profile(str(user_id), form, current_user.get_id())
        role_message = ""
        if not errors and role and role != subject.role:
            ok, role_message = update_user_role(str(user_id), role, current_user.get_id())
            if not ok:
                errors.append(role_message)
        if errors:
            for message in errors:
                flash(message, "danger")
            return render_template("profile.html", nav_active="users", form=form,
                                   subject=get_user(str(user_id)), admin_edit=True, roles=ROLES,
                                   role_labels=ROLE_LABELS, timezones=timezone_names(),
                                   collab_member=_collab_member_for(subject)), 400
        current_app.logger.info("admin %s edited user %s", current_user.get_id(), user_id)
        flash(f"Updated {subject.email}." + (f" {role_message}" if role_message else ""), "success")
        if str(user_id) == current_user.get_id() and role and role != "admin":
            logout_user()
            return redirect(url_for("auth.login"))
        return redirect(url_for("auth.users"))
    return render_template("profile.html", nav_active="users", form=None, subject=subject,
                           admin_edit=True, roles=ROLES, role_labels=ROLE_LABELS,
                           timezones=timezone_names(), collab_member=_collab_member_for(subject))


@bp.route("/admin/users/<int:user_id>/contact", methods=["POST"])
@admin_required
def update_contact(user_id: int):
    updated = update_user_contact(
        str(user_id),
        request.form.get("phone", ""),
        request.form.get("institution", ""),
    )
    if updated:
        _sync_contact(updated)
        flash(f"Updated contact info for {updated.email}.", "success")
    else:
        flash("User not found.", "danger")
    return redirect(url_for("auth.users"))


@bp.route("/admin/users/<int:user_id>/role", methods=["POST"])
@admin_required
def update_role(user_id: int):
    ok, message = update_user_role(
        str(user_id),
        request.form.get("role", ""),
        current_user.get_id(),
    )
    flash(message, "success" if ok else "danger")
    if str(user_id) == current_user.get_id() and request.form.get("role") != "admin":
        logout_user()
        return redirect(url_for("auth.login"))
    return redirect(url_for("auth.users"))
