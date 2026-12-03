import io
import re
from time import time
from datetime import datetime, timezone
from threading import Lock
from uuid import uuid4

from flask import Blueprint, Response, abort, current_app, g, jsonify, render_template, request, send_file
from PIL import Image
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from models import CaptureLabReport, Command, Device, ParticleAnalysis, Photograph, WaterTest, database
from routes.auth import assigned, machine_id, signed_in
from routes.controller import controller_state

bp = Blueprint("camera", __name__)
OFFLINE_TIMEOUT = 45
PREVIEW_FRESHNESS = 9
LIVE_VIEW_LEASE = 15
START_PREVIEW_ACTIONS = {"start_preview", "start_live"}
ACTIONS = {
    "start_preview": "Start preview", "stop_preview": "Stop preview",
    "start_live": "Start live camera",
    "flash_on": "Flashlight on", "flash_off": "Flashlight off", "capture": "Screen water sample",
}
TOKEN = re.compile(r"[0-9a-f]{32}")


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def device_info(device, now):
    return {
        "machine_id": device.machine_id, "role": device.role,
        "camera_ready": device.camera_ready, "online": now - device.last_seen < OFFLINE_TIMEOUT,
        "last_seen": timestamp(device.last_seen), "seconds_ago": max(0, int(now - device.last_seen)),
        "remote_control": device.protocol == 1, "flashlight": device.flashlight,
        "preview_running": bool(device.preview_token),
    }


def expire_commands(db, machine, now):
    db.execute(update(Command).where(Command.machine_id == machine, Command.status == "pending",
                                     Command.expires_at <= now)
               .values(status="expired", message="Camera confirmation timed out."))


def prototype_only():
    if not current_app.config["PROTOTYPE_DEVICE_API"]:
        abort(403, "Prototype device communication is disabled.")


def preview_store():
    return current_app.extensions["preview_frames"]


def init_preview(app):
    app.extensions["preview_frames"] = (Lock(), {})
    app.extensions["live_viewers"] = {}


def keep_live_view(machine, now):
    lock, _ = preview_store()
    with lock:
        viewers = current_app.extensions["live_viewers"]
        for name, expires in list(viewers.items()):
            if expires <= now:
                del viewers[name]
        viewers[machine] = now + LIVE_VIEW_LEASE


@bp.post("/api/heartbeat")
def heartbeat():
    prototype_only()
    request.max_content_length = 4096
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON"), 400
    machine = machine_id(data.get("machine_id"))
    role = str(data.get("role", "camera")).lower()
    if not machine:
        return jsonify(error="Invalid machine ID"), 400
    if role not in {"camera", "controller"}:
        return jsonify(error="Invalid device role"), 400
    upgraded = role == "camera" and type(data.get("protocol")) is int and data["protocol"] == 1
    token = data.get("preview_token")
    token = token if upgraded and isinstance(token, str) and TOKEN.fullmatch(token) else None
    now = time()
    command_data = None
    with database() as db:
        if not db.get(Device, (machine, role)) and db.scalar(select(func.count()).select_from(Device)) >= 100:
            return jsonify(error="Device limit reached"), 503
        insert = postgres_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
        values = dict(machine_id=machine, role=role, camera_ready=data.get("camera_ready") is True,
                      last_seen=now, protocol=int(upgraded),
                      flashlight=upgraded and data.get("flashlight") is True, preview_token=token)
        statement = insert(Device).values(**values)
        db.execute(statement.on_conflict_do_update(
            index_elements=[Device.machine_id, Device.role],
            set_={key: value for key, value in values.items() if key not in {"machine_id", "role"}},
        ))
        if upgraded:
            expire_commands(db, machine, now)
            command = db.scalar(select(Command).where(Command.machine_id == machine,
                                                      Command.status == "pending"))
            if command:
                if command.delivered_at is None:
                    command.delivered_at = now
                action = "start_preview" if command.action == "start_live" else command.action
                command_data = {"id": command.id, "action": action,
                                "ttl_ms": int((command.expires_at - now) * 1000)}
    response = dict(ok=True, machine_id=machine, role=role, message="Connected successfully")
    if upgraded:
        response["command"] = command_data
    return jsonify(response)


