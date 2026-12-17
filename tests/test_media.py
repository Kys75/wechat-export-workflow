import hashlib
import io
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from wechat_export.archive import check_scope
from wechat_export.attachments import archived_path, local_files, preview
from wechat_export.frames import convert, is_white


class MediaTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_foreign_media_and_broken_hash_rejected(self):
        f = self.root / "media" / "image.png"
        f.parent.mkdir()
        f.write_bytes(b"fake")
        cfg = {"archive": self.root}
        info = {"rel_path": "media/image.png", "sha256": hashlib.sha256(b"fake").hexdigest()}
        self.assertEqual(archived_path(cfg, info), f)
        f.write_bytes(b"broken")
        with self.assertRaises(ValueError):
            archived_path(cfg, info)
        info["rel_path"] = "../outside"
        with self.assertRaises(ValueError):
            archived_path(cfg, info)

    def test_ambiguous_file_filter_by_digest(self):
        paths = [self.root / str(i) for i in [1, 2]]
        for path in paths:
            path.write_bytes(path.name.encode())
        index = {"same.pdf": list(map(str, paths))}
        self.assertEqual(local_files(index, "same.pdf", "1", hashlib.md5(b"2").hexdigest()), [str(paths[1])])
        self.assertEqual(local_files(index, "same.pdf", "2", ""), [])

    def test_archive_scope_guard(self):
        cfg = {"archive": self.root, "source": self.root / "demo" / "db_storage",
               "archive_chats": ["alpha@chatroom"]}
        with sqlite3.connect(self.root / "vault.sqlite") as db:
            db.executescript("""
                CREATE TABLE sources(platform,account);
                INSERT INTO sources VALUES ('wechat','demo');
                CREATE TABLE sync_scope(mode);
                INSERT INTO sync_scope VALUES ('selected');
                CREATE TABLE sync_scope_chats(chat,mark);
                INSERT INTO sync_scope_chats VALUES ('alpha@chatroom','include');
                CREATE TABLE sync_scope_kinds(kind);
                CREATE TABLE messages(chat);
            """)
            check_scope(cfg)
            for statement in ("INSERT INTO messages VALUES ('unrelated')",
                              "UPDATE sync_scope SET mode='all'",
                              "INSERT INTO sync_scope_kinds VALUES ('direct')",
                              "INSERT INTO sync_scope_chats VALUES ('beta@chatroom','include')"):
                db.execute(statement)
                db.commit()
                with self.assertRaises(ValueError):
                    check_scope(cfg)
                db.executescript("DELETE FROM messages; DELETE FROM sync_scope_kinds; "
                                 "UPDATE sync_scope SET mode='selected'; "
                                 "DELETE FROM sync_scope_chats WHERE chat='beta@chatroom';")

    def test_document_previews(self):
        try:
            import docx
            import openpyxl
            import pptx
            from pypdf import PdfWriter
            from pypdf.generic import DecodedStreamObject, NameObject, DictionaryObject
        except ImportError:
            self.skipTest("install media extras")
        doc = docx.Document()
        doc.add_paragraph("sample-doc")
        doc.save(self.root / "test.docx")
        sheet = openpyxl.Workbook()
        sheet.active["A1"] = "sample-sheet"
        sheet.save(self.root / "test.xlsx")
        slides = pptx.Presentation()
        slides.slides.add_slide(slides.slide_layouts[0]).shapes.title.text = "sample-slide"
        slides.save(self.root / "test.pptx")
        writer = PdfWriter()
        page = writer.add_blank_page(200, 300)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 10 10 Td (sample-page) Tj ET")
        page[NameObject("/Contents")] = writer._add_object(stream)
        writer.write(self.root / "test.pdf")
        for ext, text in (("pdf", "page"), ("docx", "doc"), ("pptx", "slide"), ("xlsx", "sheet")):
            self.assertIn("sample-" + text, preview(self.root / ("test." + ext))["text"])

    def test_frame_recovery_and_passthrough(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("install media extras")

        def png(color):
            f = io.BytesIO()
            Image.new("RGB", (10, 10), color).save(f, "PNG")
            return f.getvalue()

        def second_frame(cmd, **kwargs):
            if cmd[-1].endswith("%d.png"):
                Path(cmd[-1].replace("%d", "2")).write_bytes(png("red"))
            return SimpleNamespace(returncode=0, stdout=png("white"))
        with patch.object(subprocess, "run", side_effect=second_frame):
            image, code = convert("ffmpeg", ["pipe:1"], b"sample")
            self.assertEqual(code, 0)
            self.assertFalse(is_white(image))
        with patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=png("red"))) as call:
            self.assertEqual(convert("ffmpeg", [], b"sample")[0], png("red"))
            self.assertEqual(call.call_count, 1)
