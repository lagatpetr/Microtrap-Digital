"""Run capture analysis on a research computer and write results to the workspace database."""
import json
import logging
from hashlib import file_digest
from time import sleep, time
from uuid import uuid4

import click
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import OperationalError

from models import ModelCandidate, ParticleAnalysis, Photograph, TrainingDataset, database

LEASE_SECONDS = 300
MAX_ATTEMPTS = 3
logger = logging.getLogger(__name__)


def claim(machine):
    now = time()
    claim_id = uuid4().hex
    Analysis = ParticleAnalysis
    stale = and_(Analysis.status == "processing", Analysis.lease_until <= now)
    belongs = Analysis.photo_id.in_(select(Photograph.id).where(Photograph.machine_id == machine))
    eligible = and_(belongs, Analysis.attempts < MAX_ATTEMPTS, or_(Analysis.status == "queued", stale))
    with database() as db:
        expired = select(Analysis.photo_id).where(belongs, stale, Analysis.attempts >= MAX_ATTEMPTS)
        db.execute(update(Analysis).where(Analysis.photo_id.in_(expired)).values(
            status="failed", claim_id=None, lease_until=None, message="The detector did not finish this capture.",
        ))
        next_job = select(Analysis.photo_id).where(eligible).order_by(Analysis.queued_at).limit(1)
        photo_id = db.scalar(update(Analysis).where(Analysis.photo_id == next_job.scalar_subquery(), eligible)
                             .values(status="processing", claim_id=claim_id, lease_until=now + LEASE_SECONDS,
                                     attempts=Analysis.attempts + 1)
                             .returning(Analysis.photo_id))
        if photo_id:
            return photo_id, claim_id, db.get(Photograph, photo_id).jpeg
    return None


def finish(photo_id, claim_id, **values):
    with database() as db:
        db.execute(update(ParticleAnalysis).where(ParticleAnalysis.photo_id == photo_id,
                                                 ParticleAnalysis.claim_id == claim_id)
                   .values(claim_id=None, lease_until=None, completed_at=time(), **values))


def process_one(detector, machine, version, fingerprint):
    job = claim(machine)
    if not job:
        return False
    photo_id, claim_id, jpeg = job
    metadata = dict(model_version=version, model_sha256=fingerprint, threshold=detector.threshold)
    try:
        detections = json.dumps(detector.detect(jpeg), allow_nan=False, separators=(",", ":"))
    except Exception:
        logger.exception("Detector failed for capture %s", photo_id)
        finish(photo_id, claim_id, status="failed", message="The detector could not analyze this image.",
               **metadata)
    else:
        finish(photo_id, claim_id, status="completed", detections=detections, message=None, **metadata)
    return True


def run_worker(model, version, threshold, once):
    if not 0 < threshold <= 1:
        raise click.ClickException("Supply a valid detector threshold between zero and one.")
    try:
        from onnx_detector import YoloDetector
    except ImportError as error:
        raise click.ClickException("Install requirements-analysis.txt on the inference computer.") from error

    with model.open("rb") as artifact:
        fingerprint = file_digest(artifact, "sha256").hexdigest()
    with database() as db:
        candidates = db.execute(select(TrainingDataset.machine_id, TrainingDataset.classes)
                                .join(ModelCandidate, ModelCandidate.dataset_id == TrainingDataset.id)
                                .where(ModelCandidate.version == version,
                                       ModelCandidate.artifact_sha256 == fingerprint)).all()
    if len(candidates) != 1:
        raise click.ClickException("Register this evaluated ONNX model once in AI Training Studio using its version and SHA-256.")
    machine, class_data = candidates[0]
    try:
        detector = YoloDetector(model, json.loads(class_data), threshold)
    except (ValueError, RuntimeError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(f"Analyzing captures from {machine} with {version}.")
    while True:
        try:
            processed = process_one(detector, machine, version, fingerprint)
        except OperationalError:
            if once:
                raise click.ClickException("The workspace database is unavailable.") from None
            logger.warning("Analysis worker lost the database connection. Retrying.")
            sleep(10)
            continue
        if once:
            break
        if not processed:
            sleep(3)
