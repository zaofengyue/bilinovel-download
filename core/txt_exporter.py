from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from bs4 import BeautifulSoup

from .config import export_path
from .epub_builder import _convert_text, _get_converter
from .storage import ChapterRecord, StateStore, atomic_write_text
from .text_cleaner import HTML_PARSER, strip_illegal_xml_chars

_BLANK_LINES_RE = re.compile(r"\n{3,}")


@dataclass
class TxtBuildResult:
    txt_path: Path
    chapter_count: int
    char_count: int


def html_to_plain_text(fragment_html: str) -> str:
    """Convert cleaned chapter HTML fragment to readable UTF-8 plain text."""
    if not fragment_html:
        return ""
    soup = BeautifulSoup(fragment_html, HTML_PARSER)
    # Remove image containers / inline images (TXT is text-only)
    for illus in soup.find_all(class_="illus"):
        illus.decompose()
    for img in soup.find_all("img"):
        img.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")

    lines: list[str] = []
    blocks = soup.find_all(["p", "div", "h1", "h2", "h3", "h4", "li"])
    if blocks:
        for blk in blocks:
            # Skip outer container divs that wrap inner block elements to avoid duplication
            if blk.name == "div" and blk.find(["p", "div", "h1", "h2", "h3", "h4"]):
                continue
            txt = blk.get_text("", strip=False)
            txt = txt.replace("\xa0", " ").replace("\u3000", " ").strip()
            txt = strip_illegal_xml_chars(txt)
            if txt:
                # Preserve intentional internal line breaks from <br>
                for sub_line in txt.splitlines():
                    cleaned = sub_line.strip()
                    if cleaned:
                        lines.append(cleaned)
    else:
        raw = soup.get_text("\n", strip=False)
        raw = raw.replace("\xa0", " ").replace("\u3000", " ")
        raw = strip_illegal_xml_chars(raw)
        for sub_line in raw.splitlines():
            cleaned = sub_line.strip()
            if cleaned:
                lines.append(cleaned)

    text = "\n\n".join(lines)
    return _BLANK_LINES_RE.sub("\n\n", text).strip()


def build_volume_txt(
    store: StateStore,
    book_id: str,
    volume_index: int,
    out_dir: Path,
    allow_incomplete: bool = False,
    text_convert: str = "none",
) -> TxtBuildResult:
    """Export cached chapters of a volume into a clean UTF-8 TXT file."""
    book = store.get_book(book_id)
    vol = store.get_volume(book_id, volume_index)
    if not book or not vol:
        raise ValueError(f"未在缓存中找到书籍 {book_id} 第 {volume_index} 卷的元数据")

    converter = _get_converter(text_convert)
    chapters: list[ChapterRecord] = store.get_chapters(book_id, volume_index)
    color_title = (vol.get("color_chapter_title") or "").strip()

    if not allow_incomplete:
        incomplete_chaps = [
            c
            for c in chapters
            if not c.usable(color_title)
        ]
        if incomplete_chaps:
            raise ValueError(
                f"本卷尚有未完成章节（章节: {len(incomplete_chaps)}），拒绝导出残缺 TXT"
            )

    conv_book_title = _convert_text(book["title"], converter)
    conv_vol_name = _convert_text(vol["volume_name"], converter)
    conv_author = _convert_text(book["author"], converter)

    sections: list[str] = []
    header_lines = [f"《{conv_book_title}》", conv_vol_name]
    if conv_author:
        header_lines.append(f"作者：{conv_author}")
    sections.append("\n".join(header_lines))

    exported_count = 0
    for ch in chapters:
        if not ch.content_path or (allow_incomplete and not ch.usable(color_title)):
            continue
        raw_html = Path(ch.content_path).read_text(encoding="utf-8")
        plain = html_to_plain_text(raw_html)
        if not plain:
            continue

        conv_title = _convert_text(ch.title, converter)
        conv_plain = _convert_text(plain, converter)
        sections.append(f"【{conv_title}】\n\n{conv_plain}")
        exported_count += 1

    if exported_count == 0:
        raise ValueError("本卷没有可导出的纯文本章节")

    full_text = ("\n\n" + "=" * 40 + "\n\n").join(sections) + "\n"

    final_path = export_path(out_dir, conv_book_title, conv_vol_name, book_id, volume_index, "txt")
    atomic_write_text(final_path, full_text, encoding="utf-8")

    return TxtBuildResult(
        txt_path=final_path,
        chapter_count=exported_count,
        char_count=len(full_text),
    )
