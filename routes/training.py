import io
import json
import math
import re
from collections import Counter
from functools import wraps
from pathlib import PurePosixPath
from tempfile import SpooledTemporaryFile
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import yaml
from flask import Blueprint, abort, g, redirect, render_template, request, send_file, url_for
from PIL import Image
from sqlalchemy import select, update

from models import ModelCandidate, Photograph, TrainingDataset, TrainingImage, database
from routes.auth import assigned, signed_in

bp = Blueprint("training", __name__, url_prefix="/training")
SPLITS = ("train", "val", "test")
DEFAULT_CLASSES = "fibre, fragment, bead, pellet, film"


def technician(view):
    @signed_in
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user.role != "technician":
            abort(403, "Technician access required.")
        return view(*args, **kwargs)
    return wrapped


def dataset_for(db, dataset_id, lock=False):
    if lock and db.bind.dialect.name == "sqlite":
        db.execute(update(TrainingDataset).where(TrainingDataset.id == dataset_id)
                   .values(name=TrainingDataset.name))
    dataset = db.get(TrainingDataset, dataset_id, with_for_update=lock)
    if not dataset:
        abort(404)
    assigned(dataset.machine_id)
    return dataset


@bp.before_request
def uploads_limit():
    # Flask parses the multipart form during CSRF validation, so set the limit first.
    if request.endpoint == "training.add_image":
        request.max_content_length = 5 * 1024 * 1024
    if request.endpoint == "training.import_dataset":
        request.max_content_length = 26 * 1024 * 1024

@bp.route("", methods=["GET", "POST"])
@technician
def studio():
    with database() as db:
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            machine = request.form.get("machine_id", "")
            assigned(machine)
            classes = [part.strip().lower() for part in request.form.get("classes", "").split(",")]
            if (not 1 <= len(name) <= 100 or not 1 <= len(classes) <= 24
                    or any(not re.fullmatch(r"[a-z][a-z0-9 _-]{0,39}", label) for label in classes)
                    or len(set(classes)) != len(classes)):
                abort(400, "Enter a dataset name and a comma-separated list of unique class names.")
            dataset = TrainingDataset(id=uuid4().hex, machine_id=machine, name=name, classes=json.dumps(classes))
            db.add(dataset)
            return redirect(url_for("training.dataset", dataset_id=dataset.id))
        datasets = db.scalars(select(TrainingDataset).where(TrainingDataset.machine_id.in_(g.machines))
                              .order_by(TrainingDataset.name)).all()
    return render_template("training.html", datasets=datasets, default_classes=DEFAULT_CLASSES)


@bp.get("/<dataset_id>")
@technician
def dataset(dataset_id):
    with database() as db:
        data = dataset_for(db, dataset_id)
        images = db.scalars(select(TrainingImage).where(TrainingImage.dataset_id == dataset_id)
                            .order_by(TrainingImage.name)).all()
        source_photos = db.execute(
            select(Photograph.id, Photograph.sample_id, Photograph.received_at)
            .where(Photograph.machine_id == data.machine_id).order_by(Photograph.received_at.desc()).limit(100)
        ).all()
        models = db.scalars(select(ModelCandidate).where(ModelCandidate.dataset_id == dataset_id)
                            .order_by(ModelCandidate.version)).all()
    classes = json.loads(data.classes)
    stats = Counter(box[0] for image in images if image.reviewed for box in json.loads(image.annotations))
    split_counts = Counter(image.split for image in images)
    return render_template("dataset.html", dataset=data, images=images, photos=source_photos,
                           classes=classes, stats=stats, split_counts=split_counts, splits=SPLITS,
                           models=[(model, json.loads(model.metrics)) for model in models])


def decode_image(stream):
    try:
        with Image.open(stream, formats=["JPEG", "PNG"]) as image:
            width, height = image.size
            if not (0 < width <= 4096 and 0 < height <= 4096 and width * height <= 10_000_000):
                abort(400, "Image dimensions exceed the training upload limit.")
            output = io.BytesIO()
            image.convert("RGB").save(output, "JPEG", quality=94)
    except (OSError, ValueError, Image.DecompressionBombError):
        abort(400, "Upload a valid JPEG or PNG image.")
    return output.getvalue(), width, height


