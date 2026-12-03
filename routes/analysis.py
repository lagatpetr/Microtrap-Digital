import io
import json
from collections import Counter
from pathlib import Path
from time import time

import click
from flask import Blueprint, abort, g, redirect, render_template, send_file, url_for
from PIL import Image, ImageDraw
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from models import ParticleAnalysis, Photograph, database
from routes.auth import assigned, signed_in

bp = Blueprint("analysis", __name__)


@bp.get("/analysis")
@signed_in
def index():
    with database() as db:
        captures = db.execute(select(Photograph, ParticleAnalysis)
                              .outerjoin(ParticleAnalysis, ParticleAnalysis.photo_id == Photograph.id)
                              .where(Photograph.machine_id.in_(g.machines))
                              .order_by(Photograph.received_at.desc()).limit(50)).all()
    return render_template("particle_analyses.html", captures=captures)


def get_photo(db, photo_id):
    photo = db.get(Photograph, photo_id)
    if not photo:
        abort(404)
    assigned(photo.machine_id)
    return photo


def annotated_jpeg(jpeg, detections):
    with Image.open(io.BytesIO(jpeg)) as original:
        image = original.convert("RGB")
    draw = ImageDraw.Draw(image)
    width, height = image.size
    for number, detection in enumerate(detections, 1):
        x1, y1, x2, y2 = detection["box"]
        left, top = int(x1 * (width - 1)), int(y1 * (height - 1))
        draw.rectangle((left, top, int(x2 * (width - 1)), int(y2 * (height - 1))),
                       outline="#2DD4BF", width=max(2, width // 400))
        draw.text((left + 2, max(0, top - 14)), str(number), fill="white", stroke_width=2, stroke_fill="#0B141C")
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=92)
    return output.getvalue()


@bp.get("/analysis/<photo_id>")
@signed_in
def view(photo_id):
    with database() as db:
        photo = get_photo(db, photo_id)
        result = db.get(ParticleAnalysis, photo_id)
    detections = json.loads(result.detections) if result and result.status == "completed" else []
    counts = Counter(item["label"] for item in detections)
    return render_template("particle_result.html", photo=photo, result=result, detections=detections, counts=counts)


@bp.get("/analysis/<photo_id>/annotated.jpg")
@signed_in
def annotated(photo_id):
    with database() as db:
        photo = get_photo(db, photo_id)
        result = db.get(ParticleAnalysis, photo_id)
        if not result or result.status != "completed":
            abort(404, "Analysis is unavailable for this photograph.")
        image = annotated_jpeg(photo.jpeg, json.loads(result.detections))
    return send_file(io.BytesIO(image), mimetype="image/jpeg", download_name=f"{photo_id}-analysis.jpg")


@bp.post("/analysis/<photo_id>/queue")
@signed_in
def queue(photo_id):
    try:
        with database() as db:
            get_photo(db, photo_id)
            job = db.get(ParticleAnalysis, photo_id)
            if not job:
                db.add(ParticleAnalysis(photo_id=photo_id, status="queued", queued_at=time()))
            elif job.status == "failed":
                db.execute(update(ParticleAnalysis).where(ParticleAnalysis.photo_id == photo_id,
                                                          ParticleAnalysis.status == "failed")
                           .values(status="queued", queued_at=time(), attempts=0, completed_at=None,
                                   model_version=None, model_sha256=None, threshold=None, message=None))
    except IntegrityError:
        # A second request can queue the same older capture concurrently.
        pass
    return redirect(url_for("analysis.view", photo_id=photo_id))


@bp.cli.command("work")
@click.argument("model", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--version", required=True, help="Evaluated model version in AI Training Studio.")
@click.option("--threshold", required=True, type=click.FloatRange(0, 1, min_open=True))
@click.option("--once", is_flag=True, help="Process at most one queued capture.")
def work(model, version, threshold, once):
    """Process automatic microplastic screening jobs on a research computer."""
    from analysis_worker import run_worker

    run_worker(model, version, threshold, once)
