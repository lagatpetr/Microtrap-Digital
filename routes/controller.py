import json
from collections import Counter
from hashlib import sha256
from secrets import compare_digest
from time import time
from uuid import uuid4

from flask import Blueprint, abort, current_app, jsonify, redirect, render_template, request, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from models import Command, Controller, ControllerCredential, ParticleAnalysis, WaterTest, database
from routes.auth import assigned, machine_id, signed_in

bp = Blueprint("controller", __name__)
START_ACTIONS = {"start", "start_1", "start_2"}
STOP_ACTIONS = {"stop", "standby"}
ACTIONS = START_ACTIONS | STOP_ACTIONS | {"enable", "select_1", "select_2"}
HEARTBEAT_TIMEOUT = 8
COMMAND_TIMEOUT = 5
PAIRING_TIMEOUT = 600


def device_digest(machine):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if (scheme != "Bearer" or machine_id(machine) != machine or len(token) != 64
            or any(c not in "0123456789abcdef" for c in token)):
        abort(401, "Controller authorization required.")
    return sha256(token.encode()).hexdigest()


def require_device(db, machine):
    digest = device_digest(machine)
    credential = db.get(ControllerCredential, machine, with_for_update=True)
    if not credential or not compare_digest(credential.digest, digest):
        abort(401, "Controller authorization required.")


def pairing_serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="controller-pairing")


@bp.post("/api/device/controllers/<machine>/pairing-link")
def pairing_link(machine):
    digest = device_digest(machine)
    with database() as db:
        credential = db.get(ControllerCredential, machine)
    code = pairing_serializer().dumps([machine, digest, credential.digest if credential else None])
    return jsonify(path=url_for("controller.pair", machine=machine, code=code))


@bp.route("/controllers/<machine>/pair", methods=["GET", "POST"])
@signed_in
def pair(machine):
    assigned(machine)
    code = request.form.get("code", "") if request.method == "POST" else request.args.get("code", "")
    try:
        linked_machine, digest, previous_digest = pairing_serializer().loads(code, max_age=PAIRING_TIMEOUT)
    except BadData:
        abort(400, "Pairing link is invalid or expired. Request a fresh link from the controller.")
    if linked_machine != machine:
        abort(404, "Pairing link unavailable for this machine.")
    if request.method == "GET":
        return render_template("controller_pair.html", machine=machine, code=code,
                               replacing=previous_digest is not None and previous_digest != digest)
    with database() as db:
        insert = postgres_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
        if previous_digest is None:
            result = db.execute(insert(ControllerCredential).values(machine_id=machine, digest=digest)
                                .on_conflict_do_nothing(index_elements=[ControllerCredential.machine_id]))
        else:
            result = db.execute(update(ControllerCredential).where(ControllerCredential.machine_id == machine,
                                                                   ControllerCredential.digest == previous_digest)
                                .values(digest=digest))
        if result.rowcount != 1:
            credential = db.get(ControllerCredential, machine)
            if not credential or not compare_digest(credential.digest, digest):
                abort(409, "The controller changed. Open a fresh link from the board you want to pair.")
        elif previous_digest != digest:
            db.execute(update(Controller).where(Controller.machine_id == machine)
                       .values(last_seen=0, command_status="expired"))
    return redirect(url_for("camera.camera_page", machine=machine))


def controller_state(db, machine, now):
    row = db.get(Controller, machine)
    if row is None:
        return None
    status = row.command_status
    if status == "pending" and row.command_expires <= now:
        status = "expired"
    return dict(online=now - row.last_seen < HEARTBEAT_TIMEOUT, enabled=row.enabled,
                selected_pump=row.selected_pump, running_pump=row.running_pump,
                sample_id=row.sample_id, action=row.action, command_status=status)


def state_request():
    request.max_content_length = 4096
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400, "Expected controller state.")
    boot_id = data.get("boot_id")
    if not isinstance(boot_id, str) or len(boot_id) != 32 or any(c not in "0123456789abcdef" for c in boot_id):
        abort(400, "Invalid controller boot ID.")
    revision, enabled = data.get("revision"), data.get("enabled")
    selected, running = data.get("selected_pump"), data.get("running_pump")
    if (type(revision) is not int or not 0 <= revision < 2**31 or type(enabled) is not bool
            or type(selected) is not int or type(running) is not int or selected not in (0, 1, 2)
            or running not in (0, selected) or (not enabled and (selected or running))):
        abort(400, "Invalid pump state.")
    return data, dict(boot_id=boot_id, revision=revision, enabled=enabled,
                      selected_pump=selected, running_pump=running)


