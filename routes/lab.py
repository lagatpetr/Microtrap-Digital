import io
from time import time

from flask import Blueprint, abort, current_app, redirect, render_template, request, send_file, url_for
from sqlalchemy import update

from models import CaptureLabReport, database
from routes.analysis import get_photo
from routes.auth import signed_in

bp = Blueprint("lab", __name__)


@bp.get("/captures/<photo_id>/lab-report")
@signed_in
def report(photo_id):
    output = request.args.get("file")
    with database() as db:
        photo = get_photo(db, photo_id)
        result = db.get(CaptureLabReport, photo.id)
        if not result:
            abort(404, "This capture has no automatic lab report.")
        if output in ("pdf", "image"):
            if result.status != "completed":
                abort(404, "The lab report is not ready.")
            if output == "image":
                return send_file(io.BytesIO(result.image), mimetype="image/jpeg")
            return send_file(io.BytesIO(result.pdf), mimetype="application/pdf", as_attachment=True,
                             download_name=f"{photo_id}-lab-report.pdf")
    return render_template("capture_lab_report.html", photo=photo, result=result,
                           enabled=bool(current_app.config["ANTHROPIC_API_KEY"]))


@bp.post("/captures/<photo_id>/lab-report/retry")
@signed_in
def retry(photo_id):
    if not current_app.config["ANTHROPIC_API_KEY"]:
        abort(409, "The Anthropic API key is not configured.")
    with database() as db:
        get_photo(db, photo_id)
        db.execute(update(CaptureLabReport).where(CaptureLabReport.photo_id == photo_id,
                                                  CaptureLabReport.status == "failed")
                   .values(status="queued", available_at=time(), attempts=0, message=None))
    return redirect(url_for("lab.report", photo_id=photo_id))
