from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

from django.test import SimpleTestCase
from pypdf import PdfReader

from .printing import PAGE_POINTS, QR_BORDER_PADDING, QR_LEFT, QR_REGION_POINTS, QR_SIZE, QR_TOP, sheets_pdf


class LetterHeaderTests(SimpleTestCase):
    def test_combined_metadata_and_letter_print_scaling(self):
        offering = SimpleNamespace(
            campus=SimpleNamespace(name="Fairview"),
            academic_year=SimpleNamespace(name="2026–2027"),
        )
        cycle = SimpleNamespace(get_exam_period_display=lambda: "Midterm")
        generated = SimpleNamespace(cycle_course=SimpleNamespace(cycle=cycle))
        for revision, grade_period, expected in (
            (None, SimpleNamespace(name="Final"), "FINAL"),
            (generated, None, "MIDTERM"),
            (None, None, "NOT ASSIGNED"),
        ):
            with self.subTest(period=expected):
                assessment = SimpleNamespace(
                    offering=offering, generation_revision=revision, grade_period=grade_period, title="Long Quiz 1",
                )
                issue = SimpleNamespace(public_id=uuid4(), sitting=SimpleNamespace(assessment=assessment))
                document = PdfReader(BytesIO(sheets_pdf([issue])))
                page = document.pages[0]
                self.assertEqual((float(page.mediabox.width), float(page.mediabox.height)), PAGE_POINTS)
                self.assertEqual(document.viewer_preferences.print_scaling, "/None")
                text = " ".join(page.extract_text().split())
                self.assertIn(
                    f"FAIRVIEW ACADEMIC YEAR: 2026–2027 | GRADING PERIOD: {expected} | LONG QUIZ 1",
                    text,
                )
                self.assertNotIn("CAMPUS:", text)
                for program in ("BSA", "BSBA", "HM", "IS/CS", "EDUC"):
                    self.assertIn(program, text)
        self.assertGreater(QR_SIZE, 54)
        left, top, right, bottom = QR_REGION_POINTS
        self.assertLess(left, QR_LEFT - QR_BORDER_PADDING)
        self.assertLess(top, QR_TOP - QR_BORDER_PADDING)
        self.assertGreater(right, QR_LEFT + QR_SIZE + QR_BORDER_PADDING)
        self.assertGreater(bottom, QR_TOP + QR_SIZE + QR_BORDER_PADDING)
