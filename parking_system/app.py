"""Flask routes only: request handling, sessions and access control.

Business rules live in services.py; SQL setup lives in database.py;
HTML lives in templates/.

Run:   python app.py        ->  http://127.0.0.1:5000
Unlock a locked account:  flask --app app unlock-user attendant
"""
import os
import secrets
from datetime import datetime
from functools import wraps

import click
from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   session, url_for)

import database
import services
from services import ParkingError

app = Flask(__name__)
# Set SECRET_KEY in the environment for production. The fallback is random per
# start-up, which logs everyone out whenever the server restarts.
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["DB_PATH"] = database.DB_PATH


# ------------------------------------------------------------------------------
# Per-request DB connection
# ------------------------------------------------------------------------------
def get_db():
    if "db" not in g:
        g.db = database.get_connection(app.config["DB_PATH"])
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


# ------------------------------------------------------------------------------
# Access control decorators
# ------------------------------------------------------------------------------
def login_required(view):
    """Unauthenticated visitors are redirected to the login page."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapper


def role_required(role):
    """Only the given role may use the view; everyone else gets 403."""
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapper(*args, **kwargs):
            if session.get("role") != role:
                abort(403)
            return view(*args, **kwargs)
        return wrapper
    return decorator


# ------------------------------------------------------------------------------
# CSRF protection for every POST (simple per-session token)
# ------------------------------------------------------------------------------
def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def verify_csrf():
    if request.method == "POST":
        sent = request.form.get("_csrf", "")
        if not sent or not secrets.compare_digest(sent, session.get("_csrf", "")):
            abort(400, "Invalid or missing CSRF token.")


@app.after_request
def no_cache(response):
    # Stops the browser "Back" button showing protected pages after logout.
    response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(403)
def forbidden(_e):
    return render_template("error.html", code=403,
                           message="You do not have permission to do that."), 403


# ------------------------------------------------------------------------------
# Authentication routes
# ------------------------------------------------------------------------------
@app.route("/")
def index():
    return redirect(url_for("dashboard") if "user_id" in session else url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        try:
            user = services.validate_login(get_db(), username, password)
        except ParkingError as err:
            flash(str(err), "error")
            return render_template("login.html"), 401

        session.clear()                       # new session on login (prevents fixation)
        session["user_id"] = user["id"]
        session["username"] = user["username"]
        session["role"] = user["role"]
        return redirect(url_for("dashboard"))
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()                           # destroys the whole session
    flash("You have been logged out.", "info")
    return redirect(url_for("login"))


# ------------------------------------------------------------------------------
# Dashboards
# ------------------------------------------------------------------------------
@app.route("/dashboard")
@login_required
def dashboard():
    """Send each role to its own dashboard."""
    if session["role"] == "manager":
        return redirect(url_for("manager_dashboard"))
    return redirect(url_for("attendant_dashboard"))


@app.route("/attendant")
@role_required("attendant")
def attendant_dashboard():
    db = get_db()
    return render_template(
        "attendant_dashboard.html",
        summary=services.get_slot_summary(db),
        slots=services.get_all_slots(db),
        # Pre-fill the exit form when the attendant clicks "Exit" on a slot row
        exit_vehicle=request.args.get("exit_vehicle", ""),
        default_exit_time=datetime.now().strftime(services.TIME_FORMAT),
    )


@app.route("/manager")
@role_required("manager")
def manager_dashboard():
    db = get_db()
    now = datetime.now()
    return render_template(
        "manager_dashboard.html",
        vehicles=services.get_parked_vehicles(db, now),
        summary=services.get_slot_summary(db),
        amounts=services.get_live_amount_summary(db, now),
        slots=services.get_all_slots(db),
    )


@app.route("/manager/add-slot", methods=["POST"])
@role_required("manager")
def add_slot():
    try:
        slot_number = services.add_slot(
            get_db(),
            request.form.get("slot_number", ""),
            request.form.get("slot_type", ""),
        )
        flash(f"Slot {slot_number} added successfully.", "success")
    except ParkingError as err:
        flash(str(err), "error")
    return redirect(url_for("manager_dashboard"))


# ------------------------------------------------------------------------------
# Attendant operations (POST only, attendant role only)
# ------------------------------------------------------------------------------
@app.route("/entry", methods=["POST"])
@role_required("attendant")
def vehicle_entry():
    try:
        slot_number, entry_time = services.register_vehicle_entry(
            get_db(),
            request.form.get("vehicle_number", ""),
            request.form.get("vehicle_type", ""),
        )
        flash(f"Vehicle parked in slot {slot_number} at "
              f"{entry_time:%d %b %Y %H:%M}.", "success")
    except ParkingError as err:
        flash(str(err), "error")
    return redirect(url_for("attendant_dashboard"))


@app.route("/exit", methods=["POST"])
@role_required("attendant")
def vehicle_exit():
    try:
        exit_time = services.parse_datetime(request.form.get("exit_time", ""))
        receipt = services.register_vehicle_exit(
            get_db(), request.form.get("vehicle_number", ""), exit_time
        )
    except ParkingError as err:
        flash(str(err), "error")
        return redirect(url_for("attendant_dashboard"))
    return render_template("receipt.html", receipt=receipt)


# ------------------------------------------------------------------------------
# CLI helper
# ------------------------------------------------------------------------------
@app.cli.command("unlock-user")
@click.argument("username")
def unlock_user_command(username):
    """Unlock an account that was locked after failed logins."""
    db = database.get_connection(app.config["DB_PATH"])
    try:
        ok = services.unlock_user(db, username)
    finally:
        db.close()
    click.echo(f"Unlocked {username}." if ok else f"No such user: {username}")


database.init_db(app.config["DB_PATH"])

if __name__ == "__main__":
    app.run(debug=False)
