import json
import re
import secrets
from hashlib import sha256
from time import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import click
from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask.cli import with_appcontext
from sqlalchemy import update
from werkzeug.security import generate_password_hash

from models import AccountRecovery, Assignment, GlobalMachineAccess, User, database
from routes.auth import USERNAME_PATTERN, machine_id, registration_available, verify_csrf

bp = Blueprint("recovery", __name__)
EMAIL_PATTERN = re.compile(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
RESET_LIFETIME = 30 * 60
SETUP_LIFETIME = 60 * 60
REQUEST_INTERVAL = 60


def public_origin():
    origin = current_app.config["PUBLIC_BASE_URL"].rstrip("/")
    parsed = urlsplit(origin)
    if (parsed.scheme == "https" and parsed.hostname and not parsed.username
            and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment):
        return origin
    return None


def email_available():
    return bool(public_origin() and current_app.config["RESEND_API_KEY"] and current_app.config["PASSWORD_RESET_FROM"])


def token_digest(token):
    return sha256(token.encode()).hexdigest()


def reset_link(origin, token):
    return f"{origin}{url_for('recovery.reset_password')}#{token}"


def send_reset_email(email, link):
    payload = {
        "from": current_app.config["PASSWORD_RESET_FROM"],
        "to": [email],
        "subject": "Reset your Microtrap Digital password",
        "text": f"Use this link within 30 minutes to set a new Microtrap Digital password.\n\n{link}",
    }
    headers = {
        "Authorization": "Bearer " + current_app.config["RESEND_API_KEY"],
        "Content-Type": "application/json",
    }
    with urlopen(Request("https://api.resend.com/emails", json.dumps(payload).encode(), headers),
                 timeout=8):
        pass


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    enabled = email_available()
    if request.method == "POST" and enabled:
        verify_csrf()
        username = request.form.get("username", "").strip().lower()
        if USERNAME_PATTERN.fullmatch(username):
            token = secrets.token_urlsafe(32)
            digest = token_digest(token)
            now = time()
            with database() as db:
                address = db.scalar(update(AccountRecovery).where(
                    AccountRecovery.username == username,
                    AccountRecovery.last_requested_at <= now - REQUEST_INTERVAL,
                ).values(token_digest=digest, expires_at=now + RESET_LIFETIME, last_requested_at=now)
                  .returning(AccountRecovery.email))
            if address:
                try:
                    send_reset_email(address, reset_link(public_origin(), token))
                except OSError as error:
                    # The provider response may include secrets or the recovery link.
                    current_app.logger.warning("Password reset delivery failed (%s).", type(error).__name__)
                    with database() as db:
                        db.execute(update(AccountRecovery).where(AccountRecovery.token_digest == digest)
                                   .values(token_digest=None, expires_at=0))
        return render_template("forgot_password.html", enabled=True, submitted=True)
    return render_template("forgot_password.html", enabled=enabled)


@bp.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    if request.method == "GET":
        return render_template("reset_password.html")
    verify_csrf()
    token = request.form.get("token", "")
    password = request.form.get("password", "")
    if not TOKEN_PATTERN.fullmatch(token):
        return render_template("reset_password.html", error="Open a valid password setup or reset link."), 400
    if not 12 <= len(password) <= 256:
        return render_template("reset_password.html", token=token,
                               error="Use a password between 12 and 256 characters."), 422
    if password != request.form.get("confirm_password"):
        return render_template("reset_password.html", token=token, error="The passwords don't match."), 422
    with database() as db:
        username = db.scalar(update(AccountRecovery).where(
            AccountRecovery.token_digest == token_digest(token), AccountRecovery.expires_at > time(),
        ).values(token_digest=None, expires_at=0).returning(AccountRecovery.username))
        if not username:
            return render_template("reset_password.html", error="This link has expired or already been used."), 400
        db.execute(update(User).where(User.username == username)
                   .values(password_hash=generate_password_hash(password)))
    session.clear()
    flash("Password saved. Sign in with your username and new password.")
    return redirect(url_for("auth.login"))


@click.command("provision-technician")
@click.argument("username")
@click.option("--recovery-email", required=True)
@click.option("--machine")
@with_appcontext
def provision_technician(username, recovery_email, machine):
    """Create an all-machines technician and issue a one-time password setup link."""
    if not registration_available():
        raise click.ClickException("Configure persistent workspace storage first.")
    origin = public_origin()
    if not origin:
        raise click.ClickException("Set PUBLIC_BASE_URL to the HTTPS origin of the web service.")
    username = username.strip().lower()
    recovery_email = recovery_email.strip()
    if (not USERNAME_PATTERN.fullmatch(username) or len(recovery_email) > 254
            or not EMAIL_PATTERN.fullmatch(recovery_email) or (machine and not machine_id(machine))):
        raise click.ClickException("Enter a valid username, recovery email, and optional Machine ID.")
    token = secrets.token_urlsafe(32)
    with database() as db:
        if db.get(User, username):
            raise click.ClickException("This username already exists.")
        db.add(User(username=username, role="technician", password_hash=generate_password_hash(secrets.token_urlsafe(32))))
        db.flush()
        db.add(GlobalMachineAccess(username=username))
        db.add(AccountRecovery(username=username, email=recovery_email, token_digest=token_digest(token),
                               expires_at=time() + SETUP_LIFETIME, last_requested_at=0))
        if machine:
            db.add(Assignment(username=username, machine_id=machine_id(machine)))
    with current_app.test_request_context():
        click.echo(reset_link(origin, token))
