from datetime import datetime
from pathlib import Path
import os
import sqlite3
from uuid import uuid4
import re
from flask import (
    Flask, abort, flash, g, redirect, render_template, request, session, url_for
)
from dotenv import load_dotenv
from supabase import AuthApiError, AuthRetryableError, Client, create_client

from translations import LANGUAGES, MESSAGES

load_dotenv()


def supabase_client() -> Client:
    """Create a fresh client for a Supabase request."""
    return create_client(
        os.environ["SUPABASE_URL"],
        os.environ["SUPABASE_PUBLISHABLE_KEY"],
    )


# Create the Flask application and configure where the SQLite file lives and
# how large an incoming request body is allowed to be (a small limit here since
# this app only accepts a short name + service selection).
app = Flask(__name__)
app.config["DATABASE"] = Path(app.instance_path) / "queue.sqlite3"
app.config["MAX_CONTENT_LENGTH"] = 4096

# Secret key signs the session cookie that remembers a logged-in barber.
# Set FLASK_SECRET_KEY in the environment for production; the fallback is only
# meant for local development.
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or os.urandom(32)

# The services a customer is allowed to pick. Used to validate form input.
SERVICES = ("haircut", "beard", "combo")

# Average minutes one client takes (a haircut runs about 25–30 min). Used to
# estimate the queue wait time shown on the home page gauge.
MINUTES_PER_CLIENT = 27

# Timestamps are stored as "YYYY-MM-DD HH:MM:SS" in the shop's local time. A
# single-location barbershop runs on wall-clock time, so the "today's line"
# boundary and the "joined at" display both use local time rather than UTC.
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"


def now_local():
    """Current local wall-clock time, truncated to whole seconds."""
    return datetime.now().replace(microsecond=0)


def today_str():
    """Today's local date as 'YYYY-MM-DD', used to scope the active queue."""
    return now_local().strftime("%Y-%m-%d")


def normalize_us_phone(raw):
    """Normalize user input to a 10-digit US phone as 'XXX-XXX-XXXX'.

    Strips everything but digits, tolerates a leading country code '1'
    (so '1-555-123-4567' works), and returns the dash-formatted string.
    Returns None if the result isn't a valid 10-digit US number, which the
    caller treats as a validation error. Storing one canonical format also
    makes the per-phone duplicate check reliable regardless of how the
    customer typed it.
    """

    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return None
    return f"{digits[0:3]}-{digits[3:6]}-{digits[6:10]}"


def waiting_count():
    """Count customers still waiting in *today's* line (not yet completed)."""
    return database().execute(
        "SELECT COUNT(*) FROM tickets "
        "WHERE completed = 0 AND date(created_at) = ?",
        (today_str(),),
    ).fetchone()[0]


def login_required(view):
    """Decorator that blocks a view unless the barber is logged in.

    If there's no `barber` flag in the session, redirect to the login page
    (remembering where they were headed via `?next=`) instead of running the
    view. Used to protect the dashboard and the "mark complete" action.
    """
    from functools import wraps

    @wraps(view)
    def wrapped(*args, **kwargs):
        """Check the session before passing the request to the protected view."""
        if not session.get("barber_id"):
            return redirect(url_for("login", next=request.path, lang=g.lang))
        return view(*args, **kwargs)

    return wrapped


@app.template_filter("ordinal")
def ordinal(number):
    """Jinja filter: turn a plain number into its ordinal word form.

    Example: 1 -> "1st", 2 -> "2nd", 3 -> "3rd", 4 -> "4th".
    The 11/12/13 range is special-cased because those always take "th"
    (11th, 12th, 13th) even though they end in 1, 2, 3.
    Used in the templates to display queue positions.
    """
    number = int(number)
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


@app.template_filter("dotcolor")
def dotcolor(value):
    """Jinja filter: turn any string (a ticket token) into a stable HSL color.

    Hashes the string to a hue in 0–359 so each customer gets a consistent,
    pseudo-random color for their queue dot (same token -> same color every
    refresh, even across server restarts). Saturation/lightness are fixed so
    the dots stay vivid and legible.
    """
    import hashlib

    digest = hashlib.md5(str(value).encode()).hexdigest()
    hue = int(digest, 16) % 360
    return f"hsl({hue}, 70%, 55%)"


