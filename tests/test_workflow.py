import io
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

from PIL import Image
from reportlab import rl_config
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from app import create_app
from analysis_worker import claim, finish, process_one
from lab_reports import ClaudeError, process_one as process_lab_report, summarize
from models import Base, CaptureLabReport, ParticleAnalysis, database
from report_generator import default_narrative


def jpeg(size):
    buffer = io.BytesIO()
    Image.new("RGB", size, "#326354").save(buffer, "JPEG")
    return buffer.getvalue()


FORM = dict(
    machine_id="MT-001", intent="complete", institution="Peter's School",
    title="School Drinking Water Screening", water_source="Tap water",
    location="School kitchen", collection_date="2026-11-28", test_date="2026-11-29",
    volume="250", pore_size="0.45", researcher="Peter", contact="Private Contact",
    observations="Optical imaging of the membrane.",
)


class CameraResearchWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        test_url = os.environ.get("MICROTRAP_TEST_DATABASE_URL")
        if test_url:
            url = make_url(test_url).set(drivername="postgresql+psycopg")
            engine = create_engine(url)
            cls.addClassCleanup(engine.dispose)
            schema = f"microtrap_test_{uuid4().hex}"
            with engine.begin() as connection:
                connection.execute(CreateSchema(schema))

            def remove_test_schema():
                with engine.begin() as connection:
                    connection.execute(DropSchema(schema, cascade=True))

            cls.addClassCleanup(remove_test_schema)
            options = f"{url.query.get('options', '')} -csearch_path={schema}".strip()
            test_url = url.update_query_dict({"options": options}).render_as_string(hide_password=False)
        cls.config = dict(
            TESTING=True, SECRET_KEY="test-key", SESSION_COOKIE_SECURE=False,
            PROTOTYPE_DEVICE_API=True, REQUIRE_PERSISTENT_RESEARCH=False,
            DATABASE_URL=test_url or f"sqlite:///{Path(cls.temporary.name) / 'tests.sqlite3'}",
        )
        cls.preview_bytes = jpeg((320, 240))
        cls.evidence_bytes = jpeg((1600, 1200))

    def setUp(self):
        self.app = create_app(self.config)
        self.addCleanup(self.app.extensions["database"].dispose)
        self.addCleanup(Base.metadata.drop_all, self.app.extensions["database"])
        self.client = self.app.test_client()
        self.board = self.app.test_client()
        for username, role, machine in (("researcher", "researcher", "MT-001"),
                                         ("technician", "technician", "MT-002")):
            result = self.app.test_cli_runner().invoke(
                args=["auth", "create-user", username, "--role", role, "--machine", machine],
                input="test-passphrase\ntest-passphrase\n",
            )
            self.assertEqual(result.exit_code, 0, result.output or result.exception)

    def login(self, username="researcher", browser=None):
        browser = browser or self.client
        browser.get("/login")
        with browser.session_transaction() as session:
            token = session["csrf"]
        response = browser.post("/login", data=dict(csrf=token, username=username, password="test-passphrase"))
        self.assertEqual(response.status_code, 302)
        browser.get("/")
        with browser.session_transaction() as session:
            return session["csrf"]

    def heartbeat(self, **values):
        return self.board.post("/api/heartbeat", json=dict(
            machine_id="MT-001", role="camera", camera_ready=True, protocol=1, **values,
        ))

    def queue(self, action, sample=None):
        response = self.client.post("/api/cameras/MT-001/commands",
                                    headers={"X-CSRF-Token": self.csrf},
                                    json=dict(action=action, sample_id=sample))
        self.assertEqual(response.status_code, 202, response.get_data(as_text=True))
        return response.json["id"]

    def resolve(self, command_id, status="completed"):
        return self.board.post(f"/api/device/cameras/MT-001/commands/{command_id}/result",
                               json=dict(status=status))

    def capture(self, command_id, content=None):
        return self.board.post(f"/api/device/cameras/MT-001/captures/{command_id}",
                               content_type="image/jpeg", data=content if content is not None
                               else self.evidence_bytes)

    def preview(self, token):
        return self.board.post(f"/api/device/cameras/MT-001/preview/{token}",
                               content_type="image/jpeg", data=self.preview_bytes)

    def create_test(self, **values):
        response = self.client.post("/tests/new", data={**FORM, "csrf": self.csrf, **values})
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return response.headers["Location"].rsplit("/", 1)[1]

    def state(self):
        return self.client.get("/api/cameras/MT-001/state").json

    def pair_controller(self, token, csrf):
        headers = {"Authorization": f"Bearer {token}"}
        response = self.board.post("/api/device/controllers/MT-001/pairing-link", headers=headers)
        self.assertEqual(response.status_code, 200, response.json)
        path = response.json["path"]
        self.assertEqual(self.board.get(path).status_code, 302)
        form = self.client.get(path)
        self.assertIn(b"Pair controller", form.data)
        self.assertEqual(form.headers["Referrer-Policy"], "no-referrer")
        code = path.split("?code=", 1)[1]
        self.assertEqual(self.client.post(path, data={"code": code}).status_code, 400)
        self.assertEqual(self.client.post(path, data={"code": code, "csrf": csrf}).status_code, 302)
        return headers

    def test_controller_announces_presence_without_pairing(self):
        self.assertEqual(self.heartbeat().status_code, 200)
        response = self.board.post("/api/heartbeat", json={"machine_id": "MT-001", "role": "controller"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("command", response.json)
        devices = self.board.get("/api/devices").json["devices"]
        self.assertEqual([(item["role"], item["online"]) for item in devices],
                         [("camera", True), ("controller", True)])
        self.assertIn(b"Connected devices", self.board.get("/").data)
        csrf = self.login()
        state = self.state()
        self.assertTrue(state["device"]["online"])
        self.assertTrue(state["controller_device"]["online"])
        self.assertIsNone(state["controller"])
        self.assertEqual(self.client.post("/api/controllers/MT-001/commands", headers={"X-CSRF-Token": csrf},
                                          json={"action": "start_1"}).status_code, 409)

    def test_controller_commands_require_authorization_and_respect_local_stop(self):
        csrf = self.login()
        token = "a" * 64
        path = "/api/device/controllers/MT-001/heartbeat"
        status = dict(boot_id="a" * 32, revision=1, enabled=True, selected_pump=0, running_pump=0)
        self.assertEqual(self.board.post(path, json=status, headers={"Authorization": f"Bearer {token}"}).status_code, 401)
        headers = self.pair_controller(token, csrf)

        def poll(**changes):
            response = self.board.post(path, headers=headers, json={**status, **changes})
            self.assertEqual(response.status_code, 200, response.json)
            return response.json["command"]

        def command(action, **changes):
            return self.client.post("/api/controllers/MT-001/commands", headers={"X-CSRF-Token": csrf},
                                    json={"action": action, **changes})

        def start_pump(pump, **payload):
            return self.client.post(f"/api/controllers/MT-001/pumps/{pump}/start",
                                    headers={"X-CSRF-Token": csrf}, json=payload)

        self.assertEqual(self.board.post(path, json=status).status_code, 401)
        self.assertEqual(self.board.post(path.replace("MT-001", "MT-002"), headers=headers,
                                         json=status).status_code, 401)
        self.assertEqual(start_pump(1).status_code, 409)
        self.assertIsNone(poll())
        self.assertEqual(self.state()["controller"]["selected_pump"], 0)
        self.assertEqual(self.client.post("/api/controllers/MT-001/pumps/1/start").status_code, 400)
        self.assertEqual(start_pump(3).status_code, 404)
        start = start_pump(1, action="start_2")
        self.assertEqual(start.status_code, 202)
        pending = poll()
        self.assertEqual(pending["id"], start.json["id"])
        self.assertEqual(pending["action"], "start_1")
        self.assertIsNone(poll(revision=2))
        self.assertEqual(self.state()["controller"]["command_status"], "rejected")

        start = start_pump(2)
        self.assertEqual(start.status_code, 202)
        self.assertEqual(poll(revision=2)["action"], "start_2")
        self.assertIsNone(poll(revision=3, selected_pump=2, running_pump=2,
                               ack_id=start.json["id"], ack_status="completed"))
        self.assertEqual(start_pump(1).status_code, 409)
        stop = command("stop")
        self.assertEqual(stop.status_code, 202)
        self.assertEqual(poll(revision=3, selected_pump=2, running_pump=2)["action"], "stop")
        self.assertIsNone(poll(revision=4, selected_pump=2, ack_id=stop.json["id"], ack_status="completed"))
        self.assertEqual(self.state()["controller"]["command_status"], "completed")
        self.assertEqual(command("start_1").status_code, 202)
        self.assertEqual(command("stop").status_code, 202)
        self.assertEqual(poll(revision=4)["action"], "stop")
        self.assertIsNone(poll(boot_id="b" * 32, revision=0, enabled=False, selected_pump=0))
        self.assertEqual(self.state()["controller"]["command_status"], "expired")

        replacement = self.pair_controller("b" * 64, csrf)
        self.assertEqual(self.board.post(path, headers=headers, json=status).status_code, 401)
        self.assertEqual(self.board.post(path, headers=replacement, json=status).status_code, 200)

    def test_controller_capture_uses_selected_sample_and_gets_screening_result(self):
        self.csrf = self.login()
        sample = self.create_test()
        headers = self.pair_controller("c" * 64, self.csrf)
        base = "/api/device/controllers/MT-001"

        def poll():
            response = self.board.post(base + "/heartbeat", headers=headers, json=dict(
                boot_id="c" * 32, revision=0, enabled=False, selected_pump=0, running_pump=0))
            self.assertEqual(response.status_code, 200, response.json)
            return response.json["capture"]

        self.assertIsNone(poll())
        self.heartbeat()
        self.assertEqual(self.client.post("/api/controllers/MT-001/commands",
                                          headers={"X-CSRF-Token": self.csrf},
                                          json={"action": "set_sample", "sample_id": sample}).status_code, 200)
        endpoint = base + "/camera-commands"
        self.assertEqual(self.board.post(endpoint, json={"action": "capture"}).status_code, 401)
        self.assertEqual(self.board.post(endpoint, headers=headers,
                                         json={"action": "start_preview"}).status_code, 400)
        for action, flashlight in (("flash_on", True), ("flash_off", False)):
            response = self.board.post(endpoint, headers=headers, json={"action": action})
            self.assertEqual(response.status_code, 202, response.json)
            command = self.heartbeat().json["command"]
            self.assertEqual(command["id"], response.json["id"])
            self.assertEqual(command["action"], action)
            self.assertEqual(self.resolve(command["id"]).status_code, 200)
            self.heartbeat(flashlight=flashlight)
            self.assertIs(self.state()["device"]["flashlight"], flashlight)
            self.assertIsNone(poll())

        response = self.board.post(endpoint, headers=headers, json={"action": "capture"})
        self.assertEqual(response.status_code, 202, response.json)
        photo = response.json["id"]
        self.assertEqual(poll()["status"], "pending")
        self.assertEqual(self.heartbeat().json["command"]["id"], photo)
        self.assertEqual(self.capture(photo).status_code, 200)
        self.assertEqual(self.state()["photos"][0]["sample_id"], sample)
        self.assertEqual(poll()["status"], "analysing")
        detector = Mock(threshold=.4)
        detector.detect.return_value = [{"label": "fibre", "confidence": .87, "box": [.1, .2, .3, .4]}]
        with self.app.app_context():
            self.assertTrue(process_one(detector, "MT-001", "controller-fixture", "a" * 64))
        self.assertEqual(poll(), dict(id=photo, status="detected", categories=[dict(name="fibre", count=1)]))

    def test_legacy_heartbeat_and_public_status(self):
        response = self.board.post("/api/heartbeat", json={
            "machine_id": " mt-001 ", "role": "camera", "camera_ready": True,
        })
        self.assertEqual(response.json, dict(ok=True, machine_id="MT-001", role="camera",
                                             message="Connected successfully"))
        self.assertTrue(self.board.get("/health").json["ok"])
        response = self.board.get("/api/devices").json["devices"][0]
        self.assertTrue(response["online"])
        self.assertFalse(response["remote_control"])
        self.assertEqual(self.board.post("/api/heartbeat", json={"machine_id": "../bad"}).status_code, 400)
        self.assertEqual(self.board.post("/api/heartbeat", data=b"x" * 4097,
                                        content_type="application/json").status_code, 413)
        self.csrf = self.login()
        self.assertEqual(self.client.post("/api/cameras/MT-001/commands",
                                          headers={"X-CSRF-Token": self.csrf},
                                          json=dict(action="capture")).status_code, 409)

    def test_permissions_and_csrf(self):
        self.heartbeat()
        self.assertEqual(self.client.get("/api/cameras/MT-001/state").status_code, 401)
        self.assertEqual(self.client.get("/tests").status_code, 302)
        self.csrf = self.login()
        self.assertEqual(self.client.get("/api/cameras/MT-002/state").status_code, 404)
        self.assertEqual(self.client.post("/api/cameras/MT-001/commands",
                                          json=dict(action="capture")).status_code, 400)
        self.assertEqual(self.client.get("/training").status_code, 403)
        sample = self.create_test()
        technician = self.app.test_client()
        self.login("technician", technician)
        self.assertEqual(technician.get("/training").status_code, 200)
        self.assertEqual(technician.get(f"/tests/{sample}").status_code, 404)
        self.assertNotIn(FORM["title"].encode(), technician.get("/tests").data)

    def test_self_registration_and_scoped_technician_approval(self):
        visitor = self.client
        self.assertIn(b"Create account", visitor.get("/").data)
        visitor.get("/register")
        with visitor.session_transaction() as session:
            token = session["csrf"]
        form = dict(username="New_Researcher", password="test-passphrase",
                    confirm_password="test-passphrase", role="technician", machine_id="MT-002")
        self.assertEqual(visitor.post("/register", data=form).status_code, 400)
        self.assertEqual(visitor.post("/register", data={**form, "csrf": token,
                                                        "confirm_password": "different"}).status_code, 422)
        response = visitor.post("/register", data={**form, "csrf": token})
        self.assertEqual(response.headers["Location"], "/settings")
        self.assertIn(b"Researcher", visitor.get("/settings").data)
        self.assertEqual(visitor.get("/admin/users").status_code, 403)
        self.assertEqual(visitor.get("/api/cameras/MT-002/state").status_code, 404)
        self.assertEqual(visitor.get("/tests/new").headers["Location"], "/settings")
        with visitor.session_transaction() as session:
            token = session["csrf"]
        request_form = dict(csrf=token, machine_id="mt-002")
        for _ in range(2):
            self.assertEqual(visitor.post("/settings/machine-access", data=request_form).status_code, 302)
        self.assertIn(b"Pending", visitor.get("/settings").data)
        self.assertEqual(visitor.get("/api/cameras/MT-002/state").status_code, 404)
        self.assertEqual(visitor.post("/admin/users/access",
                                      data={**request_form, "username": "new_researcher",
                                            "decision": "approve"}).status_code, 403)

        cli = self.app.test_cli_runner().invoke(
            args=["auth", "create-user", "other_tech", "--role", "technician", "--machine", "MT-001"],
            input="test-passphrase\ntest-passphrase\n",
        )
        self.assertEqual(cli.exit_code, 0, cli.output)
        other_tech = self.app.test_client()
        other_token = self.login("other_tech", other_tech)
        decision = dict(username="new_researcher", machine_id="MT-002", decision="approve")
        self.assertNotIn(b"new_researcher", other_tech.get("/admin/users").data)
        self.assertEqual(other_tech.post("/admin/users/access",
                                         data={**decision, "csrf": other_token}).status_code, 404)
        technician = self.app.test_client()
        tech_token = self.login("technician", technician)
        self.assertIn(b"new_researcher", technician.get("/admin/users").data)
        self.assertEqual(technician.post("/admin/users/access", data=decision).status_code, 400)
        technician.post("/admin/users/access", data={**decision, "csrf": tech_token, "decision": "decline"})
        self.assertIn(b"Declined", visitor.get("/settings").data)
        visitor.post("/settings/machine-access", data=request_form)
        approve = technician.post("/admin/users/access", data={**decision, "csrf": tech_token})
        self.assertEqual(approve.headers["Location"], "/admin/users")
        self.assertEqual(visitor.get("/api/cameras/MT-002/state").status_code, 200)
        self.assertEqual(visitor.get("/api/cameras/MT-001/state").status_code, 404)
        self.assertEqual(visitor.get("/tests/new").status_code, 200)
        self.assertIn(b"No pending access requests", technician.get("/admin/users").data)

    def test_registration_requires_persistence_on_render(self):
        self.app.config.update(REQUIRE_PERSISTENT_RESEARCH=True, DATABASE_URL="")
        self.assertNotIn(b"Create account", self.client.get("/").data)
        self.assertEqual(self.client.get("/register").status_code, 503)

    def test_global_technician_setup_and_password_recovery(self):
        self.app.config.update(PUBLIC_BASE_URL="https://workspace.example.org", RESEND_API_KEY="test-key",
                               PASSWORD_RESET_FROM="Research Lab <recovery@example.org>")
        result = self.app.test_cli_runner().invoke(args=[
            "auth", "provision-technician", "globaltech", "--machine", "MT-001",
            "--recovery-email", "owner@example.org",
        ])
        self.assertEqual(result.exit_code, 0, result.output or result.exception)
        prefix = "https://workspace.example.org/reset-password#"
        self.assertTrue(result.output.startswith(prefix))
        token = result.output.strip().removeprefix(prefix)
        browser = self.app.test_client()
        self.assertEqual(browser.get("/reset-password").headers["Referrer-Policy"], "no-referrer")
        with browser.session_transaction() as session:
            csrf = session["csrf"]
        form = dict(csrf=csrf, token=token, password="test-passphrase", confirm_password="test-passphrase")
        self.assertEqual(browser.post("/reset-password", data={**form, "password": "short"}).status_code, 422)
        self.assertEqual(browser.post("/reset-password", data=form).status_code, 302)
        self.login("globaltech", browser)
        self.assertIn(b"All machines", browser.get("/settings").data)
        self.assertEqual(browser.get("/api/cameras/MT-001/state").status_code, 200)
        self.assertEqual(browser.get("/api/cameras/MT-002/state").status_code, 200)
        self.assertEqual(browser.get("/api/cameras/MT-NEW/state").status_code, 404)
        self.board.post("/api/heartbeat", json={"machine_id": "MT-NEW", "camera_ready": True})
        self.assertEqual(browser.get("/api/cameras/MT-NEW/state").status_code, 200)
        self.csrf = self.login()
        self.assertEqual(self.client.get("/api/cameras/MT-NEW/state").status_code, 404)
        self.client.post("/settings/machine-access", data=dict(csrf=self.csrf, machine_id="MT-NEW"))
        self.assertIn(b"MT-NEW", browser.get("/admin/users").data)

        recovery = self.app.test_client()
        recovery.get("/forgot-password")
        with recovery.session_transaction() as session:
            recover_csrf = session["csrf"]
        with patch("routes.recovery.send_reset_email") as send:
            for username in ("unknown", "globaltech", "globaltech"):
                response = recovery.post("/forgot-password", data=dict(csrf=recover_csrf, username=username))
                self.assertIn(b"If this account has a recovery email", response.data)
            send.assert_called_once()
            recipient, link = send.call_args.args
            self.assertEqual(recipient, "owner@example.org")
            self.assertTrue(link.startswith(prefix))
        new_password = "a new private passphrase"
        form.update(csrf=recover_csrf, password=new_password, confirm_password=new_password)
        self.assertEqual(recovery.post("/reset-password", data=form).status_code, 400)
        form["token"] = link.removeprefix(prefix)
        with patch("routes.recovery.time", return_value=time.time() + 1801):
            self.assertEqual(recovery.post("/reset-password", data=form).status_code, 400)
        self.assertEqual(recovery.post("/reset-password", data=form).status_code, 302)
        self.assertEqual(browser.get("/admin/users").headers["Location"], "/login")

    def test_preview_starts_expires_and_stops(self):
        self.csrf = self.login()
        self.heartbeat()
        command_id = self.queue("start_preview")
        self.assertEqual(self.preview(command_id).status_code, 409)
        self.assertEqual(self.heartbeat().json["command"]["id"], command_id)
        self.assertEqual(self.resolve(command_id).status_code, 200)
        self.assertEqual(self.preview(command_id).status_code, 200)
        self.assertGreater(self.state()["preview_ttl_ms"], 0)
        response = self.client.get("/api/cameras/MT-001/preview")
        self.assertEqual(response.data, self.preview_bytes)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        now = time.time()
        with patch("routes.camera.time", return_value=now + 10):
            self.assertIsNone(self.state()["preview_at"])
            self.assertEqual(self.client.get("/api/cameras/MT-001/preview").status_code, 404)
        stop = self.queue("stop_preview")
        self.heartbeat(preview_token=command_id)
        self.assertEqual(self.resolve(stop).status_code, 200)
        self.assertEqual(self.preview(command_id).status_code, 409)
        restart = self.queue("start_preview")
        self.heartbeat()
        self.resolve(restart)
        self.assertIsNone(self.state()["preview_at"])
        self.assertEqual(self.preview(restart).status_code, 200)

    def test_automatic_live_view_reuses_camera_protocol_and_expires_without_viewers(self):
        self.csrf = self.login()
        self.heartbeat()
        live_url = "/api/cameras/MT-001/preview?live=1"
        self.assertEqual(self.board.get(live_url).status_code, 401)
        self.assertEqual(self.client.get(live_url).status_code, 204)
        command = self.queue("start_live")
        self.assertEqual(self.heartbeat().json["command"]["action"], "start_preview")
        self.assertEqual(self.resolve(command).status_code, 200)
        self.assertEqual(self.preview(command).status_code, 200)

        frame = self.client.get(live_url)
        self.assertEqual(frame.data, self.preview_bytes)
        self.assertGreater(int(frame.headers["X-Frame-Ttl-Ms"]), 0)
        frame_time = frame.headers["X-Frame-At"]
        self.assertEqual(self.client.get("/api/cameras/MT-001/preview",
                                         query_string={"live": "1", "after": frame_time}).status_code, 204)
        now = time.time()
        with patch("routes.camera.time", return_value=now + 12):
            self.assertEqual(self.client.get(live_url).status_code, 204)
        with patch("routes.camera.time", return_value=now + 16):
            self.assertEqual(self.preview(command).status_code, 200)
        with patch("routes.camera.time", return_value=now + 28):
            self.assertEqual(self.preview(command).status_code, 409)
        self.assertEqual(self.state()["photos"], [])
        camera_page = self.client.get("/camera").data
        self.assertIn(b'data-action="capture" type="button" disabled>Screen water sample', camera_page)
        self.assertNotIn(b'data-action="start_preview"', camera_page)
        self.assertNotIn(b'data-action="flash_on"', camera_page)

    def test_light_state_failure_expiry_and_pending_deduplication(self):
        self.csrf = self.login()
        self.heartbeat()
        flash_on = self.queue("flash_on")
        duplicate = self.client.post("/api/cameras/MT-001/commands",
                                     headers={"X-CSRF-Token": self.csrf}, json=dict(action="flash_on"))
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(self.heartbeat().json["command"]["id"], flash_on)
        self.assertEqual(self.heartbeat().json["command"]["id"], flash_on)
        self.assertEqual(self.resolve(flash_on).status_code, 200)
        self.assertEqual(self.resolve(flash_on).status_code, 200)
        self.assertIsNone(self.heartbeat(flashlight=True).json["command"])
        self.assertTrue(self.state()["device"]["flashlight"])
        self.heartbeat(flashlight=False)
        self.assertFalse(self.state()["device"]["flashlight"])
        flash_off = self.queue("flash_off")
        self.heartbeat()
        now = time.time()
        with patch("routes.camera.time", return_value=now + 26):
            self.assertEqual(self.state()["commands"][0]["status"], "expired")
            self.assertEqual(self.resolve(flash_off).status_code, 410)
        fail = self.queue("capture")
        self.heartbeat()
        self.assertEqual(self.resolve(fail, "failed").status_code, 200)
        self.assertEqual(self.state()["commands"][0]["status"], "failed")

    def test_draft_validation_capture_pdf_and_restart(self):
        self.csrf = self.login()
        response = self.client.post("/tests/new", data={**FORM, "volume": "0", "csrf": self.csrf})
        self.assertEqual(response.status_code, 422)
        sample = self.create_test(intent="draft", volume="")
        self.assertEqual(self.client.get(f"/tests/{sample}/report").status_code, 409)
        self.assertEqual(self.client.post(f"/tests/{sample}/edit",
                                          data={**FORM, "csrf": self.csrf}).status_code, 302)

        self.heartbeat()
        photo = self.queue("capture", sample)
        self.assertEqual(self.capture(photo).status_code, 404)
        command = self.heartbeat().json["command"]
        self.assertEqual(command["id"], photo)
        self.assertGreater(command["ttl_ms"], 0)
        self.assertEqual(self.resolve(photo).status_code, 409)
        self.assertEqual(self.capture(photo, b"\xff\xd8 invalid\xff\xd9").status_code, 400)
        self.assertEqual(self.capture(photo, jpeg((1601, 1200))).status_code, 400)
        self.assertEqual(self.capture(photo).status_code, 200)
        self.assertEqual(self.capture(photo).status_code, 200)
        self.assertEqual(len(self.state()["photos"]), 1)
        self.assertEqual(self.state()["photos"][0]["sample_id"], sample)
        self.assertEqual(self.client.get(f"/photographs/{photo}?download=1").data, self.evidence_bytes)
        self.assertIn(photo.encode(), self.client.get(f"/tests/{sample}").data)
        self.assertEqual(self.board.get(f"/photographs/{photo}").status_code, 302)

        with patch.object(rl_config, "pageCompression", 0):
            response = self.client.post(f"/tests/{sample}/report", data={**default_narrative(),
                                                                         "csrf": self.csrf})
        self.assertEqual(response.status_code, 302)
        url = response.headers["Location"]
        self.assertRegex(url, r"/reports/RPT-[0-9A-F]{32}$")
        response = self.client.get(url + "?file=download")
        self.assertEqual(response.mimetype, "application/pdf")
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertTrue(response.data.startswith(b"%PDF-"))
        self.assertRegex(response.data, rb"/Subtype\s*/Image\b")
        self.assertIn(b"/MediaBox [ 0 0 595.2756 841.8898 ]", response.data)
        self.assert_sample_details_in_pdf(response.data, sample)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertIn(url.encode(), self.client.get("/reports").data)

        restarted_app = create_app(self.config)
        self.addCleanup(restarted_app.extensions["database"].dispose)
        restarted = restarted_app.test_client()
        self.login(browser=restarted)
        self.assertIn(FORM["title"].encode(), restarted.get(f"/tests/{sample}").data)
        self.assertEqual(restarted.get(url + "?file=download").data, response.data)

    def test_report_with_no_image_and_regeneration(self):
        self.csrf = self.login()
        sample = self.create_test(observations=("Long observation " * 130)[:3000])
        report = f"/tests/{sample}/report"
        first = self.client.post(report, data={**default_narrative(), "csrf": self.csrf})
        second = self.client.post(report, data={**default_narrative(), "csrf": self.csrf,
                                                "reviewed_by": "A. Reviewer"})
        self.assertNotEqual(first.headers["Location"], second.headers["Location"])
        pdf = self.client.get(second.headers["Location"] + "?file=view")
        self.assertNotIn(b"/Subtype /Image", pdf.data)
        self.assertRegex(pdf.data, rb"/Count [2-9]\b")

    def test_prototype_api_can_be_disabled(self):
        self.app.config["PROTOTYPE_DEVICE_API"] = False
        self.assertEqual(self.heartbeat().status_code, 403)
        self.assertEqual(self.preview("a" * 32).status_code, 403)
        self.assertTrue(self.client.get("/health").json["ok"])

    def test_capture_queues_analysis_and_results_are_machine_scoped(self):
        self.csrf = self.login()
        sample = self.create_test()
        self.heartbeat()
        photo = self.queue("capture", sample)
        self.heartbeat()
        for _ in range(2):
            self.assertEqual(self.capture(photo).status_code, 200)
        self.assertEqual(self.state()["photos"][0]["analysis_status"], "queued")
        self.assertIn(b"Waiting for a validated detector", self.client.get(f"/analysis/{photo}").data)
        self.assertEqual(self.client.get(f"/analysis/{photo}/annotated.jpg").status_code, 404)
        self.assertEqual(self.board.get(f"/analysis/{photo}").status_code, 302)
        technician = self.app.test_client()
        self.login("technician", technician)
        self.assertEqual(technician.get(f"/analysis/{photo}").status_code, 404)

        # A test double verifies the application plumbing without asserting these are real findings.
        detector = Mock(threshold=.4)
        detector.detect.return_value = [{"label": "fibre", "confidence": .87, "box": [.1, .2, .3, .4]}]
        with self.app.app_context():
            self.assertFalse(process_one(detector, "MT-002", "test-fixture", "a" * 64))
            self.assertTrue(process_one(detector, "MT-001", "test-fixture", "a" * 64))
            self.assertFalse(process_one(detector, "MT-001", "test-fixture", "a" * 64))
        detector.detect.assert_called_once_with(self.evidence_bytes)
        self.assertEqual(self.state()["photos"][0]["analysis_status"], "completed")
        result = self.client.get(f"/analysis/{photo}")
        self.assertIn(b"87.0%", result.data)
        overlay = self.client.get(f"/analysis/{photo}/annotated.jpg")
        self.assertEqual(overlay.mimetype, "image/jpeg")
        self.assertNotEqual(overlay.data, self.evidence_bytes)
        self.assertEqual(self.client.get(f"/photographs/{photo}").data, self.evidence_bytes)
        with patch.object(rl_config, "pageCompression", 0):
            response = self.client.post(f"/tests/{sample}/report",
                                        data={**default_narrative(True), "csrf": self.csrf})
        self.assertEqual(response.status_code, 302)
        report = self.client.get(response.headers["Location"] + "?file=download")
        self.assertGreaterEqual(len(re.findall(rb"/Subtype\s*/Image\b", report.data)), 2)
        self.assertIn(b"Suspected microplastic particles detected", report.data)
        self.assertIn(b"Visual particle category", report.data)
        self.assertIn(b"(Fibre)", report.data)
        self.assertIn(b"Unconfirmed. Requires laboratory identification.", report.data)
        self.assertIn(b"Undetermined. Requires separate water-quality testing.", report.data)

    def test_camera_analysis_lease_can_be_reclaimed(self):
        self.csrf = self.login()
        self.heartbeat()
        photo = self.queue("capture")
        self.heartbeat()
        self.capture(photo)
        clock = time.time()
        with self.app.app_context():
            first = claim("MT-001")
            self.assertIsNone(claim("MT-001"))
            with patch("analysis_worker.time", return_value=clock + 301):
                second = claim("MT-001")
            self.assertNotEqual(first[1], second[1])
            finish(photo, first[1], status="completed", detections="[]")
            with database() as db:
                self.assertEqual(db.get(ParticleAnalysis, photo).status, "processing")
            detector = Mock(threshold=.4)
            detector.detect.side_effect = ValueError("test failure")
            with patch("analysis_worker.time", return_value=clock + 602):
                with self.assertLogs("analysis_worker", level="ERROR"):
                    self.assertTrue(process_one(detector, "MT-001", "test-fixture", "a" * 64))
        self.assertEqual(self.state()["photos"][0]["analysis_status"], "failed")

    def test_capture_automatically_prepares_a_scoped_lab_pdf(self):
        self.csrf = self.login()
        sample = self.create_test()
        self.heartbeat()
        photo = self.queue("capture", sample)
        self.heartbeat()
        self.assertEqual(self.capture(photo).status_code, 200)
        self.assertEqual(self.capture(photo).status_code, 200)
        self.assertEqual(self.state()["photos"][0]["lab_status"], "queued")
        url = f"/captures/{photo}/lab-report"
        self.assertIn(b"Lab report queued", self.client.get(url).data)
        self.assertEqual(self.client.get(url + "?file=pdf").status_code, 404)

        fixture = dict(scene="filter_not_visible", quality="insufficient_detail",
                       features=["specks"], focus_x=0, focus_y=0)
        self.assertEqual(summarize(fixture)[1], (.5, .5))
        self.assertNotIn("speck", summarize(fixture)[0])
        with self.app.app_context(), patch("lab_reports.read_observations", return_value=fixture) as claude:
            self.assertTrue(process_lab_report("test-key", "claude-fixture"))
            self.assertFalse(process_lab_report("test-key", "claude-fixture"))
            claude.assert_called_once_with("test-key", "claude-fixture", self.evidence_bytes)
        page = self.client.get(url)
        self.assertIn(b"Digitally enlarged crop", page.data)
        self.assertIn(b"Water Sample Screening Report", page.data)
        self.assertNotIn(b"Claude", page.data)
        self.assertNotIn(b"claude-fixture", page.data)
        self.assertNotIn(b"could not be identified", page.data)
        self.assertEqual(self.client.get(f"/photographs/{photo}").data, self.evidence_bytes)
        self.assertEqual(self.client.get(url + "?file=image").mimetype, "image/jpeg")
        with self.app.app_context(), database() as db:
            db.get(CaptureLabReport, photo).pdf = b"legacy PDF snapshot"
        with patch.object(rl_config, "pageCompression", 0):
            pdf = self.client.get(url + "?file=pdf")
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertTrue(pdf.data.startswith(b"%PDF-"))
        self.assert_sample_details_in_pdf(pdf.data, sample)
        self.assertIn(b"Screening unavailable.", pdf.data)
        self.assertGreaterEqual(len(re.findall(rb"/Subtype\s*/Image\b", pdf.data)), 2)
        self.assertEqual(self.board.get(url + "?file=pdf").status_code, 302)
        technician = self.app.test_client()
        self.login("technician", technician)
        self.assertEqual(technician.get(url + "?file=pdf").status_code, 404)

        with self.app.app_context(), database() as db:
            analysis = db.get(ParticleAnalysis, photo)
            analysis.status = "completed"
            analysis.detections = "[]"
        with patch.object(rl_config, "pageCompression", 0):
            screened_pdf = self.client.get(url + "?file=pdf")
        self.assertIn(b"No suspected particles detected", screened_pdf.data)
        self.assertIn(b"Undetermined. Requires separate water-quality testing.", screened_pdf.data)
        self.assertNotIn(b"Screening unavailable.", screened_pdf.data)

        result = self.client.post(f"/tests/{sample}/report", data={**default_narrative(), "csrf": self.csrf})
        self.assertEqual(result.status_code, 302)
        pdf = self.client.get(result.headers["Location"] + "?file=download")
        self.assertGreaterEqual(len(re.findall(rb"/Subtype\s*/Image\b", pdf.data)), 2)

    def assert_sample_details_in_pdf(self, pdf, sample_id):
        fields = ("title", "institution", "water_source", "location", "collection_date",
                  "test_date", "researcher", "contact", "observations")
        values = [FORM[field] for field in fields]
        values.extend([f"{FORM['volume']} mL", f"{FORM['pore_size']} ", FORM["machine_id"], sample_id])
        for value in values:
            with self.subTest(pdf_value=value):
                self.assertIn(value.encode(), pdf)

    def test_temporary_claude_failure_requeues_without_losing_capture(self):
        self.csrf = self.login()
        self.heartbeat()
        photo = self.queue("capture")
        self.heartbeat()
        self.capture(photo)
        with self.app.app_context(), patch("lab_reports.read_observations",
                                          side_effect=ClaudeError("Claude unavailable.", retry=True)):
            self.assertTrue(process_lab_report("test-key", "claude-fixture"))
            self.assertFalse(process_lab_report("test-key", "claude-fixture"))
            with database() as db:
                job = db.get(CaptureLabReport, photo)
                self.assertEqual(job.status, "queued")
                self.assertEqual(job.attempts, 1)
        self.assertEqual(self.client.get(f"/photographs/{photo}").data, self.evidence_bytes)

    def test_technician_dataset_annotation_and_yolo_export(self):
        token = self.login("technician")
        response = self.client.post("/training", data=dict(
            csrf=token, name="Membranes", machine_id="MT-002", classes="fibre, fragment",
        ))
        self.assertEqual(response.status_code, 302)
        dataset_url = response.headers["Location"]

        def add_image(name, group, split):
            return self.client.post(dataset_url + "/images", data=dict(
                csrf=token, name=name, group=group, split=split, photo=(io.BytesIO(self.preview_bytes), "image.jpg"),
            ))

        self.assertEqual(add_image("Membrane one", "source-1", "train").status_code, 302)
        self.assertEqual(add_image("Another crop", "source-1", "val").status_code, 409)
        self.assertEqual(add_image("Clean membrane", "source-2", "val").status_code, 302)
        self.assertEqual(self.client.get(dataset_url + "/export").status_code, 409)
        html = self.client.get(dataset_url).get_data(as_text=True)
        edit_links = re.findall(f'href="({dataset_url}/images/[0-9a-f]+)"', html)
        self.assertEqual(len(edit_links), 2)
        clean, annotated = edit_links
        self.assertEqual(self.client.get(clean + "?jpeg=1").mimetype, "image/jpeg")
        box = json.dumps([[0, .25, .25, .75, .75]])
        for url, annotations in [(clean, "[]"), (annotated, box)]:
            response = self.client.post(url, data=dict(csrf=token, original="[]", annotations=annotations))
            self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        self.assertEqual(self.client.post(annotated, data=dict(
            csrf=token, original="[]", annotations=box,
        )).status_code, 409)
        response = self.client.get(dataset_url + "/export")
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        with ZipFile(io.BytesIO(response.data)) as archive:
            train_label, = [name for name in archive.namelist() if name.startswith("labels/train/")]
            val_label, = [name for name in archive.namelist() if name.startswith("labels/val/")]
            self.assertEqual(archive.read(train_label), b"0 0.50000000 0.50000000 0.50000000 0.50000000\n")
            self.assertEqual(archive.read(val_label), b"")
            self.assertEqual(json.loads(archive.read("dataset.yaml"))["names"]["0"], "fibre")
        new = self.client.post("/training", data=dict(
            csrf=token, name="Imported membranes", machine_id="MT-002", classes="fibre, fragment",
        )).headers["Location"]
        imported = self.client.post(new + "/import", data=dict(
            csrf=token, archive=(io.BytesIO(response.data), "dataset.zip"),
        ))
        self.assertEqual(imported.status_code, 302, imported.get_data(as_text=True))
        self.assertIn(b"2 images", self.client.get(new).data)
        reexport = self.client.get(new + "/export")
        self.addCleanup(reexport.close)
        self.assertEqual(reexport.status_code, 200)
        researcher = self.app.test_client()
        self.login(browser=researcher)
        self.assertEqual(researcher.get(dataset_url + "/export").status_code, 403)


if __name__ == "__main__":
    unittest.main()