@bp.get("/api/devices")
def devices():
    with database() as db:
        rows = db.scalars(select(Device).order_by(Device.machine_id, Device.role)).all()
    now = time()
    return jsonify(project="Microtrap Digital", devices=[device_info(row, now) for row in rows])


@bp.get("/camera")
@signed_in
def camera_page():
    return render_template("camera.html", machines=sorted(g.machines),
                           initial_machine=request.args.get("machine"),
                           initial_sample=request.args.get("sample"))


@bp.get("/api/cameras/<machine>/state")
@signed_in
def state(machine):
    assigned(machine)
    now = time()
    with database() as db:
        expire_commands(db, machine, now)
        device = db.get(Device, (machine, "camera"))
        controller_device = db.get(Device, (machine, "controller"))
        commands = db.scalars(select(Command).where(Command.machine_id == machine)
                              .order_by(Command.created_at.desc()).limit(10)).all()
        photos = db.execute(select(Photograph, ParticleAnalysis.status, CaptureLabReport.status)
                            .outerjoin(ParticleAnalysis, ParticleAnalysis.photo_id == Photograph.id)
                            .outerjoin(CaptureLabReport, CaptureLabReport.photo_id == Photograph.id)
                            .where(Photograph.machine_id == machine)
                            .order_by(Photograph.received_at.desc()).limit(30)).all()
        tests = db.execute(select(WaterTest.id, WaterTest.title, WaterTest.status)
                           .where(WaterTest.machine_id == machine)
                           .order_by(WaterTest.created_at.desc())).all()
        controller = controller_state(db, machine, now)
    frame_at = None
    if device and device.preview_token and now - device.last_seen < OFFLINE_TIMEOUT:
        lock, frames = preview_store()
        with lock:
            frame = frames.get(machine)
            if frame and frame[0] == device.preview_token and now - frame[1] < PREVIEW_FRESHNESS:
                frame_at = frame[1]
    return jsonify(
        device=device_info(device, now) if device else None,
        controller_device=device_info(controller_device, now) if controller_device else None,
        controller=controller,
        preview_at=timestamp(frame_at),
        preview_ttl_ms=max(0, int((frame_at + PREVIEW_FRESHNESS - time()) * 1000)) if frame_at else 0,
        commands=[dict(id=c.id, action=ACTIONS[c.action], status=c.status,
                       message=c.message, created_at=timestamp(c.created_at)) for c in commands],
        photos=[dict(id=p.id, sample_id=p.sample_id, received_at=timestamp(p.received_at),
                     width=p.width, height=p.height, analysis_status=status, lab_status=lab_status)
                for p, status, lab_status in photos],
        samples=[dict(id=t.id, title=t.title, status=t.status) for t in tests],
    )


@bp.post("/api/cameras/<machine>/commands")
@signed_in
def queue_command(machine):
    assigned(machine)
    if not current_app.config["PROTOTYPE_DEVICE_API"]:
        abort(409, "Camera communication is disabled.")
    data = request.get_json(silent=True)
    action = data.get("action") if isinstance(data, dict) else None
    if not isinstance(action, str) or action not in ACTIONS:
        abort(400, "Unknown camera command.")
    sample_id = data.get("sample_id")
    if sample_id == "":
        sample_id = None
    if sample_id is not None and (action != "capture" or not isinstance(sample_id, str) or len(sample_id) > 36):
        abort(400, "Invalid sample association.")
    command_id = enqueue_camera(machine, action, sample_id)
    if action == "start_live":
        keep_live_view(machine, time())
    return jsonify(id=command_id, status="pending"), 202


