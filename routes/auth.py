import re
import secrets
from functools import wraps
from hashlib import sha256
from time import time

import click
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from models import AccessRequest, Assignment, Controller, Device, GlobalMachineAccess, User, database

bp = Blueprint("auth", __name__)
MACHINE_PATTERN = re.compile(r"[A-Z0-9_-]{1,32}")
USERNAME_PATTERN = re.compile(r"[a-z0-9_.@-]{1,80}")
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
    g.global_machine_access = False
    if username := session.get("username"):
        with database() as db:
            user = db.get(User, username)
            if not user or session.get("credential") != credential_version(user):
                session.clear()
                return
            g.user = user
            g.global_machine_access = (user.role == "technician"
                                       and db.get(GlobalMachineAccess, username) is not None)
            if g.global_machine_access:
                g.machines = set(db.scalars(select(Assignment.machine_id)
                                            .union(select(Device.machine_id), select(Controller.machine_id))))
            else:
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


def registration_available():
    return bool(current_app.config["DATABASE_URL"] or not current_app.config["REQUIRE_PERSISTENT_RESEARCH"])


def credential_version(user):
    return sha256(user.password_hash.encode()).hexdigest()


def start_session(user):
    session.clear()
    session["username"] = user.username
    session["credential"] = credential_version(user)
    session.permanent = True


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
            start_session(user)
            return redirect(url_for("home"))
        return render_template("login.html", error="Check your username and password."), 401
    return render_template("login.html")


@bp.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("auth.settings"))
    if not registration_available():
        abort(503, "Account registration requires persistent workspace storage.")
    if request.method == "GET":
        return render_template("register.html")
    verify_csrf()
    username = request.form.get("username", "").strip().lower()
    password = request.form.get("password", "")
    if not USERNAME_PATTERN.fullmatch(username):
        return render_template("register.html", error="Use up to 80 letters, numbers, dots, underscores, @ or hyphens."), 422
    if not 12 <= len(password) <= 256:
        return render_template("register.html", username=username, error="Use a password of at least 12 characters."), 422
    if password != request.form.get("confirm_password"):
        return render_template("register.html", username=username, error="The passwords don't match."), 422
    try:
        user = User(username=username, role="researcher", password_hash=generate_password_hash(password))
        with database() as db:
            db.add(user)
    except IntegrityError:
        return render_template("register.html", username=username, error="This username is already in use."), 409
    start_session(user)
    return redirect(url_for("auth.settings"))


@bp.get("/settings")
@signed_in
def settings():
    with database() as db:
        requests = db.scalars(select(AccessRequest).where(AccessRequest.username == g.user.username)
                              .order_by(AccessRequest.requested_at.desc())).all()
    return render_template("settings.html", access_requests=requests)


@bp.post("/settings/machine-access")
@signed_in
def request_access():
    if g.user.role != "researcher":
        abort(403, "Machine access requests are for researchers.")
    machine = machine_id(request.form.get("machine_id"))
    if not machine:
        flash("Enter a valid Machine ID.", "error")
    elif machine in g.machines:
        flash("You already have access to this machine.")
    else:
        try:
            with database() as db:
                managed = db.scalar(select(Assignment.username).join(User, User.username == Assignment.username)
                                    .where(Assignment.machine_id == machine, User.role == "technician").limit(1))
                known_machine = (managed or db.get(Device, (machine, "camera"))
                                 or db.scalar(select(Assignment.machine_id)
                                              .where(Assignment.machine_id == machine).limit(1)))
                if not managed and known_machine:
                    managed = db.scalar(select(GlobalMachineAccess.username)
                                        .join(User, User.username == GlobalMachineAccess.username)
                                        .where(User.role == "technician").limit(1))
                if not managed:
                    flash("This machine has no technician who can approve access. Check the ID with your technician.", "error")
                    return redirect(url_for("auth.settings"))
                previous = db.get(AccessRequest, (g.user.username, machine))
                if not previous:
                    db.add(AccessRequest(username=g.user.username, machine_id=machine,
                                         status="pending", requested_at=time()))
                elif previous.status == "declined":
                    db.execute(update(AccessRequest).where(
                        AccessRequest.username == g.user.username, AccessRequest.machine_id == machine,
                        AccessRequest.status == "declined",
                    ).values(status="pending", requested_at=time()))
        except IntegrityError:
            # A concurrent submission already created the request.
            pass
        flash("Your request is waiting for technician approval.")
    return redirect(url_for("auth.settings"))


@bp.get("/admin/users")
@signed_in
def manage_users():
    if g.user.role != "technician":
        abort(403, "Technician access required.")
    with database() as db:
        requests = db.scalars(select(AccessRequest).where(AccessRequest.machine_id.in_(g.machines),
                                                         AccessRequest.status == "pending")
                              .order_by(AccessRequest.requested_at)).all()
        researchers = db.execute(select(Assignment.username, Assignment.machine_id)
                                 .join(User, User.username == Assignment.username)
                                 .where(Assignment.machine_id.in_(g.machines), User.role == "researcher")
                                 .order_by(Assignment.machine_id, Assignment.username)).all()
    return render_template("manage_users.html", access_requests=requests, researchers=researchers)


@bp.post("/admin/users/access")
@signed_in
def resolve_access():
    if g.user.role != "technician":
        abort(403, "Technician access required.")
    machine = machine_id(request.form.get("machine_id"))
    assigned(machine)
    username = request.form.get("username", "").strip().lower()
    decision = request.form.get("decision")
    if not USERNAME_PATTERN.fullmatch(username) or decision not in {"approve", "decline"}:
        abort(400, "Choose a valid access request and decision.")
    with database() as db:
        user = db.get(User, username)
        if not user or user.role != "researcher":
            abort(404, "Access request unavailable.")
        result = db.execute(update(AccessRequest).where(
            AccessRequest.username == username, AccessRequest.machine_id == machine,
            AccessRequest.status == "pending",
        ).values(status="approved" if decision == "approve" else "declined"))
        if result.rowcount == 1 and decision == "approve":
            add_assignment(db, username, machine)
    if result.rowcount == 1:
        flash("Access approved." if decision == "approve" else "Request declined.")
    else:
        flash("This request has already been reviewed.")
    return redirect(url_for("auth.manage_users"))


def add_assignment(db, username, machine):
    if db.get(Assignment, (username, machine)):
        return
    try:
        with db.begin_nested():
            db.add(Assignment(username=username, machine_id=machine))
            db.flush()
    except IntegrityError:
        if not db.get(Assignment, (username, machine)):
            raise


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
    if not registration_available():
        raise click.ClickException("Set a persistent DATABASE_URL before creating workspace accounts.")
    username = username.strip().lower()
    normalized = {machine_id(value) for value in machines}
    if not USERNAME_PATTERN.fullmatch(username) or None in normalized:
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
        db.execute(update(AccessRequest).where(AccessRequest.username == username,
                                               AccessRequest.machine_id == machine).values(status="approved"))
        add_assignment(db, username, machine)
    click.echo(f"Assigned {machine} to {username}.")
