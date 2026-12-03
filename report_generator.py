import io
from collections import Counter
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

NAVY = colors.HexColor("#0B141C")
TEAL = colors.HexColor("#0D766D")
PALE = colors.HexColor("#EAF5F3")
LINE = colors.HexColor("#D5E2E0")
MUTED = colors.HexColor("#40545A")
MARGIN = 46
WIDTH = A4[0] - MARGIN * 2 - 12

STYLES = {
    "title": ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=22, leading=26,
                            textColor=NAVY, spaceAfter=14),
    "section": ParagraphStyle("section", fontName="Helvetica-Bold", fontSize=12, leading=16,
                              textColor=TEAL, spaceBefore=16, spaceAfter=6, keepWithNext=True),
    "body": ParagraphStyle("body", fontName="Helvetica", fontSize=9.5, leading=14,
                           textColor=NAVY, alignment=TA_LEFT, spaceAfter=5),
    "small": ParagraphStyle("small", fontName="Helvetica", fontSize=8, leading=11, textColor=MUTED),
    "label": ParagraphStyle("label", fontName="Helvetica-Bold", fontSize=9, leading=12, textColor=NAVY),
}


def default_narrative(screened=False):
    return {
        "methodology": "Sample volume and membrane pore size are listed as recorded by the researcher. "
                       "Any evidence included below was received from the assigned ESP32-CAM. "
                       "Additional filtration and imaging details may be recorded in the observations.",
        "interpretation": ("The findings summarize suspected particles in each screened photograph. "
                           "Verify detections before interpreting the sample."
                           if screened else "Particle findings are unavailable. A photograph alone cannot establish "
                           "a particle count or identify polymer composition."),
        "recommendations": "Record the filtration procedure and image coverage. If polymer identification "
                           "is required, arrange laboratory confirmation using FTIR or Raman spectroscopy.",
        "reviewed_by": "",
    }