def enqueue_camera(machine, action, sample_id=None):
    now = time()
    command_id = uuid4().hex
    try:
        with database() as db:
            expire_commands(db, machine, now)
            device = db.get(Device, (machine, "camera"))
            if not device or now - device.last_seen >= OFFLINE_TIMEOUT:
                abort(409, "Camera is offline.")
            if device.protocol != 1:
                abort(409, "Install the updated firmware to use remote controls.")
            if action in START_PREVIEW_ACTIONS | {"capture"} and not device.camera_ready:
                abort(409, "Camera hardware is unavailable.")
            if sample_id:
                test = db.get(WaterTest, sample_id)
                if not test or test.machine_id != machine:
                    abort(404, "Sample unavailable for this camera.")
            db.add(Command(id=command_id, machine_id=machine, sample_id=sample_id, action=action,
                           created_at=now, expires_at=now + (90 if action == "capture" else 25),
                           status="pending"))
    except IntegrityError:
        abort(409, "A camera command is already pending.")
    return command_id


def device_command(db, machine, command_id):
    if not machine_id(machine) or not TOKEN.fullmatch(command_id):
        abort(404)
    command = db.scalar(select(Command).where(Command.id == command_id,
                                             Command.machine_id == machine).with_for_update())
    if not command or command.delivered_at is None:
        abort(404, "Command unavailable for this camera.")
    if command.status == "expired" or (command.status == "pending" and command.expires_at <= time()):
        abort(410, "Command expired.")
    return command


@bp.post("/api/device/cameras/<machine>/commands/<command_id>/result")
def command_result(machine, command_id):
    prototype_only()
    request.max_content_length = 4096
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("status") not in ("completed", "failed"):
        abort(400, "Expected completed or failed status.")
    status = data["status"]
    message = data.get("message", "")
    if not isinstance(message, str) or len(message) > 200:
        abort(400, "Invalid command message.")
    with database() as db:
        db.get(Device, (machine, "camera"), with_for_update=True)
        command = device_command(db, machine, command_id)
        if command.status != "pending":
            if command.status == status:
                return jsonify(ok=True, status=status)
            abort(409, "Command already resolved.")
        if command.action == "capture" and status == "completed":
            abort(409, "A JPEG upload completes a capture.")
        # A conditional write also protects concurrent requests on SQLite.
        result = db.execute(update(Command).where(Command.id == command_id, Command.status == "pending")
                            .values(status=status, message=message))
        if result.rowcount != 1:
            abort(409, "Command already resolved.")
        if status == "completed" and command.action in START_PREVIEW_ACTIONS | {"stop_preview"}:
            # The board acknowledges a preview change before it uploads new frames.
            db.execute(update(Device).where(Device.machine_id == machine, Device.role == "camera")
                       .values(preview_token=command_id if command.action in START_PREVIEW_ACTIONS else None))
    return jsonify(ok=True, status=status)


def jpeg_body(limit, max_width, max_height):
    request.max_content_length = limit
    if request.mimetype != "image/jpeg":
        abort(415, "Expected image/jpeg.")
    jpeg = request.get_data(cache=False)
    if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
        abort(400, "Incomplete JPEG.")
    try:
        with Image.open(io.BytesIO(jpeg), formats=["JPEG"]) as image:
            width, height = image.size
            if not (0 < width <= max_width and 0 < height <= max_height):
                abort(400, "JPEG dimensions exceed the camera profile.")
            image.load()
    except (OSError, ValueError, Image.DecompressionBombError):
        abort(400, "Invalid JPEG.")
    return jpeg, width, height


