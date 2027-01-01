"""Stamp a unique QR onto the unscaled NCBA Letter answer sheet."""
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject

from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.pdfgen import canvas
from reportlab.pdfbase.pdfmetrics import stringWidth

from .services import PersonalizedAnswerSheetService, qr_token

PAGE_POINTS = (612, 792)
COLUMN_X = (
    (63.75, 104.25, 144.75, 185.25),
    (264.0, 302.25, 340.5, 378.75),
    (456.75, 495.0, 533.25, 571.5),
)
ROW_Y = (
    200.25, 221.625, 243.0, 264.0, 285.75, 306.75, 328.125, 349.5, 370.5,
    392.25, 413.25, 434.625, 456.0, 477.0, 498.75, 519.75, 541.125, 562.5,
    583.5, 605.25, 626.25, 647.625, 669.0, 690.0, 711.75,
)
RADIUS = 6.375
REGISTRATION_LINES = (
    (30, 168.375, 580, 168.375),
    (214.125, 178, 214.125, 718),
    (406.875, 178, 406.875, 718),
)


# The Letter master keeps the calibrated grid and registration lines at their
# original coordinates. Keep the bordered QR within the worker's search area.
BLANK_LETTER = Path(__file__).with_name("ncba-letter-blank.pdf")
HEADER_LEFT = 60
QR_LEFT, QR_TOP, QR_SIZE = 497, 42, 65
QR_BORDER_PADDING = 2
QR_REGION_POINTS = (494, 39, 565, 110)


def _text(pdf, value, x, y, width, *, wrap=False, size=9):
    words = str(value).split()
    text = " ".join(words)
    if not text:
        return

    font = "Helvetica"
    _fit_text(pdf, text, x, y, width, font, size, 8 if wrap else 0)


def _fit_text(pdf, text, x, y, width, font, size, leading=0, *, start_at_top=False):
    lines = [text]
    if leading and stringWidth(text, font, size) > width:
        gaps = [index for index, char in enumerate(text) if char == " "]
        split = min(gaps or range(1, len(text)), default=0, key=lambda index: abs(
            stringWidth(text[:index], font, size) - stringWidth(text[index:], font, size)
        ))
        if split:
            lines = [text[:split].rstrip(), text[split:].lstrip()]
            size = min(size, leading)
    widest = max(stringWidth(line, font, size) for line in lines)
    pdf.setFont(font, size * min(1, width / max(1, widest)))
    first_baseline = y if start_at_top else y - leading * (len(lines) - 1)
    for index, line in enumerate(lines):
        pdf.drawString(x, PAGE_POINTS[1] - first_baseline - leading * index, line)
    return first_baseline + leading * (len(lines) - 1)


def _assessment_header(pdf, assessment):
    offering = assessment.offering
    revision = assessment.generation_revision
    period = (revision.cycle_course.cycle.get_exam_period_display() if revision
              else assessment.grade_period.name if assessment.grade_period else "Not assigned")
    _text(pdf, offering.campus.name.upper(), HEADER_LEFT, 57, 427, size=9)
    metadata = " ".join(
        f"ACADEMIC YEAR: {offering.academic_year.name} | GRADING PERIOD: {period.upper()} | {assessment.title.upper()}".split()
    )
    bottom = _fit_text(pdf, metadata, HEADER_LEFT, 71, 427, "Helvetica", 8.5, 9, start_at_top=True)
    baseline = PAGE_POINTS[1] - bottom - 14
    pdf.setLineWidth(0.55)
    pdf.setFont("Helvetica", 8.5)
    for offset, label in ((0, "BSA"), (52, "BSBA"), (111, "HM"), (158, "IS/CS"), (220, "EDUC")):
        x = HEADER_LEFT + offset
        pdf.rect(x, baseline - 1, 8, 8, stroke=1, fill=0)
        pdf.drawString(x + 12, baseline, label)


def sheets_pdf(issues, *, personalized=False):
    writer = PdfWriter()
    template = PdfReader(BLANK_LETTER)
    for issue in issues:
        overlay = BytesIO()
        pdf = canvas.Canvas(overlay, pagesize=PAGE_POINTS)
        qr = QrCodeWidget(qr_token(issue), barWidth=QR_SIZE, barHeight=QR_SIZE, barBorder=4)
        drawing = Drawing(QR_SIZE, QR_SIZE)
        drawing.add(qr)
        renderPDF.draw(drawing, pdf, QR_LEFT, PAGE_POINTS[1] - QR_TOP - QR_SIZE)
        pdf.setLineWidth(0.55)
        border_size = QR_SIZE + 2 * QR_BORDER_PADDING
        pdf.rect(QR_LEFT - QR_BORDER_PADDING, PAGE_POINTS[1] - QR_TOP - QR_SIZE - QR_BORDER_PADDING,
                 border_size, border_size, stroke=1, fill=0)
        assessment = issue.sitting.assessment
        offering = assessment.offering
        revision = assessment.generation_revision
        _assessment_header(pdf, assessment)
        if personalized:
            _text(pdf, issue.student.student_no, 92, 122, 235)
            _text(pdf, PersonalizedAnswerSheetService._student_name(issue.student), 92, 140, 490, wrap=True)
            _text(
                pdf, f"{offering.course.code} {offering.course.title} / {offering.section.code}",
                96, 158, 486, wrap=True,
            )
            if revision:
                _text(pdf, issue.answer_key.set_code, 429, 738, 64, size=6.5)
                _text(pdf, f"R{revision.revision_number}", 529, 738, 48, size=6.5)
        pdf.showPage()
        pdf.save()
        overlay.seek(0)
        # Disable translation reuse so merging an overlay cannot alter another sheet.
        writer.reset_translation(template)
        page = writer.add_page(template.pages[0])
        page.merge_page(PdfReader(overlay).pages[0])
    output = BytesIO()
    writer.create_viewer_preferences()
    writer.viewer_preferences.print_scaling = NameObject("/None")
    writer.write(output)
    return output.getvalue()


def sheet_pdf(issue):
    return sheets_pdf([issue])
