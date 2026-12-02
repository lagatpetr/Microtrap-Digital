import os
import secrets
from datetime import timedelta

from flask import Flask, g, jsonify, render_template, request
from sqlalchemy import func, select
from werkzeug.exceptions import HTTPException

from models import WaterTest, database, env_flag, init_db
from routes import auth, camera, recovery, research, training


def create_app(config=None):
    app = Flask(__name__)
    on_render = env_flag("RENDER")
    app.config.from_mapping(
        SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32),
        DATABASE_URL=os.getenv("DATABASE_URL", ""),
        PUBLIC_BASE_URL=os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL", ""),
        RESEND_API_KEY=os.getenv("RESEND_API_KEY", ""),
        PASSWORD_RESET_FROM=os.getenv("PASSWORD_RESET_FROM", ""),
        PROTOTYPE_DEVICE_API=env_flag("PROTOTYPE_DEVICE_API", "1"),
        REQUIRE_PERSISTENT_RESEARCH=on_render,
        SESSION_COOKIE_SECURE=env_flag("SESSION_COOKIE_SECURE", "1" if on_render else "0"),
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    if config:
        app.config.update(config)
    init_db(app)
    camera.init_preview(app)
    auth.bp.cli.add_command(recovery.provision_technician)
    for blueprint in (auth.bp, camera.bp, recovery.bp, research.bp, training.bp):
        app.register_blueprint(blueprint)
    app.jinja_env.globals.update(csrf_token=auth.csrf_token, registration_available=auth.registration_available)
    app.add_template_filter(camera.timestamp, "iso_timestamp")

    @app.get("/")
    def home():
        tests, reports, count = [], [], None
        if g.user:
            with database() as db:
                scope = WaterTest.machine_id.in_(g.machines)
                tests = db.scalars(select(WaterTest).where(scope)
                                   .order_by(WaterTest.created_at.desc()).limit(5)).all()
                count = db.scalar(select(func.count()).select_from(WaterTest).where(
                    scope, WaterTest.status == "completed"))
                reports = db.execute(research.report_list(scope).limit(5)).all()
        return render_template("index.html", tests=tests, reports=reports, test_count=count)

    @app.get("/health")
    def health():
        return jsonify(ok=True, project="Microtrap Digital", status="running")

    @app.get("/analysis")
    @auth.signed_in
    def analysis():
        return render_template("status.html", page="AI Analysis", message="AI detection is not configured.",
                               detail="A microplastic-specific model must be validated on representative membrane photographs before enabling inference.")

    @app.after_request
    def private_responses(response):
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "no-referrer" if request.endpoint == "recovery.reset_password" else "same-origin"
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        if request.path.startswith("/api/"):
            return jsonify(error=error.description), error.code
        return render_template("status.html", page=error.name, message=error.description), error.code

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