@bp.post("/<dataset_id>/images")
@technician
def add_image(dataset_id):
    photo_id = request.form.get("photo_id") or None
    upload = request.files.get("photo")
    split = request.form.get("split")
    name = request.form.get("name", "").strip()
    group_name = request.form.get("group", "").strip().casefold()
    if split not in SPLITS or len(name) > 100 or len(group_name) > 100 or bool(photo_id) == bool(upload):
        abort(400, "Choose one evidence photograph or upload one image, and select a split.")
    with database() as db:
        data = dataset_for(db, dataset_id, lock=True)
        if photo_id:
            photo = db.get(Photograph, photo_id)
            if not photo or data.machine_id != photo.machine_id:
                abort(404)
            if db.scalar(select(TrainingImage.id).where(TrainingImage.dataset_id == dataset_id,
                                                       TrainingImage.photo_id == photo_id)):
                abort(409, "This evidence photograph already belongs to the dataset.")
            name = name or f"Capture {photo.id[:8]}"
            group_name = photo.sample_id.casefold() if photo.sample_id else group_name
            jpeg, width, height = None, photo.width, photo.height
        else:
            name = name or (upload.filename or "Uploaded photograph")[:100]
            jpeg, width, height = decode_image(upload.stream)
        if not group_name:
            abort(400, "Enter a source group for photographs without an associated sample.")
        existing = db.scalar(select(TrainingImage.split).where(TrainingImage.dataset_id == dataset_id,
                                                              TrainingImage.group_name == group_name).limit(1))
        if existing and existing != split:
            abort(409, f"This source group already belongs to the {existing} split.")
        db.add(TrainingImage(id=uuid4().hex, dataset_id=dataset_id, photo_id=photo_id, name=name,
                             group_name=group_name, split=split, jpeg=jpeg, width=width, height=height,
                             annotations="[]", reviewed=False))
    return redirect(url_for("training.dataset", dataset_id=dataset_id))


IMAGE_PATH = re.compile(r"images/(train|val|test)/([^/]{1,100})\.(jpe?g|png)", re.IGNORECASE)


