import re
import secrets
from functools import wraps

import click
from flask import Blueprint, abort, current_app, g, redirect, render_template, request, session, url_for
from sqlalchemy import select
from werkzeug.security import check_password_hash, generate_password_hash

from models import Assignment, User, database

bp = Blueprint("auth", __name__)
MACHINE_PATTERN = re.compile(r"[A-Z0-9_-]{1,32}")
DUMMY_PASSWORD = generate_password_hash(secrets.token_hex(20))


def machine_id(value):
    normalized = value.strip().upper() if isinstance(value, str) else ""
    return normalized if MACHINE_PATTERN.fullmatch(normalized) else None


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def verify_csrf():
    expected = session.get("csrf")
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf", "")
    if not expected or not secrets.compare_digest(expected.encode(), supplied.encode()):
        abort(400, "Form expired. Reload the page and try again.")


@bp.before_app_request
def load_user():
    g.user = None
    g.machines = set()
    if username := session.get("username"):
        with database() as db:
            g.user = db.get(User, username)
            if g.user:
                g.machines = set(db.scalars(select(Assignment.machine_id)
                                            .where(Assignment.username == username)))


def signed_in(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.user:
            if request.path.startswith("/api/"):
                abort(401, "Sign in to access camera controls and research data.")
            return redirect(url_for("auth.login"))
        if request.method == "POST":
            verify_csrf()
        return view(*args, **kwargs)
    return wrapped


def assigned(machine):
    if machine not in g.machines:
        abort(404, "Machine or record unavailable.")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("home"))
    if request.method == "POST":
        verify_csrf()
        username = request.form.get("username", "").strip().lower()[:80]
        password = request.form.get("password", "")
        with database() as db:
            user = db.get(User, username)
        password_hash = user.password_hash if user else DUMMY_PASSWORD
        if len(password) <= 256 and check_password_hash(password_hash, password) and user:
            session.clear()
            session["username"] = user.username
            session.permanent = True
            return redirect(url_for("home"))
        return render_template("login.html", error="Check your username and password."), 401
    return render_template("login.html")


@bp.post("/logout")
@signed_in
def logout():
    session.clear()
    return redirect(url_for("home"))


@bp.cli.command("create-user")
@click.argument("username")
@click.option("--role", type=click.Choice(["researcher", "technician"]), default="researcher")
@click.option("--machine", "machines", multiple=True, required=True)
@click.password_option()
def create_user(username, role, machines, password):
    """Create a researcher or technician and assign one or more machines."""
    if current_app.config["REQUIRE_PERSISTENT_RESEARCH"] and not current_app.config["DATABASE_URL"]:
        raise click.ClickException("Set a persistent DATABASE_URL before creating workspace accounts.")
    username = username.strip().lower()
    normalized = {machine_id(value) for value in machines}
    if not re.fullmatch(r"[a-z0-9_.@-]{1,80}", username) or None in normalized:
        raise click.ClickException("Invalid username or Machine ID.")
    if not 12 <= len(password) <= 256:
        raise click.ClickException("Use a password between 12 and 256 characters.")
    with database() as db:
        if db.get(User, username):
            raise click.ClickException("This username already exists.")
        db.add(User(username=username, role=role, password_hash=generate_password_hash(password)))
        db.flush()
        db.add_all(Assignment(username=username, machine_id=machine) for machine in sorted(normalized))
    click.echo(f"Created {role} {username} for {', '.join(sorted(normalized))}.")


@bp.cli.command("assign-machine")
@click.argument("username")
@click.argument("machine")
def assign_machine(username, machine):
    """Assign an existing account another machine."""
    username = username.strip().lower()
    machine = machine_id(machine)
    with database() as db:
        if not machine or not db.get(User, username):
            raise click.ClickException("Unknown account or invalid Machine ID.")
        if not db.get(Assignment, (username, machine)):
            db.add(Assignment(username=username, machine_id=machine))
    click.echo(f"Assigned {machine} to {username}.")
