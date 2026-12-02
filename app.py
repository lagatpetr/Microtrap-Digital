
import os
import time
import re
from datetime import datetime, timezone
from threading import Lock

from flask import Flask, request, jsonify, render_template

app = Flask(__name__)

PROJECT_NAME = "Microtrap Digital"
OFFLINE_TIMEOUT = 45

devices = {}
device_lock = Lock()

app.config["MAX_CONTENT_LENGTH"] = 10240


# WEBSITE
@app.route("/")
def home():
    return render_template("index.html")


# SERVER HEALTH CHECK
@app.route("/health")
def health():
    return jsonify({
        "ok": True,
        "project": PROJECT_NAME,
        "status": "running"
    })


# ESP32 HEARTBEAT
@app.route("/api/heartbeat", methods=["POST"])
def heartbeat():

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "error": "Invalid JSON"
        }), 400

    machine_id = str(
        data.get("machine_id", "")
    ).strip().upper()

    role = str(
        data.get("role", "camera")
    ).lower()

    if not re.fullmatch(r"[A-Z0-9_-]{1,32}", machine_id):
        return jsonify({
            "error": "Invalid machine ID"
        }), 400

    if role not in ["camera", "controller"]:
        return jsonify({
            "error": "Invalid device role"
        }), 400

    device_id = f"{machine_id}:{role}"

    with device_lock:

        if device_id not in devices and len(devices) >= 100:
            return jsonify({
                "error": "Device limit reached"
            }), 503

        devices[device_id] = {
            "machine_id": machine_id,
            "role": role,
            "camera_ready": data.get("camera_ready") is True,
            "last_seen": time.time()
        }

    print(
        f"Heartbeat received: {machine_id} - {role}",
        flush=True
    )

    return jsonify({
        "ok": True,
        "machine_id": machine_id,
        "role": role,
        "message": "Connected successfully"
    })


# WEBSITE DEVICE STATUS API
@app.route("/api/devices")
def get_devices():

    now = time.time()
    result = []

    with device_lock:

        for device in devices.values():

            seconds_ago = max(
                0, int(now - device["last_seen"])
            )

            result.append({
                "machine_id": device["machine_id"],
                "role": device["role"],
                "camera_ready": device["camera_ready"],
                "online": seconds_ago < OFFLINE_TIMEOUT,
                "seconds_ago": seconds_ago,
                "last_seen": datetime.fromtimestamp(
                    device["last_seen"],
                    timezone.utc
                ).isoformat()
            })

    return jsonify({
        "project": PROJECT_NAME,
        "devices": result
    })


# START SERVER
if __name__ == "__main__":

    port = int(os.environ.get("PORT", 8000))

    print("Microtrap Digital Server Starting")

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False
    )
