# SPDX-FileCopyrightText: 2026 FermiForward Discovery Group, LLC
# SPDX-License-Identifier: Apache-2.0
import os
from pathlib import Path
from typing import Optional

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix


def _read_secret_env(name: str, file_name: str) -> str:
    path = os.environ.get(file_name, "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return os.environ.get(name, "").strip()


def create_app(
    config_path: str = "config/config.yaml",
    preferences_shifts_csv: Optional[str] = None,
    preferences_json: str = "preferences.json",
    signup_overrides: Optional[dict] = None,
) -> Flask:
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)
    app.secret_key = os.environ.get(
        "FLASK_SECRET_KEY",
        "mu2e-shift-scheduler-change-in-production",
    )
    app.config["PREFERRED_URL_SCHEME"] = os.environ.get("PREFERRED_URL_SCHEME", "https")
    app.config["MAX_CONTENT_LENGTH"] = int(
        os.environ.get("MAX_CONTENT_LENGTH", 16 * 1024 * 1024)
    )
    app.config["SCHEDULER_CONFIG"] = os.environ.get(
        "SCHEDULER_CONFIG",
        config_path,
    )
    app.config["PREFERENCES_SHIFTS_CSV"] = os.environ.get(
        "PREFERENCES_SHIFTS_CSV",
        preferences_shifts_csv or "",
    )
    app.config["PREFERENCES_JSON"] = os.environ.get(
        "PREFERENCES_JSON",
        preferences_json,
    )
    app.config["CSV_DIR"] = os.environ.get(
        "CSV_DIR",
        str(Path(app.config["PREFERENCES_SHIFTS_CSV"]).parent)
        if app.config["PREFERENCES_SHIFTS_CSV"]
        else "csv",
    )
    app.config["DATA_DIR"] = os.environ.get("DATA_DIR", "data")
    app.config["AUTH_DB_PATH"] = os.environ.get("AUTH_DB_PATH", "data/users.sqlite")
    app.config["APP_DB_PATH"] = os.environ.get(
        "APP_DB_PATH",
        str(Path(app.config["DATA_DIR"]) / "app.sqlite"),
    )
    app.config["OIDC_PROVIDER_URL"] = os.environ.get("OIDC_PROVIDER_URL", "").strip()
    app.config["OIDC_CLIENT_ID"] = os.environ.get("OIDC_CLIENT_ID", "").strip()
    app.config["OIDC_CLIENT_SECRET"] = _read_secret_env(
        "OIDC_CLIENT_SECRET",
        "OIDC_CLIENT_SECRET_FILE",
    )
    app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", "0") == "1"
    app.config["SHOW_ADMIN_LOGIN"] = os.environ.get("SHOW_ADMIN_LOGIN", "0") == "1"
    # Outgoing reminder email (SMTP_HOST empty disables sending)
    app.config["SMTP_HOST"] = os.environ.get("SMTP_HOST", "").strip()
    app.config["SMTP_PORT"] = int(os.environ.get("SMTP_PORT", "25"))
    app.config["SMTP_FROM"] = os.environ.get("SMTP_FROM", "mu2e-shifts@fnal.gov").strip()
    app.config["SMTP_STARTTLS"] = os.environ.get("SMTP_STARTTLS", "0") == "1"
    app.config["API_TIMEZONE"] = os.environ.get("API_TIMEZONE", "America/Chicago").strip()

    from .routes import bp
    app.register_blueprint(bp)

    from .preferences import bp as pref_bp
    app.register_blueprint(pref_bp)

    from .admin_routes import bp as admin_bp
    app.register_blueprint(admin_bp)

    from .api_routes import bp as api_bp
    app.register_blueprint(api_bp)

    # Shift self-signup (config: defaults < config.yaml < env < CLI overrides)
    from . import signup
    app.register_blueprint(signup.bp)
    app.config["SIGNUP"] = signup.resolve_config(
        signup.load_yaml_section(app.config["SCHEDULER_CONFIG"]), overrides=signup_overrides
    )

    from .auth import init_auth_db, init_login, seed_admin
    from .auth_routes import bp as auth_bp
    app.register_blueprint(auth_bp)
    init_auth_db(app)
    seed_admin(app)
    init_login(app)

    from .store import init_app_db
    init_app_db(app)

    # Collaboration directory sync (enabled when a token is configured).
    from . import collab
    app.config["COLLAB"] = collab.resolve_config(
        collab.load_yaml_section(app.config["SCHEDULER_CONFIG"])
    )
    collab.start_background_sync(app)

    return app