@app.template_filter("clocktime")
def clocktime(value):
    """Jinja filter: format a stored 'YYYY-MM-DD HH:MM:SS' timestamp as a
    short local clock time like '2:14 PM'. Falls back to the raw value if it
    can't be parsed (e.g. a backfilled row with an unexpected format)."""
    if not value:
        return ""
    try:
        parsed = datetime.strptime(str(value), TIMESTAMP_FORMAT)
    except (ValueError, TypeError):
        return str(value)
    return parsed.strftime("%-I:%M %p")


def database():
    """Return the request-scoped SQLite connection, creating it on first use.

    The connection is cached on Flask's `g` object so the same connection is
    reused for the whole request. On first access it also ensures the instance
    folder exists and creates the `tickets` table if it isn't there yet.
    Rows come back as dict-like `sqlite3.Row` objects.
    """
    if "db" not in g:
        path = Path(app.config["DATABASE"])
        path.parent.mkdir(parents=True, exist_ok=True)
        g.db = sqlite3.connect(path)
        g.db.row_factory = sqlite3.Row
        g.db.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY,
                token TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                service TEXT NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                completed INTEGER NOT NULL DEFAULT 0
            )
        """)
        # Lightweight migrations for databases created by earlier versions.
        # Each added column is backfilled with a sensible default so existing
        # rows and in-flight queues keep working.
        columns = [row["name"] for row in g.db.execute("PRAGMA table_info(tickets)")]
        if "phone" not in columns:
            g.db.execute("ALTER TABLE tickets ADD COLUMN phone TEXT NOT NULL DEFAULT ''")
        if "created_at" not in columns:
            # Can't use a non-constant default in ALTER TABLE, so add the column
            # empty, then stamp existing rows with the current local time.
            g.db.execute("ALTER TABLE tickets ADD COLUMN created_at TEXT NOT NULL DEFAULT ''")
            g.db.execute(
                "UPDATE tickets SET created_at = datetime('now', 'localtime') "
                "WHERE created_at = ''"
            )
            g.db.commit()
    return g.db


@app.teardown_appcontext
def close_database(_error):
    """Close the SQLite connection at the end of each request.

    Flask calls this automatically when the application context tears down,
    so we never leak open database connections.
    """
    db = g.pop("db", None)
    if db is not None:
        db.close()


@app.before_request
def select_language():
    """Decide which language to use for this request and store it on `g.lang`.

    Priority order:
      1. An explicit `?lang=` query parameter, if it's a supported language.
      2. Otherwise fall back to the browser's Accept-Language header, picking
         the first supported language it lists.
      3. Default to English if nothing matches.
    Runs before every request so all views and templates can read `g.lang`.
    """
    requested = request.args.get("lang")
    if requested in LANGUAGES:
        g.lang = requested
        return

    g.lang = "en"
    for locale, quality in request.accept_languages:
        language = locale.lower().split("-", 1)[0]
        if quality > 0 and language in LANGUAGES:
            g.lang = language
            break


def page(template, **context):
    """Render a template with the shared context every page needs.

    Injects the translated message dictionary for the current language (`t`)
    and the list of available `languages`, then merges in any extra context
    passed by the caller. Keeps the individual views from repeating this setup.
    """
    return render_template(
        template, t=MESSAGES[g.lang], languages=LANGUAGES, **context
    )


@app.route("/", methods=["GET", "POST"])
def join():
    """Customer check-in page (the home route).

    GET  -> show the empty join form.
    POST -> validate the submitted name and service. On bad input, re-render
            the form with an error and a 400 status. On success, create a new
            ticket with a unique token and redirect the customer to their
            ticket page (303 so a refresh doesn't resubmit the form).
    """
    if request.method == "GET":
        count = waiting_count()
        return page(
            "join.html",
            services=SERVICES,
            waiting=count,
            wait_minutes=count * MINUTES_PER_CLIENT,
            per_client=MINUTES_PER_CLIENT,
        )

    name = request.form.get("name", "").strip()
    # Phone number so the barber can text the customer when it's their turn.
    # Required; normalized to a canonical US 'XXX-XXX-XXXX' format so the stored
    # value is consistent and the per-phone duplicate check is reliable.
    phone_raw = request.form.get("phone", "").strip()[:30]
    phone = normalize_us_phone(phone_raw)
    # The optional "Haircut request" note is stored in the existing `service`
    # column. It may be empty — customers can join without specifying anything.
    note = request.form.get("note", "").strip()[:300]
    if not 1 <= len(name) <= 60 or phone is None:
        count = waiting_count()
        return page(
            "join.html",
            services=SERVICES,
            name=name,
            phone=phone_raw,
            note=note,
            waiting=count,
            wait_minutes=count * MINUTES_PER_CLIENT,
            per_client=MINUTES_PER_CLIENT,
            error=True,
        ), 400

    db = database()

    # Repeat-join guard #1 (cookie/session): if this browser already created a
    # ticket today that is still waiting, send them back to it instead of
    # making a duplicate. The token is kept in the signed session cookie.
    existing_token = session.get("ticket")
    if existing_token:
        active = db.execute(
            "SELECT token FROM tickets "
            "WHERE token = ? AND completed = 0 AND date(created_at) = ?",
            (existing_token, today_str()),
        ).fetchone()
        if active:
            return redirect(url_for("ticket", token=existing_token, lang=g.lang), code=303)

    # Repeat-join guard #2 (phone): block a second active ticket in today's
    # line from the same phone number, even from a different browser. Reuse the
    # existing waiting ticket if one is found.
    duplicate = db.execute(
        "SELECT token FROM tickets "
        "WHERE phone = ? AND completed = 0 AND date(created_at) = ? "
        "ORDER BY id LIMIT 1",
        (phone, today_str()),
    ).fetchone()
    if duplicate:
        session["ticket"] = duplicate["token"]
        return redirect(url_for("ticket", token=duplicate["token"], lang=g.lang), code=303)

    token = uuid4().hex
    created_at = now_local().strftime(TIMESTAMP_FORMAT)
    with db:
        db.execute(
            "INSERT INTO tickets (token, name, service, phone, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (token, name, note, phone, created_at),
        )
    # Remember this ticket in the session so refreshes/resubmits don't pile up.
    session["ticket"] = token
    return redirect(url_for("ticket", token=token, lang=g.lang), code=303)


@app.get("/ticket/<token>")
def ticket(token):
    """Show a single customer's ticket, their position, and the full queue.

    Looks up the ticket by its token and counts how many not-yet-completed
    tickets were created before it (`ahead`) — that number plus one is the
    customer's place in line. Returns 404 if the token is unknown.

    Also builds the full waiting queue for display. For privacy, the real name
    is ONLY included for the viewer's own entry; every other entry's name is
    censored on the server (replaced with "Customer N") so other people's names
    never reach the browser at all. Each entry carries its token so the
    template can render a stable colored dot.
    """
    db = database()
    today = today_str()
    entry = db.execute("""
        SELECT id, name, service, created_at, completed,
            (SELECT COUNT(*) FROM tickets AS earlier
             WHERE earlier.id < current.id AND earlier.completed = 0
               AND date(earlier.created_at) = ?) AS ahead
        FROM tickets AS current
        WHERE token = ?
    """, (today, token)).fetchone()
    if entry is None:
        abort(404)

    # Full waiting line for today, in order. Build a privacy-safe view: keep the
    # real name only for this viewer's row, censor all others before sending.
    rows = db.execute("""
        SELECT id, token, name FROM tickets
        WHERE completed = 0 AND date(created_at) = ? ORDER BY id
    """, (today,)).fetchall()
    queue = []
    for position, row in enumerate(rows, start=1):
        is_me = row["id"] == entry["id"]
        queue.append({
            "token": row["token"],
            "position": position,
            "is_me": is_me,
            "name": row["name"] if is_me else None,
        })

    # Visibility of status: give the customer a concrete wait estimate derived
    # from how many people are ahead of them, and a timestamp so they can see
    # the page is live. `ahead` is 0 when they're next.
    wait_minutes = entry["ahead"] * MINUTES_PER_CLIENT
    updated_at = now_local().strftime("%-I:%M %p")
    return page(
        "ticket.html",
        entry=entry,
        queue=queue,
        wait_minutes=wait_minutes,
        updated_at=updated_at,
    )


@app.get("/queue")
def public_queue():
    """Public, anonymous view of the whole waiting line.

    Anyone can open this (no ticket, no login) to see how long the line is.
    For privacy, NO real names are sent to the browser — every entry is shown
    as a censored placeholder with just its position and colored dot. Also
    shows the estimated wait time so walk-ins can decide whether to come in.
    """
    db = database()
    rows = db.execute("""
        SELECT token FROM tickets
        WHERE completed = 0 AND date(created_at) = ? ORDER BY id
    """, (today_str(),)).fetchall()
    queue = [
        {"token": row["token"], "position": position}
        for position, row in enumerate(rows, start=1)
    ]
    count = len(queue)
    return page(
        "queue.html",
        queue=queue,
        waiting=count,
        wait_minutes=count * MINUTES_PER_CLIENT,
        updated_at=now_local().strftime("%-I:%M %p"),
    )


@app.route("/barber/login", methods=["GET", "POST"])
def login():
    """Verify a barber's username and password and remember their Auth ID."""
    if session.get("barber_id"):
        return redirect(url_for("barber", lang=g.lang), code=303)

    if request.method == "GET":
        return page("login.html")

    username = request.form.get("username", "").strip().lower()
    password = request.form.get("password", "")
    if not re.fullmatch(r"[a-z0-9_]{3,30}", username) or not password:
        return page("login.html", error="login_error", username=username), 401

    auth_domain = os.getenv("BARBER_AUTH_DOMAIN")
    if not all((auth_domain, os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_PUBLISHABLE_KEY"))):
        return page("login.html", error="login_unavailable", username=username), 503

    try:
        result = supabase_client().auth.sign_in_with_password({
            "email": f"{username}@{auth_domain}",
            "password": password,
        })
    except AuthRetryableError:
        return page("login.html", error="login_unavailable", username=username), 503
    except AuthApiError:
        return page("login.html", error="login_error", username=username), 401

    if not result.user or (result.user.app_metadata or {}).get("barber_username") != username:
        return page("login.html", error="login_error", username=username), 401

    full_name = (result.user.user_metadata or {}).get("full_name")
    session["barber_full_name"] = full_name.strip()[:60] if isinstance(full_name, str) else ""
    session["barber_username"] = username
    session["barber_id"] = result.user.id
    return redirect(url_for("barber", lang=g.lang), code=303)


@app.route("/barber/signup", methods=["GET", "POST"])
def signup():
    """Show the signup form on GET and check the two passwords on POST.

    Invalid submissions return status 400 and refill the non-password fields.
    Valid submissions show the preview notice. Account creation is still pending.
    """
    if session.get("barber_id"):
        return redirect(url_for("barber", lang=g.lang), code=303)

    if request.method == "POST":
        # Keep the entered values so the form repopulates; nothing is persisted.
        form = {
            key: request.form.get(key, "")
            for key in (
                "full_name","username", "display_name", "slug",
                "business_phone", "show_business_phone", "cashapp_tag", "zelle_handle",
            )
        }
        # Normalize the username before checking it or refilling the form.
        form["username"] = form["username"].strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{3,30}", form["username"]):
            return page("signup.html", form=form, signup_error="invalid_username"), 400

        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(password) < 8:
            return page("signup.html", form=form, signup_error="password_too_short"), 400
        if password != confirm_password:
            return page("signup.html", form=form, signup_error="password_mismatch"), 400
        username = form["username"]
        project_url = os.getenv("SUPABASE_URL")
        secret_key = os.getenv("SUPABASE_SECRET_KEY")
        auth_domain = os.getenv("BARBER_AUTH_DOMAIN")
        if not all((project_url, secret_key, auth_domain)):
            app.logger.error("Barber signup configuration is incomplete.")
            return page("signup.html", form=form, account_error="Signup is temporarily unavailable."), 503

        admin = create_client(project_url, secret_key)

        try:
            admin.auth.admin.create_user({
                "email": f"{username}@{auth_domain}",
                "password": password,
                "email_confirm": True,
                "user_metadata": {"full_name": form["full_name"].strip()[:60]},
                "app_metadata": {"barber_username": username},
            })
        except AuthApiError:
            return page(
                "signup.html",
                form=form,
                account_error="Could not create this account. Try again or choose another username.",
            ), 400

        return redirect(url_for("login", lang=g.lang), code=303)

    return page("signup.html", form={})


@app.route("/barber/profile/name", methods=["GET", "POST"])
@login_required
def barber_profile_name():
    """Let an existing barber supply the name older signups did not store."""
    if session.get("barber_full_name"):
        return redirect(url_for("barber", lang=g.lang), code=303)
    if request.method == "GET":
        return page("profile_name.html")

    name = request.form.get("full_name", "").strip()
    if not 1 <= len(name) <= 60:
        return page("profile_name.html", error="name_invalid"), 400
    project_url = os.getenv("SUPABASE_URL")
    secret = os.getenv("SUPABASE_SECRET_KEY")
    if not project_url or not secret:
        return page("profile_name.html", error="name_unavailable"), 503
    try:
        admin = create_client(project_url, secret)
        admin.auth.admin.update_user_by_id(
            session["barber_id"], {"user_metadata": {"full_name": name}}
        )
    except (AuthApiError, AuthRetryableError):
        return page("profile_name.html", error="name_unavailable"), 503
    session["barber_full_name"] = name
    return redirect(url_for("barber", lang=g.lang), code=303)


@app.post("/barber/logout")
def logout():
    """Log the barber out by clearing the session flag, then go to login."""
    session.pop("barber_full_name", None)
    session.pop("barber_username", None)
    session.pop("barber_id", None)
    session.pop("last_completed", None)
    return redirect(url_for("login", lang=g.lang), code=303)


@app.get("/barber")
@login_required
def barber():
    """Barber dashboard: list everyone still waiting, in arrival order.

    Protected by @login_required. Selects all tickets that haven't been
    completed yet, ordered by id (the order they joined), and hands them to
    the template to render the queue.
    """
    entries = database().execute("""
        SELECT token, name, service, phone, created_at
        FROM tickets WHERE completed = 0 AND date(created_at) = ? ORDER BY id
    """, (today_str(),)).fetchall()

    # Offer an "undo" for the most recent completion, but only while it's still
    # from today and still marked done (so a stale session token is ignored).
    undo_entry = None
    last_token = session.get("last_completed")
    if last_token:
        undo_entry = database().execute(
            "SELECT token, name FROM tickets "
            "WHERE token = ? AND completed = 1 AND date(created_at) = ?",
            (last_token, today_str()),
        ).fetchone()
        if undo_entry is None:
            session.pop("last_completed", None)

    updated_at = now_local().strftime("%-I:%M %p")
    return page(
        "barber.html",
        entries=entries,
        undo_entry=undo_entry,
        updated_at=updated_at,
    )


@app.post("/barber/complete/<token>")
@login_required
def complete(token):
    """Mark a ticket as completed, then return to the barber dashboard.

    Protected by @login_required. Triggered when the barber presses the finish
    button on a customer. Flips the ticket's `completed` flag to 1 (which
    removes it from the waiting queue) and remembers the token so the dashboard
    can offer a brief "undo" in case of a mis-tap. Redirects back to /barber
    (303 to avoid resubmitting on refresh).
    """
    db = database()
    with db:
        db.execute("UPDATE tickets SET completed = 1 WHERE token = ?", (token,))
    # Remember the last completion so the dashboard can show an undo prompt.
    session["last_completed"] = token
    return redirect(url_for("barber", lang=g.lang), code=303)


@app.post("/barber/clear")
@login_required
def clear_queue():
    """Clear today's entire waiting line in one action.

    Protected by @login_required. Marks every not-yet-completed ticket from
    today as completed, which empties the dashboard queue. Scoped to today's
    tickets so older history is untouched. Clears any pending single-ticket
    undo prompt (it no longer makes sense once the whole line is cleared) and
    returns to the dashboard (303 to avoid resubmitting on refresh).
    """
    db = database()
    with db:
        db.execute(
            "UPDATE tickets SET completed = 1 "
            "WHERE completed = 0 AND date(created_at) = ?",
            (today_str(),),
        )
    session.pop("last_completed", None)
    return redirect(url_for("barber", lang=g.lang), code=303)


@app.post("/barber/undo/<token>")
@login_required
def undo_complete(token):
    """Reverse a completion (recover from a mis-tap), putting the customer back
    in the waiting line. Only today's tickets are eligible so old history can't
    be resurrected. Clears the undo prompt and returns to the dashboard."""
    db = database()
    with db:
        db.execute(
            "UPDATE tickets SET completed = 0 "
            "WHERE token = ? AND date(created_at) = ?",
            (token, today_str()),
        )
    session.pop("last_completed", None)
    return redirect(url_for("barber", lang=g.lang), code=303)


@app.after_request
def prevent_queue_caching(response):
    """Stop browsers from caching dynamic pages so positions stay current.

    Adds a `Cache-Control: no-store` header to every non-static response, so a
    customer or barber always sees the live queue state instead of a stale
    cached copy. Static assets (CSS) are left cacheable.
    """
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
    return response