def latest_capture(db, machine, now):
    command = db.scalar(select(Command).where(Command.machine_id == machine, Command.action == "capture")
                        .order_by(Command.created_at.desc(), Command.id.desc()).limit(1))
    if not command:
        return None
    status = command.status
    categories = []
    if status == "pending" and command.expires_at <= now:
        status = "expired"
    if status == "completed":
        analysis = db.get(ParticleAnalysis, command.id)
        status = "analysing"
        if analysis and analysis.status == "completed":
            counts = Counter(item["label"] for item in json.loads(analysis.detections))
            status = "detected" if counts else "none_detected"
            categories = [{"name": label, "count": count} for label, count in sorted(counts.items())]
        elif (analysis and analysis.status == "failed") or now - command.created_at > 150:
            status = "unavailable"
    return dict(id=command.id, status=status, categories=categories)


@bp.post("/api/device/controllers/<machine>/heartbeat")
def heartbeat(machine):
    now = time()
    with database() as db:
        require_device(db, machine)
        data, state = state_request()
        insert = postgres_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
        db.execute(insert(Controller).values(machine_id=machine, last_seen=now, **state)
                   .on_conflict_do_nothing(index_elements=[Controller.machine_id]))
        row = db.get(Controller, machine, with_for_update=True)
        if row.boot_id == state["boot_id"] and state["revision"] < row.revision:
            abort(409, "Controller state changed.")
        if row.command_status == "pending":
            if row.boot_id != state["boot_id"] or row.command_expires <= now:
                row.command_status = "expired"
            elif row.command_id == data.get("ack_id") and data.get("ack_status") in ("completed", "rejected"):
                row.command_status = data["ack_status"]
            elif row.action not in STOP_ACTIONS and row.command_revision != state["revision"]:
                row.command_status = "rejected"
        for key, value in state.items():
            setattr(row, key, value)
        row.last_seen = now
        command = None
        if row.command_status == "pending":
            command = dict(id=row.command_id, action=row.action, revision=row.command_revision,
                           ttl_ms=max(0, int((row.command_expires - now) * 1000)))
        return jsonify(command=command, capture=latest_capture(db, machine, now))


@bp.post("/api/controllers/<machine>/commands")
@signed_in
def queue_command(machine):
    assigned(machine)
    data = request.get_json(silent=True)
    action = data.get("action") if isinstance(data, dict) else None
    if not isinstance(action, str) or action not in ACTIONS | {"set_sample"}:
        abort(400, "Unknown controller command.")
    return enqueue_controller_command(machine, action, data.get("sample_id"))


@bp.post("/api/controllers/<machine>/pumps/<int:pump>/start")
@signed_in
def start_pump(machine, pump):
    assigned(machine)
    if pump not in (1, 2):
        abort(404, "Pump unavailable.")
    return enqueue_controller_command(machine, f"start_{pump}")


def enqueue_controller_command(machine, action, sample_id=None):
    now = time()
    with database() as db:
        row = db.get(Controller, machine, with_for_update=True)
        if not row or now - row.last_seen >= HEARTBEAT_TIMEOUT:
            abort(409, "Controller is offline.")
        if action == "set_sample":
            if sample_id and not isinstance(sample_id, str):
                abort(400, "Invalid water test.")
            sample = db.get(WaterTest, sample_id) if sample_id else None
            if sample_id and (not sample or sample.machine_id != machine):
                abort(404, "Water test unavailable for this machine.")
            row.sample_id = sample.id if sample else None
            return jsonify(status="completed")
        pending = row.command_status == "pending" and row.command_expires > now
        if action not in STOP_ACTIONS and pending:
            abort(409, "A controller command is already pending.")
        if row.running_pump and (action in START_ACTIONS or action.startswith("select_")):
            abort(409, "Stop the running pump before selecting or starting a pump.")
        if action == "start" and not row.selected_pump:
            abort(409, "Select a pump first.")
        command_id = uuid4().hex
        match = (Controller.command_id == row.command_id, Controller.boot_id == row.boot_id)
        result = db.execute(update(Controller).where(Controller.machine_id == machine, *match)
                            .values(command_id=command_id, action=action, command_revision=row.revision,
                                    command_expires=now + COMMAND_TIMEOUT, command_status="pending"))
        if result.rowcount != 1:
            abort(409, "Controller state changed. Try again.")
        return jsonify(id=command_id, status="pending"), 202


@bp.post("/api/device/controllers/<machine>/camera-commands")
def camera_command(machine):
    if not current_app.config["PROTOTYPE_DEVICE_API"]:
        abort(409, "Camera communication is disabled.")
    request.max_content_length = 4096
    data = request.get_json(silent=True)
    action = data.get("action") if isinstance(data, dict) else None
    if action not in ("capture", "flash_on", "flash_off"):
        abort(400, "Unknown keypad camera command.")
    with database() as db:
        require_device(db, machine)
        row = db.get(Controller, machine)
        if not row or time() - row.last_seen >= HEARTBEAT_TIMEOUT:
            abort(409, "Controller is offline.")
        sample_id = row.sample_id if action == "capture" else None

    from routes.camera import enqueue_camera

    return jsonify(id=enqueue_camera(machine, action, sample_id)), 202
