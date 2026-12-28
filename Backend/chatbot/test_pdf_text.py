"""The text and details Kazi keeps from an uploaded PDF, read by the real library."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from chatbot.models import Chatroom, DocumentUpload
from chatbot.tasks import process_document_task


def pdf_with_pages(texts, title):
    """A complete PDF, written by hand so that no library both makes and reads it."""
    first_page = 5
    pages = [first_page + 2 * i for i in range(len(texts))]
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count %d /Kids [%s] >>" % (
            len(pages), b" ".join(b"%d 0 R" % number for number in pages)),
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        4: b"<< /Title (%s) >>" % title.encode("ascii"),
    }
    for number, text in zip(pages, texts):
        drawn = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % text.encode("ascii")
        objects[number] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (number + 1))
        objects[number + 1] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(drawn), drawn)

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number in sorted(objects):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, objects[number])
    table = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info 4 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, table)
    return bytes(out)


class UploadedPdfTests(TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        here = override_settings(MEDIA_ROOT=str(self.root))
        here.enable()
        self.addCleanup(here.disable)
        self.ann = get_user_model().objects.create_user(
            username="ann", password="pw")  # nosec B106 — fake test credential
        self.room = Chatroom.objects.get(participants__User=self.ann)

    def _read(self, body):
        (self.root / "plan.pdf").write_bytes(body)
        doc = DocumentUpload.objects.create(
            user=self.ann, chatroom=self.room, file_type="pdf", file_path="plan.pdf",
            file_size=len(body), quota_window_start=timezone.now(),
        )
        process_document_task(doc.id)
        doc.refresh_from_db()
        return doc

    def test_the_text_the_page_count_and_the_title_are_kept(self):
        doc = self._read(pdf_with_pages(["Fly to Kisumu", "Home by Friday"], "Trip plan"))
        self.assertEqual(doc.processed_text, "Fly to Kisumu\nHome by Friday")
        self.assertEqual(doc.extracted_metadata, {"pages": 2, "info": {"/Title": "Trip plan"}})
        self.assertEqual(doc.status, "completed")

    def test_only_the_first_ten_pages_are_read(self):
        doc = self._read(pdf_with_pages([f"Page {n}" for n in range(1, 13)], "Long"))
        self.assertEqual(doc.processed_text, "\n".join(f"Page {n}" for n in range(1, 11)))
        self.assertEqual(doc.extracted_metadata["pages"], 12)
