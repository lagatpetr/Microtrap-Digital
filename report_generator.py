import io
from collections import Counter
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

NAVY = colors.HexColor("#112333")
TEAL = colors.HexColor("#007F79")
PALE = colors.HexColor("#EDF4F3")
LINE = colors.HexColor("#E4E9EA")
MUTED = colors.HexColor("#526777")
MARGIN = 32
WIDTH = A4[0] - MARGIN * 2 - 12

STYLES = {
    "title": ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=19, leading=23,
                            textColor=NAVY, spaceAfter=10, keepWithNext=True),
    "section": ParagraphStyle("section", fontName="Helvetica-Bold", fontSize=10, leading=13,
                              textColor=TEAL, spaceBefore=14, spaceAfter=7, keepWithNext=True),
    "body": ParagraphStyle("body", fontName="Helvetica", fontSize=9, leading=12, textColor=NAVY),
    "small": ParagraphStyle("small", fontName="Helvetica", fontSize=8, leading=11, textColor=MUTED),
    "label": ParagraphStyle("label", fontName="Helvetica-Bold", fontSize=9, leading=12, textColor=NAVY),
    "metric": ParagraphStyle("metric", fontName="Helvetica-Bold", fontSize=21, leading=25, textColor=TEAL),
    "count": ParagraphStyle("count", fontName="Helvetica", fontSize=9, leading=12,
                            textColor=NAVY, alignment=TA_RIGHT),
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
    safe = escape(str("Not recorded" if value in (None, "") else value)).replace("\n", "<br/>")
    return Paragraph(safe, STYLES[style])


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def report_pdf(reference, story):
    def page(canvas, document):
        width, height = A4
        left = MARGIN + 6
        right = width - left
        top = height - 24
        canvas.saveState()
        canvas.setFillColor(TEAL)
        canvas.roundRect(left, top - 30, 30, 30, 6, stroke=0, fill=1)
        canvas.setStrokeColor(colors.white)
        canvas.setLineWidth(1.4)
        drop = canvas.beginPath()
        x, y = left + 15, top - 24
        drop.moveTo(x, y + 19)
        drop.curveTo(x - 3, y + 14, x - 8, y + 8, x - 8, y + 4)
        drop.curveTo(x - 8, y - 6, x + 8, y - 6, x + 8, y + 4)
        drop.curveTo(x + 8, y + 8, x + 3, y + 14, x, y + 19)
        drop.close()
        canvas.drawPath(drop)
        canvas.setFillColor(colors.white)
        canvas.circle(x - 2, y + 4, 1.3, stroke=0, fill=1)
        canvas.circle(x + 2, y + 1, 1, stroke=0, fill=1)
        canvas.setFillColor(TEAL)
        canvas.setFont("Helvetica-Bold", 13)
        canvas.drawString(left + 37, top - 12, "MICROTRAP DIGITAL")
        canvas.setFillColor(MUTED)
        canvas.setFont("Helvetica", 8)
        canvas.drawString(left + 37, top - 26, "Environmental Research & Imaging")
        canvas.drawRightString(right, top - 17, reference)
        canvas.setStrokeColor(TEAL)
        canvas.setLineWidth(1.8)
        canvas.line(left, top - 40, right, top - 40)
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(.55)
        canvas.line(left, 35, right, 35)
        canvas.drawRightString(right, 23, f"Page {document.page}")
        canvas.restoreState()

    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, title="Water Sample Screening Report",
                            author="Microtrap Digital", leftMargin=MARGIN, rightMargin=MARGIN,
                            topMargin=72, bottomMargin=42)
    doc.build(story, onFirstPage=page, onLaterPages=page)
    return output.getvalue()


