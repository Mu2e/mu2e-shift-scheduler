# Mu2e Shift Scheduler

## Project Overview

Operations shift scheduler for the Mu2e experiment: collaborators submit
ranked shift preferences through a Flask web app, an ILP optimizer
(PuLP + CBC) assigns people to shifts under per-person point constraints, and
the results are published on a taxonomy-tabbed calendar. Schedules are stored
under global names with classifications ("General Shifts", "Run Coordinators",
"Oncall DAQ Experts") in SQLite, with block CSVs as the interchange format.
Production runs on Fermilab OKD at https://mu2e-shifts.fnal.gov (test instance
https://mu2e-okd-test.fnal.gov).

## Setup and Running

```bash
./bootstrap.sh --admin-password <pass>      # venv + deps + tests + start server
./scripts/start-mu2e-shift-scheduler        # (re)start; --prod for gunicorn
./scripts/stop-mu2e-shift-scheduler         # stop
```

Dev server: http://127.0.0.1:8001, local admin login `mu2e-admin@fnal.gov` /
the seeded password (form shown when `SHOW_ADMIN_LOGIN=1`). Windows
counterparts: `bootstrap.ps1`, `scripts/*.ps1`. Deployment:
`scripts/deploy-okd.sh` (see `man/deploy-okd.1` and `docs/OKD-Deployment.md`).
Configuration precedence: command line > environment > `.env` > `config/config.yaml` > defaults.

## Architecture

- `scheduler/` — pure logic, no Flask: `loader.py` (CSV/YAML parsing,
  `Shift`/`Person`, points defaults), `solver.py` (two-pass ILP,
  `InfeasibleError`), `blocks.py` (multi-day expansion `expand_shift_days`,
  Shift Setup generation `BlockSpec`/`ShiftSpec`/`generate_schedule_rows`,
  block-CSV serialization), `exporter.py` (CSV/JSON export, stats).
- `app/` — Flask blueprints: `routes.py` (calendar, named schedules, solve,
  results, files API), `admin_routes.py` (`/admin`: shift setup, taxonomy,
  settings, API tokens), `api_routes.py` (`/api/v1`: bearer-token JSON API —
  `on-duty`, `classifications`, `schedules`; the login guard in `auth.py`
  skips the `api.` blueprint and `token_required` returns 401 JSON instead), `preferences.py` (collects preferences for the admin-selected
  stored schedule — `settings.preferences_schedule_id` — falling back to the
  legacy `PREFERENCES_SHIFTS_CSV` file when unset), `auth_routes.py` + `auth.py` (flask-login,
  Fermilab OIDC, stdlib-sqlite3 users DB, global login requirement),
  `store.py` (ALL app SQLite persistence — schedules, shifts, assignments,
  classifications, settings, contacts; WAL; single-replica constraint),
  `calendar_data.py` (view payloads). Templates in `app/templates/`
  (Jinja2 + Bootstrap 5 CDN, shared macros in `_components.html`), one shared
  vanilla-JS file `app/static/js/mu2e.js`.
- Solver runs synchronously inside `POST /solve`; in-flight results live in
  tempfiles referenced by `session["results_path"]` (per-pod, ephemeral —
  durable persistence is saving to a named schedule or a DATA_DIR JSON).
- Storage: `CSV_DIR` (schedule CSVs, PVC `/app/csv`), `DATA_DIR` (result
  JSONs, `users.sqlite`, `app.sqlite`, PVC `/app/data`).
- Entry points: `run.py` (dev), `wsgi.py` (gunicorn), `cli.py`
  (`mu2e-shift-scheduler solve|serve` console script).

## Configuration Schema (`config/config.yaml`)

```yaml
global:
  target_points_per_person: 2.0   # soft target (deviation penalized)
  min_points_per_person: 1.0      # hard bounds
  max_points_per_person: 4.0
  pass2_min_points_per_person: 0.0  # relaxed bounds for the second pass
  pass2_max_points_per_person: 2.0
shift_points:                     # defaults when shifts CSV has no points col
  default: 1.0
  night: 2.0
  night_start: "20:00"            # night window (wraps midnight)
  night_end: "08:00"
alpha: 1.0                        # preference-vs-fairness tradeoff
overrides: []                     # [{name, min, max, target}] per person
web: {host: "127.0.0.1", port: 8001, debug: false}
```

Instance settings (env or `.env`, see `.env.example`): `CSV_DIR`, `DATA_DIR`,
`AUTH_DB_PATH`, `APP_DB_PATH`, `PREFERENCES_SHIFTS_CSV`, `PREFERENCES_JSON`,
`OIDC_*`, `MU2E_INITIAL_ADMIN_*`, `SHOW_ADMIN_LOGIN`, `SESSION_COOKIE_SECURE`.

## Testing

```bash
venv/bin/python -m pytest tests/     # pytest config in pyproject.toml
```

`tests/conftest.py` builds an isolated app (tmp dirs, seeded admin,
`admin_client`/`user_client` fixtures). Suites: `test_blocks.py`,
`test_generate.py`, `test_store.py`, `test_loader.py`, `test_solver.py`,
`test_routes_{files,calendar,schedules}.py`, `test_signup.py`. Keep every new route/module
covered; page-render smoke tests catch template `url_for` breakage.

