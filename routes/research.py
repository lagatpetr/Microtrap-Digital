import io
import json
import time
from datetime import date
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from flask import Blueprint, abort, g, redirect, render_template, request, send_file, url_for
from sqlalchemy import select, update

from models import CaptureLabReport, ParticleAnalysis, Photograph, Report, WaterTest, database
from report_generator import build_pdf, default_narrative
from routes.analysis import annotated_jpeg
from routes.auth import assigned, machine_id, signed_in

bp = Blueprint("research", __name__)

FIELDS = (
    ("institution", "Institution or client", "text", 150),
    ("title", "Water test title", "text", 150),
    ("water_source", "Water source", "text", 150),
    ("location", "Collection location", "text", 200),
    ("collection_date", "Collection date", "date", 10),
    ("test_date", "Test date", "date", 10),
    ("volume", "Sample volume (mL)", "number", 20),
    ("pore_size", "Filter membrane pore size (µm)", "number", 20),
    ("researcher", "Researcher name", "text", 150),
    ("contact", "Contact information (optional)", "text", 200),
    ("observations", "Additional observations (optional)", "textarea", 3000),
)
REQUIRED = {key for key, _, _, _ in FIELDS} - {"contact", "observations"}
NARRATIVE = (
    ("methodology", "Methodology", 1800),
    ("interpretation", "Interpretation", 1800),
    ("recommendations", "Recommendations", 1800),
    ("reviewed_by", "Reviewed by (optional)", 150),
)


def form_values(fields):
    return {field: request.form.get(field, "").strip() for field, *_ in fields}


def validate_test(values, completing):
    for name, label, kind, limit in FIELDS:
        value = values[name]
        if len(value) > limit:
            return f"{label} must be at most {limit} characters."
        if not value:
            if completing and name in REQUIRED:
                return f"{label} is required to complete the test."
            continue
        if kind == "date":
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError
            except ValueError:
                return f"Enter a valid {label.lower()}."
        if kind == "number":
            try:
                number = Decimal(value)
                if not number.is_finite() or not 0 < number <= 1_000_000_000:
                    raise InvalidOperation
            except InvalidOperation:
                return f"{label} must be a positive value up to 1 billion."
    if values["collection_date"] and values["test_date"] and values["test_date"] < values["collection_date"]:
        return "Test date must be on or after collection date."
    return None


def get_test(db, sample_id):
    test = db.get(WaterTest, sample_id)
    if not test:
        abort(404)
    assigned(test.machine_id)
    return test


@bp.route("/tests/new", methods=["GET", "POST"])
@bp.route("/tests/<sample_id>/edit", methods=["GET", "POST"])
@signed_in
def test_form(sample_id=None):
    if not sample_id and not g.machines and request.method == "GET":
        return redirect(url_for("auth.settings"))
    with database() as db:
        test = get_test(db, sample_id) if sample_id else None
        if test and test.status == "completed":
            return redirect(url_for("research.test_detail", sample_id=sample_id))
        values = {field: getattr(test, field) for field, *_ in FIELDS} if test else {}
        machine = test.machine_id if test else None
        error = None
        if request.method == "POST":
            values = form_values(FIELDS)
            machine = test.machine_id if test else machine_id(request.form.get("machine_id"))
            assigned(machine)
            intent = request.form.get("intent")
            if intent not in {"draft", "complete"}:
                abort(400, "Choose Save draft or Complete test.")
            completing = intent == "complete"
            error = validate_test(values, completing)
            if not error:
                status = "completed" if completing else "draft"
                if test:
                    result = db.execute(update(WaterTest).where(WaterTest.id == sample_id,
                                                               WaterTest.status == "draft")
                                        .values(status=status, **values))
                    if result.rowcount != 1:
                        abort(409, "This test has already been completed.")
                else:
                    sample_id = "MT-" + uuid4().hex.upper()
                    db.add(WaterTest(id=sample_id, machine_id=machine, created_at=time.time(),
                                     status=status, **values))
                return redirect(url_for("research.test_detail", sample_id=sample_id))
    return render_template("test_form.html", fields=FIELDS, values=values, sample_id=sample_id,
                           machine=machine, machines=sorted(g.machines), error=error), 422 if error else 200


@bp.get("/tests")
@signed_in
def history():
    with database() as db:
        tests = db.scalars(select(WaterTest).where(WaterTest.machine_id.in_(g.machines))
                           .order_by(WaterTest.created_at.desc())).all()
    return render_template("history.html", tests=tests)