def yolo_annotations(content, num_classes):
    rows = content.decode("utf-8").splitlines()
    if len(rows) > 250:
        raise ValueError
    boxes = []
    for row in rows:
        if not row.strip():
            continue
        category, x, y, w, h = row.split()
        kind = int(category)
        x, y, w, h = map(float, (x, y, w, h))
        bounds = (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
        if (not 0 <= kind < num_classes or not (w > 0 and h > 0)
                or any(not -1e-7 <= value <= 1 + 1e-7 for value in bounds)):
            raise ValueError
        boxes.append([kind, *(min(1, max(0, value)) for value in bounds)])
    return json.dumps(boxes, separators=(",", ":"))


@bp.post("/<dataset_id>/import")
@technician
def import_dataset(dataset_id):
    upload = request.files.get("archive")
    if not upload:
        abort(400, "Choose a YOLO dataset ZIP.")
    try:
        with ZipFile(upload.stream) as archive, database() as db:
            entries = archive.infolist()
            files = {item.filename: item for item in entries}
            if (len(files) != len(entries) or len(entries) > 400
                    or sum(item.file_size for item in entries) > 50 * 1024 * 1024):
                abort(400, "The ZIP has duplicate paths or exceeds the dataset import limits.")
            config = files.get("dataset.yaml") or files.get("data.yaml")
            manifest = files.get("groups.json")
            if not config or config.file_size > 16_384 or (manifest and manifest.file_size > 32_768):
                abort(400, "Place dataset.yaml or data.yaml at the root of the archive.")
            metadata = yaml.safe_load(archive.read(config))
            if not isinstance(metadata, dict):
                raise ValueError
            names = metadata.get("names")
            if isinstance(names, dict):
                names = [names.get(index, names.get(str(index))) for index in range(len(names))]
            data = dataset_for(db, dataset_id, lock=True)
            classes = json.loads(data.classes)
            if (not isinstance(names, list) or any(not isinstance(label, str) for label in names)
                    or [label.strip().lower() for label in names] != classes):
                abort(400, "The archive class names and order must match this dataset.")
            groups = json.loads(archive.read(manifest)) if manifest else {}
            if not isinstance(groups, dict):
                raise ValueError
            split_for_group = dict(db.execute(select(TrainingImage.group_name, TrainingImage.split)
                                              .where(TrainingImage.dataset_id == dataset_id)).all())
            items = [(item, IMAGE_PATH.fullmatch(item.filename)) for item in entries]
            image_items = [(item, match) for item, match in items if match]
            if not 1 <= len(image_items) <= 100:
                abort(400, "Include 1–100 JPEG or PNG files in images/train, images/val, or images/test.")
            seen = set()
            for item, match in image_items:
                split, stem, _ = match.groups()
                split = split.lower()
                group = groups.get(item.filename, stem)
                if not isinstance(group, str) or not 1 <= len(group.strip()) <= 100:
                    raise ValueError
                group = group.strip().casefold()
                if split_for_group.setdefault(group, split) != split:
                    abort(409, "A source group belongs to more than one split.")
                label = f"labels/{split}/{stem}.txt"
                if label in seen or (label in files and files[label].file_size > 16_384):
                    raise ValueError
                seen.add(label)
                annotations = yolo_annotations(archive.read(label), len(classes)) if label in files else "[]"
                jpeg, width, height = decode_image(io.BytesIO(archive.read(item)))
                db.add(TrainingImage(id=uuid4().hex, dataset_id=dataset_id,
                                     name=PurePosixPath(item.filename).name, group_name=group,
                                     split=split, jpeg=jpeg, width=width, height=height,
                                     annotations=annotations, reviewed=label in files))
                db.flush()
    except (BadZipFile, ValueError, RecursionError, RuntimeError, yaml.YAMLError):
        abort(400, "Use a valid YOLO ZIP with normalized bounding-box labels.")
    return redirect(url_for("training.dataset", dataset_id=dataset_id))


def boxes_from_form(num_classes):
    try:
        boxes = json.loads(request.form.get("annotations", ""))
    except (ValueError, RecursionError):
        abort(400, "Invalid annotation data.")
    if not isinstance(boxes, list) or len(boxes) > 250:
        abort(400, "An image may contain up to 250 annotations.")
    for box in boxes:
        if not isinstance(box, list) or len(box) != 5 or type(box[0]) is not int or not 0 <= box[0] < num_classes:
            abort(400, "Invalid annotation class.")
        coords = box[1:]
        if any(type(value) not in (int, float) or not 0 <= value <= 1 for value in coords):
            abort(400, "Annotation coordinates must be within the image.")
        x1, y1, x2, y2 = coords
        if x2 <= x1 or y2 <= y1:
            abort(400, "Each annotation must have a positive width and height.")
    return json.dumps(boxes, separators=(",", ":"))


@bp.route("/<dataset_id>/images/<image_id>", methods=["GET", "POST"])
@technician
def annotate(dataset_id, image_id):
    with database() as db:
        data = dataset_for(db, dataset_id)
        image = db.get(TrainingImage, image_id)
        if not image or image.dataset_id != dataset_id:
            abort(404)
        classes = json.loads(data.classes)
        if request.method == "POST":
            annotations = boxes_from_form(len(classes))
            if request.form.get("original") != image.annotations:
                abort(409, "Someone else edited the annotations. Reload the image and try again.")
            changed = db.execute(update(TrainingImage).where(TrainingImage.id == image_id,
                                                            TrainingImage.annotations == image.annotations)
                                 .values(annotations=annotations, reviewed=True))
            if changed.rowcount != 1:
                abort(409, "Someone else edited the annotations. Reload the image and try again.")
            return redirect(url_for("training.dataset", dataset_id=dataset_id))
        if request.args.get("jpeg") == "1":
            jpeg = db.get(Photograph, image.photo_id).jpeg if image.photo_id else image.jpeg
            return send_file(io.BytesIO(jpeg), mimetype="image/jpeg")
    return render_template("annotation.html", dataset=data, image=image, classes=classes)


@bp.get("/<dataset_id>/export")
@technician
def export(dataset_id):
    output = SpooledTemporaryFile(max_size=4 * 1024 * 1024)
    try:
        with database() as db, ZipFile(output, "w") as archive:
            data = dataset_for(db, dataset_id)
            images = db.scalars(select(TrainingImage).where(TrainingImage.dataset_id == dataset_id,
                                                            TrainingImage.reviewed.is_(True))
                                .execution_options(yield_per=10))
            counts = Counter()
            groups = {}
            for image in images:
                counts[image.split] += 1
                stem = f"{image.split}/{image.id}"
                jpeg = db.get(Photograph, image.photo_id).jpeg if image.photo_id else image.jpeg
                image_path = f"images/{stem}.jpg"
                archive.writestr(image_path, jpeg)
                groups[image_path] = image.group_name
                labels = []
                for category, x1, y1, x2, y2 in json.loads(image.annotations):
                    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
                    labels.append(f"{category} {cx:.8f} {cy:.8f} {x2 - x1:.8f} {y2 - y1:.8f}")
                archive.writestr(f"labels/{stem}.txt", "\n".join(labels) + ("\n" if labels else ""))
                db.expire(image, ["jpeg"])
            if not counts["train"] or not counts["val"]:
                abort(409, "Review at least one training image and one validation image before exporting.")
            config = {
                "train": "images/train", "val": "images/val",
                "names": dict(enumerate(json.loads(data.classes))),
            }
            if counts["test"]:
                config["test"] = "images/test"
            archive.writestr("dataset.yaml", json.dumps(config, indent=2) + "\n")
            archive.writestr("groups.json", json.dumps(groups, indent=2) + "\n")
        output.seek(0)
        return send_file(output, mimetype="application/zip", as_attachment=True,
                         download_name=f"microtrap-dataset-{dataset_id}.zip")
    except Exception:
        output.close()
        raise


@bp.post("/<dataset_id>/models")
@technician
def register_model(dataset_id):
    version = request.form.get("version", "").strip()
    provenance = request.form.get("provenance", "").strip()
    license_name = request.form.get("license", "").strip()
    sha = request.form.get("sha256", "").strip().lower()
    try:
        input_size = int(request.form.get("input_size", ""))
        metrics = json.loads(request.form.get("metrics", ""))
        if not isinstance(metrics, dict) or not isinstance(metrics.get("val"), dict):
            raise ValueError
        # Accepted metrics must be measured values from a validation run.
        for key in ("precision", "recall", "mAP50", "mAP50-95"):
            value = metrics["val"].get(key)
            if type(value) not in (int, float) or not 0 <= value <= 1 or not math.isfinite(value):
                raise ValueError
        metrics_json = json.dumps(metrics, allow_nan=False)
    except (ValueError, RecursionError):
        abort(400, "Enter an input size and valid evaluation JSON from the training script.")
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", version)
            or not 1 <= len(provenance) <= 400 or not 1 <= len(license_name) <= 100
            or not re.fullmatch(r"[0-9a-f]{64}", sha) or not 32 <= input_size <= 4096):
        abort(400, "Enter a valid model version, source, license, input size, and SHA-256 digest.")
    with database() as db:
        dataset_for(db, dataset_id, lock=True)
        if db.scalar(select(ModelCandidate.id).where(ModelCandidate.dataset_id == dataset_id,
                                                    ModelCandidate.version == version)):
            abort(409, "A model with that version has already been registered for this dataset.")
        db.add(ModelCandidate(id=uuid4().hex, dataset_id=dataset_id, version=version,
                              provenance=provenance, license=license_name, input_size=input_size,
                              artifact_sha256=sha, metrics=metrics_json))
    return redirect(url_for("training.dataset", dataset_id=dataset_id))