## Conventions

- People CSV headers `name`, `institution`, `email`, `phone` are reserved;
  all other columns are ordered preferences.
- Block CSV format: `shift_id, schedule_name, week, block_number, block_name,
  block_type, days, date, date_end, start_time, end_time, shift_type, points`.
- Person string `""`/`UNASSIGNED` renders as "Empty" on calendars.
- All app SQL stays in `app/store.py` (Postgres-compatible `ON CONFLICT`);
  auth SQL stays in `app/auth.py`.
- API tokens live in `app.sqlite` (`api_tokens`), hashed with SHA-256; the
  plaintext is shown once via the session. `store.on_duty(at)` is the single
  "who is on now" query: half-open intervals, midnight wrap when
  `end_time <= start_time`, multi-day blocks via `expand_shift_days`.
- Default taxonomy now has four entries; "Oncall Cryo Experts" was added
  (2026-11-06) so the bulletin board's Cryo On-Call line has a source.
- New scripts get a man page in `man/` (`.1`, groff) and support `--help`.
- `/profile` is self-service: display name, contact email override, office/mobile
  phone, institution, chat handle, timezone, alternate contact (`auth.PROFILE_FIELDS`,
  mirrored to `contacts` via `store.CONTACT_EXTRA_FIELDS`). A display-name change
  renames `assignments.person`, the `contacts` row, and preference submissions
  (`store.rename_person`, `preferences.rename_submissions`); `email_log` and saved
  result JSONs are left as historical records. `users.name_custom=1` stops SSO
  logins overwriting the chosen name; `users.sso_name` holds the provider name.
- Display names must be full names (first + last, `auth.is_full_name`) for SSO
  accounts; local accounts (seeded admin) are exempt. SSO logins derive the name
  via `auth.sso_display_name`: `name` claim > `given_name`+`family_name` >
  collaboration directory (email / FNAL username); a non-custom name that changes
  on login cascades through `store.rename_person`/`preferences.rename_submissions`
  unless it collides with another account or a foreign contact. Incomplete names
  get a banner and a "needs full name" badge on `/admin/users`.
- Admin user editor: `GET|POST /admin/users/<id>/edit` (`auth_routes.edit_user`)
  reuses `profile.html` with `subject`/`admin_edit`; name, profile fields and role
  go through the same `_save_profile`/`_rename_user` path as `/profile`. An
  admin-set name is `name_custom=1`, so SSO logins keep it.
- Role preview: admins `POST /admin/preview role=<role>` to act as a lower role
  for the session (`session["preview_role"]`). `auth.load_user` applies it via
  `User.apply_preview`, so `role`/`is_admin`/`admin_required` all see the
  previewed role while `real_role` keeps the stored one. `POST /preview/exit`
  (no admin check) clears it; login/logout signals also clear it. Roles are
  `auth.ROLES`; add new roles there and in `ROLE_LABELS`.
- Shift self-signup: `app/signup.py` (blueprint `signup`: `/signup`,
  `POST /signup/claim` with `scope=shift|block`, `POST /signup/release`,
  admin `POST /signup/schedules/<id>/toggle`; config `signup:` via
  `resolve_config`, stored in `app.config["SIGNUP"]`). Identity =
  `current_user.name` (+ aliases: SSO name, matched directory name);
  contact fields profile > collaboration directory. SQL in `store.py`:
  `claim_shifts` / `release_shift` run in `BEGIN IMMEDIATE` with a
  conditional upsert (`DO UPDATE ... WHERE person empty`), raise
  `SignupConflict`; overlap check uses `store.shift_intervals` (shared with
  `on_duty`). A "block" is the shifts sharing `(week, block_number, date,
  date_end)` (`store.block_key`). `assignments.source` = solver|admin|signup;
  `schedules.signup_open`; audit in `signup_log`. Shift times compare against
  naive local `API_TIMEZONE` now. Calendar entries get `entry["signup"]` from
  `signup.annotate_calendar`, rendered as `data-can-*` attributes.
- Look and feel follows mu2e-collaboration (teal `#0f766e` primary, blue
  `#2563eb` accent, slate ink/borders): `app/static/css/mu2e-theme.css`
  overrides Bootstrap 5.3 CSS variables; use `var(--mu2e-*)` tokens, not hex,
  in templates.
- Collaboration directory: `app/collab.py` (stdlib HTTP client + sync; config
  via `resolve_config`, stored in `app.config["COLLAB"]`) reads
  mu2e-collaboration.fnal.gov `/api/v1/users/` (GET only, `schema_version` 1,
  incremental `updated_since`, phones from `?detail=full` with an admin-owned
  token) into `collab_members` (SQL in `store.py`). It is the lowest-precedence
  contact source: `get_contact` fills blanks, `list_people_names` adds
  unmatched assignable members, `resolve_reminder_email` falls back to it.
  Matching: email > FNAL username > `person_match_key` (first+last, ambiguous =
  no match). Periodic daemon-thread sync uses a SQLite lease
  (`acquire_collab_lease`) so one gunicorn worker syncs. CLI: `collab-sync`.
  Token file `mu2e-collaboration-api-access-token` is gitignored; never log it.
