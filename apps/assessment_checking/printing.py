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


# A fixed vector print of the Exam Builder blank-resource template. Stamping
# the QR leaves the calibrated geometry and the surrounding artwork intact.
BLANK_LETTER = Path(__file__).with_name("ncba-letter-blank.pdf")
QR_LEFT, QR_TOP, QR_SIZE = 500, 44, 54
QR_REGION_POINTS = (490, 40, 565, 103)


def _text(pdf, value, x, y, width):
    value = " ".join(str(value).split())
    font = "Helvetica"
    size = min(9, 9 * width / max(1, stringWidth(value, font, 9)))
    pdf.setFont(font, size)
    pdf.drawString(x, PAGE_POINTS[1] - y, value)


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
        if personalized:
            assessment = issue.sitting.assessment
            offering = assessment.offering
            revision = assessment.generation_revision
            period = (revision.cycle_course.cycle.get_exam_period_display() if revision
                      else assessment.grade_activity.template_period.name)
            _text(pdf, issue.student.student_no, 89, 123, 230)
            _text(pdf, PersonalizedAnswerSheetService._student_name(issue.student), 91, 140, 482)
            _text(pdf, f"{offering.course.code} {offering.course.title} / {offering.section.code} / {period}", 97, 158, 480)
            if revision:
                _text(pdf, issue.answer_key.set_code, 430, 752, 65)
                _text(pdf, f"R{revision.revision_number}", 530, 752, 45)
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
