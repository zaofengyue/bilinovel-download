from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import parse_volume_spec, sanitize_filename
from core.epub_builder import build_volume_epub, verify_epub
from core.storage import StateStore, atomic_write_bytes, atomic_write_text
from core.text_cleaner import (
    RUBBISH_SECRET_MAP,
    TruncatedContentError,
    clean_chapter_page_html,
    restore_woff2_paragraph,
)


class TestConfigHelpers(unittest.TestCase):
    def test_parse_volume_spec(self) -> None:
        self.assertEqual(parse_volume_spec("1"), [1])
        self.assertEqual(parse_volume_spec("1-3"), [1, 2, 3])
        self.assertEqual(parse_volume_spec("3,1,2-4"), [1, 2, 3, 4])
        with self.assertRaises(ValueError):
            parse_volume_spec("3-1")
        with self.assertRaises(ValueError):
            parse_volume_spec("0")
        with self.assertRaises(ValueError):
            parse_volume_spec("1-5", max_volume=3)

    def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename('Book: "A/B" ?*'), "Book_ _A_B_ __")


class TestTextCleaner(unittest.TestCase):
    def test_clean_chapter_and_woff2(self) -> None:
        self.assertTrue(len(RUBBISH_SECRET_MAP) > 100, "应能成功加载 rubbish_secret_map.py")
        sample_pua = "\ue000"  # mapped to '狼'
        restored, warns = restore_woff2_paragraph(f"测试{sample_pua}文本")
        self.assertEqual(restored, "测试狼文本")
        self.assertEqual(warns, [])

        # Unmapped PUA should produce a warning
        _, warns2 = restore_woff2_paragraph("测试\uf8ff文本")
        self.assertTrue(any("未映射" in w for w in warns2))

        registered: list[str] = []

        def reg(url: str) -> str:
            registered.append(url)
            return f"{len(registered) - 1:03d}"

        raw_html = (
            '<div id="TextContent">'
            '<div class="dag">ad</div>'
            '<p data-x="1">第一段</p>'
            '<p123>反爬提示</p123>'
            '<img src="https://img3.readpai.com/1/2/pic.jpg"/>'
            f'<p>末尾{sample_pua}句</p>'
            '<br/><br/>————————————以下为告示，读者请无视——————————————<p>告示内容</p>'
            '</div>'
        )
        cleaned = clean_chapter_page_html(raw_html, has_woff2=True, register_image=reg, is_cover_first_image=False)
        self.assertIn("第一段", cleaned.paragraphs_html)
        self.assertIn("末尾狼句", cleaned.paragraphs_html)
        self.assertNotIn("反爬提示", cleaned.paragraphs_html)
        self.assertNotIn("告示内容", cleaned.paragraphs_html)
        self.assertNotIn("data-x", cleaned.paragraphs_html)
        self.assertIn("{{IMG:000}}", cleaned.paragraphs_html)
        self.assertEqual(registered, ["https://img3.readpai.com/1/2/pic.jpg"])

    def test_reject_truncated_content(self) -> None:
        raw_truncated = '<div id="TextContent"><p>前几百字...</p><p>（內容加載失敗！請刷新或更換瀏覽器）</p></div>'
        with self.assertRaises(TruncatedContentError):
            clean_chapter_page_html(raw_truncated, has_woff2=False, register_image=lambda u: "000")


class TestStorageAndEpubBuilder(unittest.TestCase):
    def test_end_to_end_cache_and_epub_self_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = StateStore(base / "cache")
            out_dir = base / "out"

            store.upsert_book(
                book_id="2704",
                title="测试 & <轻小说>",
                author="作者A",
                publisher="电击文库",
                brief="简介包含 <特殊> & 符号",
                tags=["奇幻", "冒险"],
                cover_url=None,
            )
            store.upsert_volume("2704", 1, "第一卷 <序>", color_chapter_title="插图", status="downloading")

            # Register 2 images (000 cover, 001 body illustration)
            k0 = store.register_image("2704", 1, "https://example.com/0.jpg", preferred_key="000")
            k1 = store.register_image("2704", 1, "https://example.com/1.jpg")
            self.assertEqual(k0, "000")
            self.assertEqual(k1, "001")

            # Write dummy JPEG bytes
            img_dir = store.images_dir("2704", 1)
            img0 = img_dir / "000.jpg"
            img1 = img_dir / "001.jpg"
            atomic_write_bytes(img0, b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9")
            atomic_write_bytes(img1, b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9")
            store.mark_image_done("2704", 1, "000", str(img0), "image/jpeg", 600, 900)
            store.mark_image_done("2704", 1, "001", str(img1), "image/jpeg", 800, 600)

            # Register 2 chapters (color + body)
            ch_dir = store.chapters_dir("2704", 1)
            store.ensure_chapter("2704", 1, 0, "插图", "https://example.com/c0.html")
            store.ensure_chapter("2704", 1, 1, "第一章 & 启程", "https://example.com/c1.html")

            c0_path = ch_dir / "000.html"
            c1_path = ch_dir / "001.html"
            atomic_write_text(c0_path, '<div class="illus"><img alt="001" src="{{IMG:001}}"/></div>')
            atomic_write_text(c1_path, '<p>正文内容</p><div class="illus"><img alt="001" src="{{IMG:001}}"/></div>')

            # Before marking done, strict build should reject incomplete volume
            with self.assertRaises(ValueError):
                build_volume_epub(store, "2704", 1, out_dir, allow_incomplete=False)

            store.mark_chapter_done("2704", 1, 0, str(c0_path), 1, [])
            store.mark_chapter_done("2704", 1, 1, str(c1_path), 1, [])

            res = build_volume_epub(store, "2704", 1, out_dir, allow_incomplete=False)
            self.assertTrue(res.verified)
            self.assertTrue(res.epub_path.exists())
            self.assertEqual(res.chapter_count, 1)
            self.assertEqual(res.image_count, 2)

            # Re-verify EPUB structure independently
            verify_epub(res.epub_path)
            with zipfile.ZipFile(res.epub_path, "r") as zf:
                infos = zf.infolist()
                self.assertEqual(infos[0].filename, "mimetype")
                self.assertEqual(infos[0].compress_type, zipfile.ZIP_STORED)
                chap_xml = zf.read("OEBPS/Text/000.xhtml").decode("utf-8")
                self.assertIn("../Images/001.jpg", chap_xml)
                self.assertIn("第一章 &amp; 启程", chap_xml)


if __name__ == "__main__":
    unittest.main()