def ruled_table(cells, widths, header=False):
    table = Table(cells, colWidths=widths, hAlign="LEFT", repeatRows=int(header))
    table.setStyle(TableStyle([
        ("LINEBELOW", (0, 0), (-1, -2), .4, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (0, -1), 10),
        ("RIGHTPADDING", (1, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return table


def details(rows):
    return ruled_table([[text(label, "small"), text(value)] for label, value in rows],
                       [WIDTH * .48, WIDTH * .52])


def sample_details(test):
    rows = [
        ("Water test title", test.title), ("Institution or organisation", test.institution),
        ("Water source", test.water_source), ("Collection location", test.location),
        ("Collection date", test.collection_date), ("Test date", test.test_date),
        ("Sample volume", f"{test.volume} mL" if test.volume else None),
        ("Filter membrane pore size", f"{test.pore_size} µm" if test.pore_size else None),
        ("Researcher name", test.researcher),
        ("Sample reference", test.id), ("Equipment", f"Microtrap {test.machine_id}"),
    ]
    if test.contact:
        rows.append(("Contact information", test.contact))
    return rows


def metric_cards(particle_label, particles, categories):
    gap = 7
    cards = Table([[[text(particle_label, "small"), text(particles, "metric")], "",
                    [text("Particle categories", "small"), text(categories, "metric")]]],
                  colWidths=[(WIDTH - gap) / 2, gap, (WIDTH - gap) / 2], hAlign="LEFT")
    cards.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), PALE),
        ("BACKGROUND", (2, 0), (2, 0), PALE),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("LEFTPADDING", (1, 0), (1, 0), 0),
        ("RIGHTPADDING", (1, 0), (1, 0), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    return cards


def screening_findings(screenings, photo_count):
    counts = Counter(detection["label"] for detections in screenings.values() for detection in detections)
    if counts:
        result = "Suspected microplastic particles detected in the screened photographs."
    elif screenings:
        result = "No suspected particles detected in the screened photographs."
    else:
        result = "Screening unavailable. No photographs have a completed particle analysis."

    multiple = photo_count > 1
    cards = metric_cards("Suspected detections across photos" if multiple else "Suspected particles",
                         sum(counts.values()) if screenings else "—",
                         len(counts) if screenings else "—")
    findings = [
        details([("Microplastic screening", result),
                 ("Plastic material (polymer)", "Unconfirmed. Requires laboratory identification."),
                 ("Drinking-water safety", "Undetermined. Requires separate water-quality testing.")]),
        Spacer(1, 8),
        cards,
    ]
    if not screenings:
        return findings

    findings.append(Spacer(1, 5))
    if multiple:
        findings.extend([text(f"{len(screenings)} of {photo_count} photographs screened. "
                              "Views may overlap, so a particle can be counted more than once.", "small"),
                         Spacer(1, 5)])
    if counts:
        rows = [[text("Visual particle category", "label"), text("Count", "count")]]
        rows.extend([text(label.replace("_", " ").capitalize()), text(count, "count")]
                    for label, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])))
        findings.append(ruled_table(rows, [WIDTH * .8, WIDTH * .2], header=True))
    findings.append(text("Results apply to the screened images. Laboratory methods such as FTIR or "
                         "Raman spectroscopy can confirm plastic composition.", "small"))
    return findings


def fitted_image(data, max_height):
    figure = Image(io.BytesIO(data))
    scale = min(WIDTH / figure.imageWidth, max_height / figure.imageHeight)
    figure.drawWidth = figure.imageWidth * scale
    figure.drawHeight = figure.imageHeight * scale
    figure.hAlign = "LEFT"
    return figure


def evidence_image(data, caption, max_height, heading=None):
    figure = [fitted_image(data, max_height), Spacer(1, 4), text(caption, "small"), Spacer(1, 9)]
    if heading:
        figure.insert(0, text(heading, "section"))
    return KeepTogether(figure)


def build_pdf(reference, generated_at, test, narrative, photos, screenings=None, annotations=None,
              capture_details=None):
    annotations = annotations or {}
    capture_details = capture_details or {}
    story = [
        text("Water Sample Screening Report", "title"),
        text("01 / SAMPLE INFORMATION", "section"),
        details(sample_details(test)),
        text("02 / SCREENING FINDINGS", "section"),
        *screening_findings(screenings or {}, len(photos)),
    ]
    if not photos:
        story.extend([text("03 / PHOTOGRAPHIC EVIDENCE", "section"),
                      text("No photographs are associated with this sample.")])
    for number, (received_at, width, height, jpeg) in enumerate(photos, 1):
        caption = f"Figure {number}. Original camera JPEG · {width} × {height} px · Received {utc(received_at)}"
        story.append(evidence_image(jpeg, caption, 260,
                                    "03 / PHOTOGRAPHIC EVIDENCE" if number == 1 else None))
        if number in annotations:
            story.append(evidence_image(annotations[number],
                                        f"Figure {number}. Screening overlay of suspected particles.", 245))
        if number in capture_details:
            story.append(evidence_image(capture_details[number], f"Figure {number}. Digitally enlarged "
                                        "crop of the original. Physical scale uncalibrated.", 240))

    story.extend([
        text("04 / TEST RECORD", "section"),
        text(f"Report generated {utc(generated_at)}", "small"),
        text("Methodology", "section"), text(narrative["methodology"]),
        text("Researcher observations", "section"), text(test.observations),
        text("Interpretation", "section"), text(narrative["interpretation"]),
        text("Recommendations", "section"), text(narrative["recommendations"]),
        KeepTogether([text("Approval", "section"), details([("Prepared by", test.researcher),
                               ("Reviewed by", narrative["reviewed_by"] or "Pending review"),
                               ("Prepared by signature", "________________________________"),
                               ("Reviewed by signature", "________________________________")])]),
    ])
    return report_pdf(reference, story)


def build_capture_pdf(photo, detail, test=None, detections=None):
    sample = sample_details(test) if test else [
        ("Sample reference", "No associated water test"), ("Equipment", f"Microtrap {photo.machine_id}"),
    ]
    story = [
        text("Water Sample Screening Report", "title"),
        text("01 / SAMPLE INFORMATION", "section"),
        details([*sample, ("Received", utc(photo.received_at))]),
        text("02 / SCREENING FINDINGS", "section"),
        *screening_findings({1: detections} if detections is not None else {}, 1),
        evidence_image(photo.jpeg, f"Original camera photograph · {photo.width} × {photo.height} px",
                       260, "03 / PHOTOGRAPHIC EVIDENCE"),
        evidence_image(detail, "Digitally enlarged crop of the original. Physical scale uncalibrated.", 230),
    ]
    if test and test.observations:
        story.extend([text("04 / ADDITIONAL OBSERVATIONS", "section"), text(test.observations)])
    return report_pdf(photo.id, story)