def text(value, style="body"):
    safe = escape(str(value or "Not recorded")).replace("\n", "<br/>")
    return Paragraph(safe, STYLES[style])


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def details(rows):
    table = Table([[text(label, "label"), text(value)] for label, value in rows],
                  colWidths=[WIDTH * .31, WIDTH * .69], hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), PALE),
        ("LINEBELOW", (0, 0), (-1, -1), .35, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    return table


def build_pdf(reference, generated_at, test, narrative, photos, screenings=None, annotations=None,
              capture_details=None):
    screenings = screenings or {}
    annotations = annotations or {}
    capture_details = capture_details or {}
    output = io.BytesIO()
    title = "Microtrap Digital — Water Sample Screening Report"
    doc = SimpleDocTemplate(output, pagesize=A4, title=title, author="Microtrap Digital",
                            leftMargin=MARGIN, rightMargin=MARGIN, topMargin=56, bottomMargin=54)

    def footer(canvas, document):
        width, height = A4
        canvas.setStrokeColor(TEAL)
        canvas.setLineWidth(1.6)
        canvas.line(MARGIN, height - 37, width - MARGIN, height - 37)
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(.6)
        canvas.line(MARGIN, 41, width - MARGIN, 41)
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 28, reference)
        canvas.drawRightString(width - MARGIN, 28, f"Page {document.page}")

    story = [
        text(title, "title"),
        details([("Report reference", reference), ("Sample ID", test.id),
                 ("Generated", utc(generated_at))]),
        text("Sample information", "section"),
        details([("Institution or client", test.institution), ("Water test title", test.title),
                 ("Water source", test.water_source), ("Collection location", test.location),
                 ("Collection date", test.collection_date), ("Test date", test.test_date),
                 ("Sample volume", f"{test.volume} mL"), ("Filter pore size", f"{test.pore_size} µm"),
                 ("Machine ID", test.machine_id), ("Researcher", test.researcher)]),
        text("Methodology", "section"), text(narrative["methodology"]),
        text("Screening findings", "section"),
    ]
    if screenings:
        story.append(text("Counts are per photograph. Views of the same membrane may overlap."))
        rows = []
        for number in range(1, len(photos) + 1):
            if number not in screenings:
                rows.append((f"Figure {number}", "Screening unavailable"))
                continue
            version, threshold, detections = screenings[number]
            counts = Counter(item["label"] for item in detections)
            categories = ", ".join(f"{label} {count}" for label, count in sorted(counts.items()))
            description = f"{len(detections)} suspected particles · {version} · threshold {threshold:.0%}"
            rows.append((f"Figure {number}", f"{description}\n{categories}" if categories else description))
        story.append(details(rows))
    else:
        story.append(details([("Total suspected particles", "Unavailable — analysis not performed"),
                              ("Particle classification", "Category counts and confidence unavailable"),
                              ("AI model version", "No completed screening")]))
    story.extend([text("Researcher observations", "section"), text(test.observations)])
    if not photos:
        story.extend([text("Photographic evidence", "section"),
                      text("No photographs are associated with this sample.")])
    for number, (received_at, width, height, jpeg) in enumerate(photos, 1):
        scale = min(WIDTH / width, 308 / height)
        photo = Image(io.BytesIO(jpeg), width=width * scale, height=height * scale)
        photo.hAlign = "LEFT"
        caption = f"Figure {number}. Original camera JPEG · {width} × {height} px · Received {utc(received_at)}"
        figure = [photo, Spacer(1, 5), text(caption, "small"), Spacer(1, 13)]
        if number == 1:
            figure.insert(0, text("Photographic evidence", "section"))
        story.append(KeepTogether(figure))
        if number in annotations:
            annotated = Image(io.BytesIO(annotations[number]), width=width * scale, height=height * scale)
            annotated.hAlign = "LEFT"
            story.append(KeepTogether([annotated, Spacer(1, 5),
                                       text(f"Figure {number}. Model overlay of suspected particles", "small"),
                                       Spacer(1, 13)]))
        if number in capture_details:
            image, observation = capture_details[number]
            story.append(KeepTogether([
                fitted_image(image, 275), Spacer(1, 5),
                text(f"Figure {number}. Digitally enlarged crop. Physical scale uncalibrated.", "small"),
                Spacer(1, 5), text(f"Claude visual observations: {observation}"), Spacer(1, 10),
            ]))
    story.extend([
        text("Interpretation", "section"), text(narrative["interpretation"]),
        text("Recommendations", "section"), text(narrative["recommendations"]),
        text("Limitations", "section"),
        text("Optical screening can identify suspected microplastic particles. Confirmation of polymer "
             "composition requires laboratory methods such as FTIR or Raman spectroscopy. Results from "
             "optical screening alone cannot determine whether water is suitable for drinking."),
        KeepTogether([text("Approval", "section"), details([("Prepared by", test.researcher),
                               ("Reviewed by", narrative["reviewed_by"] or "Pending review"),
                               ("Prepared by signature", "________________________________"),
                               ("Reviewed by signature", "________________________________")])]),
    ])
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()


def fitted_image(data, max_height):
    figure = Image(io.BytesIO(data))
    scale = min(WIDTH / figure.imageWidth, max_height / figure.imageHeight)
    figure.drawWidth = figure.imageWidth * scale
    figure.drawHeight = figure.imageHeight * scale
    figure.hAlign = "LEFT"
    return figure


def build_capture_pdf(photo, detail, observations, model, completed_at):
    output = io.BytesIO()
    title = "Microtrap Digital — Capture Lab Report"
    doc = SimpleDocTemplate(output, pagesize=A4, title=title, author="Microtrap Digital",
                            leftMargin=MARGIN, rightMargin=MARGIN, topMargin=44, bottomMargin=44)
    story = [
        text(title, "title"),
        details([("Capture ID", photo.id), ("Machine ID", photo.machine_id),
                 ("Sample ID", photo.sample_id or "No associated water test"),
                 ("Captured", utc(photo.received_at)), ("Generated", utc(completed_at))]),
        text("Original camera photograph", "section"),
        text(f"{photo.width} × {photo.height} pixels", "small"),
        fitted_image(photo.jpeg, 170),
        text("Enlarged image detail", "section"),
        text("Digitally cropped and enlarged from the original. Physical scale uncalibrated.", "small"),
        fitted_image(detail, 205),
        text("Claude visual observations", "section"),
        text(observations),
        text(f"Model {model}. Optical observations alone cannot establish material composition, "
             "microplastic counts, particle size, or water safety.", "small"),
    ]
    doc.build(story)
    return output.getvalue()