@bp.post("/api/device/cameras/<machine>/captures/<command_id>")
def upload_capture(machine, command_id):
    prototype_only()
    with database() as db:
        command = device_command(db, machine, command_id)
        if command.action != "capture":
            abort(409, "Expected a capture command.")
        if command.status == "completed" and db.get(Photograph, command_id):
            return jsonify(ok=True, id=command_id)
        if command.status != "pending":
            abort(409, "Capture is no longer pending.")
    jpeg, width, height = jpeg_body(2 * 1024 * 1024, 1600, 1200)
    with database() as db:
        command = device_command(db, machine, command_id)
        result = db.execute(update(Command).where(Command.id == command_id, Command.status == "pending")
                            .values(status="completed", message=f"JPEG saved ({width} × {height})."))
        if result.rowcount == 1:
            now = time()
            db.add(Photograph(id=command.id, machine_id=machine, sample_id=command.sample_id,
                              received_at=now, width=width, height=height, jpeg=jpeg))
            db.flush()
            db.add(ParticleAnalysis(photo_id=command.id, status="queued", queued_at=now))
            db.add(CaptureLabReport(photo_id=command.id, status="queued", available_at=now))
        elif not db.get(Photograph, command_id):
            abort(409, "Capture is no longer pending.")
    return jsonify(ok=True, id=command_id)


@bp.post("/api/device/cameras/<machine>/preview/<token>")
def upload_preview(machine, token):
    prototype_only()
    if not machine_id(machine) or not TOKEN.fullmatch(token):
        abort(404)
    now = time()
    with database() as db:
        device = db.get(Device, (machine, "camera"))
        start = db.get(Command, token)
        if (not device or device.preview_token != token or now - device.last_seen >= OFFLINE_TIMEOUT
                or not start or start.machine_id != machine or start.action not in START_PREVIEW_ACTIONS
                or start.status != "completed"):
            abort(409, "Preview session is not active.")
    jpeg, _, _ = jpeg_body(120 * 1024, 320, 240)
    lock, frames = preview_store()
    with lock:
        if start.action == "start_live" and current_app.extensions["live_viewers"].get(machine, 0) <= now:
            abort(409, "The live camera page has closed.")
        for key, frame in list(frames.items()):
            if now - frame[1] >= PREVIEW_FRESHNESS:
                del frames[key]
        if len(frames) >= 100 and machine not in frames:
            abort(503, "Preview capacity reached.")
        previous = frames.get(machine)
        if not previous or previous[1] < now:
            frames[machine] = (token, now, jpeg)
    return jsonify(ok=True)


@bp.get("/api/cameras/<machine>/preview")
@signed_in
def read_preview(machine):
    assigned(machine)
    with database() as db:
        device = db.get(Device, (machine, "camera"))
    now = time()
    live = request.args.get("live") == "1"
    if live and device and now - device.last_seen < OFFLINE_TIMEOUT:
        keep_live_view(machine, now)
    lock, frames = preview_store()
    with lock:
        frame = frames.get(machine)
    if (not device or now - device.last_seen >= OFFLINE_TIMEOUT or not frame
            or device.preview_token != frame[0] or now - frame[1] >= PREVIEW_FRESHNESS):
        if live:
            return Response(status=204)
        abort(404, "No current preview frame.")
    frame_at = timestamp(frame[1])
    if live and request.args.get("after") == frame_at:
        return Response(status=204)
    response = send_file(io.BytesIO(frame[2]), mimetype="image/jpeg")
    response.headers["X-Frame-At"] = frame_at
    response.headers["X-Frame-Ttl-Ms"] = str(max(0, int((frame[1] + PREVIEW_FRESHNESS - now) * 1000)))
    return response


@bp.get("/photographs/<photo_id>")
@signed_in
def read_photo(photo_id):
    with database() as db:
        photo = db.get(Photograph, photo_id)
        if not photo:
            abort(404)
        assigned(photo.machine_id)
        jpeg = photo.jpeg
    return send_file(io.BytesIO(jpeg), mimetype="image/jpeg",
                     as_attachment=request.args.get("download") == "1",
                     download_name=f"{photo.machine_id}-{photo.id}.jpg")