@bp.get("/tests/<sample_id>")
@signed_in
def test_detail(sample_id):
    with database() as db:
        test = get_test(db, sample_id)
        photos = db.scalars(select(Photograph).where(Photograph.sample_id == sample_id)
                            .order_by(Photograph.received_at)).all()
        reports = db.scalars(select(Report).where(Report.sample_id == sample_id)
                              .order_by(Report.created_at.desc())).all()
    return render_template("test_detail.html", test=test, fields=FIELDS, photos=photos, reports=reports)


def report_list(scope):
    return (select(Report.id, Report.sample_id, Report.created_at, WaterTest.title)
            .join(WaterTest, Report.sample_id == WaterTest.id).where(scope)
            .order_by(Report.created_at.desc()))


@bp.get("/reports")
@signed_in
def reports():
    with database() as db:
        items = db.execute(report_list(WaterTest.machine_id.in_(g.machines))).all()
        captures = db.execute(select(Photograph.id, Photograph.machine_id, Photograph.received_at,
                                     CaptureLabReport.status)
                              .join(CaptureLabReport, CaptureLabReport.photo_id == Photograph.id)
                              .where(Photograph.machine_id.in_(g.machines))
                              .order_by(Photograph.received_at.desc()).limit(50)).all()
    return render_template("reports.html", reports=items, capture_reports=captures)


@bp.route("/tests/<sample_id>/report", methods=["GET", "POST"])
@signed_in
def report_form(sample_id):
    error = None
    with database() as db:
        test = get_test(db, sample_id)
        if test.status != "completed":
            abort(409, "Complete the water test before generating a report.")
        if request.method == "POST":
            narrative = form_values(NARRATIVE)
            for field, label, limit in NARRATIVE:
                if len(narrative[field]) > limit or (field != "reviewed_by" and not narrative[field]):
                    error = f"{label} must be provided and fit within {limit} characters."
                    break
            if not error:
                photo_rows = db.execute(select(Photograph, ParticleAnalysis, CaptureLabReport)
                                        .outerjoin(ParticleAnalysis, ParticleAnalysis.photo_id == Photograph.id)
                                        .outerjoin(CaptureLabReport, CaptureLabReport.photo_id == Photograph.id)
                                        .where(Photograph.sample_id == sample_id)
                                        .order_by(Photograph.received_at, Photograph.id)).all()
                photos = [(p.received_at, p.width, p.height, p.jpeg) for p, _, _ in photo_rows]
                screenings = {number: (result.model_version, result.threshold, json.loads(result.detections))
                              for number, (_, result, _) in enumerate(photo_rows, 1)
                              if result and result.status == "completed"}
                capture_details = {number: (lab.image, lab.observations)
                                   for number, (_, _, lab) in enumerate(photo_rows, 1)
                                   if lab and lab.status == "completed"}
        else:
            previous = db.scalar(select(Report).where(Report.sample_id == sample_id)
                                 .order_by(Report.created_at.desc()).limit(1))
            screened = db.scalar(select(ParticleAnalysis.photo_id).join(Photograph)
                                 .where(Photograph.sample_id == sample_id,
                                        ParticleAnalysis.status == "completed").limit(1))
            narrative = ({field: getattr(previous, field) for field, *_ in NARRATIVE}
                         if previous else default_narrative(bool(screened)))
            if screened and narrative["interpretation"] == default_narrative()["interpretation"]:
                narrative["interpretation"] = default_narrative(True)["interpretation"]
    if request.method == "POST" and not error:
        report_id = "RPT-" + uuid4().hex.upper()
        now = time.time()
        annotations = {number: annotated_jpeg(photos[number - 1][3], detections)
                       for number, (_, _, detections) in screenings.items() if detections}
        pdf = build_pdf(report_id, now, test, narrative, photos, screenings, annotations, capture_details)
        with database() as db:
            db.add(Report(id=report_id, sample_id=sample_id, created_at=now, pdf=pdf, **narrative))
        return redirect(url_for("research.read_report", report_id=report_id))
    return render_template("report_form.html", test=test, narrative=narrative, fields=NARRATIVE,
                           error=error), 422 if error else 200


@bp.get("/reports/<report_id>")
@signed_in
def read_report(report_id):
    with database() as db:
        report = db.get(Report, report_id)
        if not report:
            abort(404)
        get_test(db, report.sample_id)
        pdf = report.pdf
        sample_id = report.sample_id
    if request.args.get("file") in {"view", "download"}:
        return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                         as_attachment=request.args["file"] == "download",
                         download_name=f"{report_id}.pdf")
    return render_template("report_preview.html", report_id=report_id, sample_id=sample_id)
