import os
import secrets
from datetime import timedelta

from flask import Flask, g, jsonify, render_template, request
from sqlalchemy import func, select
from werkzeug.exceptions import HTTPException

from lab_reports import install_worker
from models import ParticleAnalysis, Photograph, WaterTest, database, env_flag, init_db
from routes import analysis, auth, camera, controller, lab, recovery, research, training


def create_app(config=None):
    app = Flask(__name__)
    on_render = env_flag("RENDER")
    app.config.from_mapping(
        SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32),
        DATABASE_URL=os.getenv("DATABASE_URL", ""),
        PUBLIC_BASE_URL=os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL", ""),
        RESEND_API_KEY=os.getenv("RESEND_API_KEY", ""),
        PASSWORD_RESET_FROM=os.getenv("PASSWORD_RESET_FROM", ""),
        ANTHROPIC_API_KEY=os.getenv("ANTHROPIC_API_KEY", ""),
        ANTHROPIC_LAB_MODEL=os.getenv("ANTHROPIC_LAB_MODEL", "claude-haiku-4-5-20251001"),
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
    install_worker(app)
    camera.init_preview(app)
    auth.bp.cli.add_command(recovery.provision_technician)
    for blueprint in (analysis.bp, auth.bp, camera.bp, controller.bp, lab.bp, recovery.bp, research.bp, training.bp):
        app.register_blueprint(blueprint)
    app.jinja_env.globals.update(csrf_token=auth.csrf_token, registration_available=auth.registration_available)
    app.add_template_filter(camera.timestamp, "iso_timestamp")

    @app.get("/")
    def home():
        tests, reports, count = [], [], None
        analysis_count, last_model = None, None
        if g.user:
            with database() as db:
                scope = WaterTest.machine_id.in_(g.machines)
                tests = db.scalars(select(WaterTest).where(scope)
                                   .order_by(WaterTest.created_at.desc()).limit(5)).all()
                count = db.scalar(select(func.count()).select_from(WaterTest).where(
                    scope, WaterTest.status == "completed"))
                reports = db.execute(research.report_list(scope).limit(5)).all()
                completed = (select(ParticleAnalysis.model_version)
                             .join(Photograph, Photograph.id == ParticleAnalysis.photo_id)
                             .where(Photograph.machine_id.in_(g.machines), ParticleAnalysis.status == "completed"))
                analysis_count = db.scalar(select(func.count()).select_from(completed.subquery()))
                last_model = db.scalar(completed.order_by(ParticleAnalysis.completed_at.desc()).limit(1))
        return render_template("index.html", tests=tests, reports=reports, test_count=count,
                               analysis_count=analysis_count, last_model=last_model)

    @app.get("/health")
    def health():
        return jsonify(ok=True, project="Microtrap Digital", status="running")

    @app.after_request
    def private_responses(response):
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        sensitive_links = {"recovery.reset_password", "controller.pair"}
        response.headers["Referrer-Policy"] = ("no-referrer" if request.endpoint in sensitive_links
                                               else "same-origin")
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
