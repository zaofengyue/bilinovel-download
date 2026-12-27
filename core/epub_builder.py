from __future__ import annotations

import html
import os
import posixpath
import re
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString

from .config import export_path
from .storage import ChapterRecord, ImageRecord, StateStore
from .text_cleaner import HTML_PARSER, strip_illegal_xml_chars

VALID_CONVERT_MODES = ("none", "t2s", "tw2sp", "s2t")
_OPENCC_CACHE: dict[str, object] = {}


def _get_converter(mode: str):
    mode = (mode or "none").strip().lower()
    if mode == "none" or mode not in VALID_CONVERT_MODES:
        return None
    if mode not in _OPENCC_CACHE:
        from opencc import OpenCC

        _OPENCC_CACHE[mode] = OpenCC(mode)
    return _OPENCC_CACHE[mode]


def _convert_text(text: str, converter) -> str:
    if converter is None or not text:
        return text
    return converter.convert(text)


def _convert_html_text_nodes(fragment_html: str, converter) -> str:
    """Convert only pure text nodes inside HTML (never comments/CDATA/attributes)."""
    if converter is None or not fragment_html:
        return fragment_html
    soup = BeautifulSoup(fragment_html, HTML_PARSER)
    for node in list(soup.descendants):
        if type(node) is NavigableString and node.strip():
            node.replace_with(converter.convert(str(node)))
    if soup.body:
        return soup.body.decode_contents()
    return str(soup)

DEFAULT_CSS = """@charset "utf-8";
body {
  font-family: "Noto Serif SC", "Source Han Serif SC", "Songti SC", serif;
  line-height: 1.8;
  margin: 1em;
}
h1 {
  font-size: 1.35em;
  margin: 0.8em 0 1em 0;
  text-align: center;
}
p {
  text-indent: 2em;
  margin: 0.45em 0;
}
.illus {
  display: block;
  text-align: center;
  margin: 0.8em 0;
  text-indent: 0;
  page-break-inside: avoid;
  break-inside: avoid;
}
.illus img {
  max-width: 100%;
  max-height: 92vh;
  height: auto;
  object-fit: contain;
}
"""

IMG_PLACEHOLDER_RE = re.compile(r"\{\{IMG:([A-Za-z0-9_-]+)\}\}")


@dataclass
class EpubBuildResult:
    epub_path: Path
    chapter_count: int
    image_count: int
    verified: bool


def _normalize_xhtml_fragment(fragment_html: str) -> str:
    """Guarantee well-formed XHTML fragment (strip illegal XML chars, close void tags)."""
    cleaned = strip_illegal_xml_chars(fragment_html)
    soup = BeautifulSoup(cleaned, HTML_PARSER)
    body = soup.body or soup
    out = body.decode_contents()
    out = re.sub(r"<br\s*>", "<br/>", out, flags=re.IGNORECASE)
    out = re.sub(r"<hr\s*>", "<hr/>", out, flags=re.IGNORECASE)
    out = re.sub(r"<img([^>]*?)(?<!/)>", r"<img\1/>", out, flags=re.IGNORECASE)
    return out


def _wrap_xhtml(title: str, body_html: str) -> str:
    safe_title = html.escape(strip_illegal_xml_chars(title), quote=True)
    safe_body = _normalize_xhtml_fragment(body_html)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
        '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN">\n'
        "<head>\n"
        f"  <title>{safe_title}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="../Styles/style.css"/>\n'
        "</head>\n"
        "<body>\n"
        f"  <h1>{safe_title}</h1>\n"
        f"{safe_body}\n"
        "</body>\n"
        "</html>\n"
    )


def _cover_xhtml(img_href: str, width: int, height: int) -> str:
    safe_href = html.escape(img_href, quote=True)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
        '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN">\n'
        "<head><title>Cover</title></head>\n"
        '<body style="margin:0;padding:0;text-align:center;">\n'
        '  <div style="text-align:center;padding:0;margin:0;">\n'
        f'    <svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'version="1.1" width="100%" height="100%" viewBox="0 0 {width} {height}" preserveAspectRatio="xMidYMid meet">\n'
        f'      <image width="{width}" height="{height}" xlink:href="{safe_href}"/>\n'
        "    </svg>\n"
        "  </div>\n"
        "</body>\n"
        "</html>\n"
    )


def _container_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )


def _build_toc_ncx(book_uid: str, full_title: str, nav_items: list[tuple[str, str]]) -> str:
    ncx = ET.Element(
        "ncx",
        {"xmlns": "http://www.daisy.org/z3986/2005/ncx/", "version": "2005-1"},
    )
    head = ET.SubElement(ncx, "head")
    ET.SubElement(head, "meta", {"name": "dtb:uid", "content": book_uid})
    ET.SubElement(head, "meta", {"name": "dtb:depth", "content": "1"})
    ET.SubElement(head, "meta", {"name": "dtb:totalPageCount", "content": "0"})
    ET.SubElement(head, "meta", {"name": "dtb:maxPageNumber", "content": "0"})

    doc_title = ET.SubElement(ncx, "docTitle")
    ET.SubElement(doc_title, "text").text = full_title

    nav_map = ET.SubElement(ncx, "navMap")
    for order, (label, href) in enumerate(nav_items, start=1):
        np = ET.SubElement(nav_map, "navPoint", {"id": f"navPoint-{order}", "playOrder": str(order)})
        nl = ET.SubElement(np, "navLabel")
        ET.SubElement(nl, "text").text = label
        ET.SubElement(np, "content", {"src": href})

    xml_bytes = ET.tostring(ncx, encoding="utf-8", xml_declaration=True)
    return xml_bytes.decode("utf-8")


def _build_content_opf(
    book_uid: str,
    book_title: str,
    volume_name: str,
    volume_index: int,
    author: str,
    publisher: str,
    brief: str,
    tags: list[str],
    manifest_items: list[tuple[str, str, str]],  # (id, href, media_type)
    spine_ids: list[str],
    cover_img_id: str | None,
    has_cover_page: bool,
) -> str:
    ET.register_namespace("dc", "http://purl.org/dc/elements/1.1/")
    ET.register_namespace("opf", "http://www.idpf.org/2007/opf")

    pkg = ET.Element(
        "package",
        {
            "version": "2.0",
            "unique-identifier": "BookId",
            "xmlns": "http://www.idpf.org/2007/opf",
        },
    )
    metadata = ET.SubElement(
        pkg,
        "metadata",
        {
            "xmlns:dc": "http://purl.org/dc/elements/1.1/",
            "xmlns:opf": "http://www.idpf.org/2007/opf",
        },
    )
    ET.SubElement(metadata, "dc:identifier", {"id": "BookId"}).text = book_uid
    ET.SubElement(metadata, "dc:language").text = "zh-CN"
    ET.SubElement(metadata, "dc:title").text = f"{book_title}-{volume_name}"
    ET.SubElement(metadata, "dc:creator").text = author
    if publisher:
        ET.SubElement(metadata, "dc:publisher").text = publisher
    if brief:
        ET.SubElement(metadata, "dc:description").text = brief
    for tag in tags:
        ET.SubElement(metadata, "dc:subject").text = tag

    # Calibre / Kavita series metadata
    ET.SubElement(metadata, "meta", {"name": "calibre:series", "content": book_title})
    ET.SubElement(metadata, "meta", {"name": "calibre:series_index", "content": str(volume_index)})
    if cover_img_id:
        ET.SubElement(metadata, "meta", {"name": "cover", "content": cover_img_id})

    manifest = ET.SubElement(pkg, "manifest")
    for item_id, href, media_type in manifest_items:
        ET.SubElement(manifest, "item", {"id": item_id, "href": href, "media-type": media_type})

    spine = ET.SubElement(pkg, "spine", {"toc": "ncx"})
    for sid in spine_ids:
        ET.SubElement(spine, "itemref", {"idref": sid})

    if has_cover_page:
        guide = ET.SubElement(pkg, "guide")
        ET.SubElement(guide, "reference", {"type": "cover", "title": "封面", "href": "Text/cover.xhtml"})

    return ET.tostring(pkg, encoding="utf-8", xml_declaration=True).decode("utf-8")


def verify_epub(epub_path: Path) -> None:
    """
    Post-build integrity self-check:
    1. ZIP is valid and non-corrupted.
    2. First entry is 'mimetype', stored uncompressed (ZIP_STORED), with exact content 'application/epub+zip'.
    3. META-INF/container.xml and OEBPS/content.opf parse as valid XML.
    4. Every item declared in content.opf manifest exists inside the EPUB archive.
    """
    with zipfile.ZipFile(epub_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"EPUB ZIP 校验损坏，坏条目: {bad}")

        infos = zf.infolist()
        if not infos or infos[0].filename != "mimetype":
            raise ValueError("EPUB 规范校验失败: mimetype 必须是 ZIP 的第一个条目")
        if infos[0].compress_type != zipfile.ZIP_STORED:
            raise ValueError("EPUB 规范校验失败: mimetype 必须以无压缩 (ZIP_STORED) 存储")
        if zf.read("mimetype") != b"application/epub+zip":
            raise ValueError("EPUB 规范校验失败: mimetype 内容不正确")

        names = set(zf.namelist())
        if "META-INF/container.xml" not in names:
            raise ValueError("EPUB 缺少 META-INF/container.xml")
        container_root = ET.fromstring(zf.read("META-INF/container.xml"))
        rootfile = container_root.find(".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile")
        if rootfile is None or not rootfile.attrib.get("full-path"):
            raise ValueError("container.xml 缺少 rootfile full-path")

        opf_path = rootfile.attrib["full-path"]
        if opf_path not in names:
            raise ValueError(f"EPUB 缺少 OPF 文件: {opf_path}")

        opf_root = ET.fromstring(zf.read(opf_path))
        opf_dir = str(Path(opf_path).parent).replace("\\", "/")
        prefix = "" if opf_dir in ("", ".") else opf_dir + "/"

        manifest = opf_root.find("{http://www.idpf.org/2007/opf}manifest")
        if manifest is None:
            raise ValueError("content.opf 缺少 manifest")
        for item in manifest.findall("{http://www.idpf.org/2007/opf}item"):
            href = item.attrib.get("href", "")
            full_member = prefix + href
            if full_member not in names:
                raise ValueError(f"manifest 引用了不存在的文件: {full_member}")

        items = {item.get("id"): item.get("media-type") for item in manifest}
        spine = opf_root.find("{http://www.idpf.org/2007/opf}spine")
        if spine is None or not len(spine) or any(
            items.get(ref.get("idref")) != "application/xhtml+xml" for ref in spine
        ):
            raise ValueError("EPUB 阅读顺序为空或引用了无效章节")

        # Strict XML well-formedness check for every .xhtml and .ncx file in the EPUB
        for member in names:
            if member.endswith((".xhtml", ".ncx")):
                try:
                    root = ET.fromstring(zf.read(member))
                    for img in root.iter("{http://www.w3.org/1999/xhtml}img"):
                        src = img.get("src", "")
                        if posixpath.normpath(posixpath.join(posixpath.dirname(member), src)) not in names:
                            raise ValueError(f"EPUB 插图引用无效: {member} -> {src}")
                except ET.ParseError as e:
                    raise ValueError(f"EPUB 文件 XML 格式不合法 ({member}): {e}") from e


def resolve_image_placeholders(
    raw_html: str,
    img_map: dict[str, tuple[str, Path, str, int, int]],
) -> str:
    """
    Replace `{{IMG:key}}` placeholders with relative EPUB paths.
    When an image key is missing from `img_map` (e.g. skipped 404 dead image),
    cleanly strip its enclosing `<div/span class="illus">` or standalone `<img>`
    so no broken `<img src="" />` tag remains in the EPUB XHTML.
    """

    def _strip_missing_wrapper(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in img_map:
            return match.group(0)
        return ""

    cleaned = re.sub(
        r'<(?:div|span)\s+class="illus">\s*<img[^>]*\{\{IMG:([^}]+)\}\}[^>]*/?>\s*</(?:div|span)>',
        _strip_missing_wrapper,
        raw_html,
    )
    cleaned = re.sub(
        r'<img[^>]*\{\{IMG:([^}]+)\}\}[^>]*/?>',
        _strip_missing_wrapper,
        cleaned,
    )

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in img_map:
            return f"../Images/{img_map[key][0]}"
        return ""

    return IMG_PLACEHOLDER_RE.sub(_sub, cleaned)


def build_volume_epub(
    store: StateStore,
    book_id: str,
    volume_index: int,
    out_dir: Path,
    allow_incomplete: bool = False,
    text_convert: str = "none",
    *,
    skipped_image_keys: set[str] | None = None,
) -> EpubBuildResult:
    """Build a standards-compliant EPUB from verified cached chapters & images, then run verify_epub."""
    book = store.get_book(book_id)
    vol = store.get_volume(book_id, volume_index)
    if not book or not vol:
        raise ValueError(f"未在缓存中找到书籍 {book_id} 第 {volume_index} 卷的元数据")

    if store.is_volume_txt_only(book_id, volume_index):
        raise ValueError(
            "本卷是以「仅 TXT 模式」缓存的，未抓取插图与封面，拒绝打包空壳 EPUB；"
            "请先在设置中将默认导出格式切回 EPUB（或 EPUB + TXT），再点击「续传/重试」补抓插图。"
        )

    converter = _get_converter(text_convert)

    chapters: list[ChapterRecord] = store.get_chapters(book_id, volume_index)
    images: list[ImageRecord] = store.get_images(book_id, volume_index)

    color_title = (vol.get("color_chapter_title") or "").strip()
    if not chapters:
        raise ValueError("本卷没有章节，无法打包 EPUB")
    valid_chapters = [c for c in chapters if c.usable(color_title)]
    valid_images = [i for i in images if i.usable()]
    skipped = skipped_image_keys or set()
    if not allow_incomplete:
        missing = len(chapters) - len(valid_chapters)
        missing_images = len({i.image_key for i in images} - {i.image_key for i in valid_images} - skipped)
        if missing or missing_images:
            raise ValueError(
                f"本卷尚有未完成项（章节: {missing}，图片: {missing_images}），拒绝打包残缺 EPUB"
            )
    chapters = valid_chapters

    # Map image_key -> (archive_filename, local_path, mime_type, width, height)
    img_map: dict[str, tuple[str, Path, str, int, int]] = {}
    for rec in valid_images:
        if rec.local_path:
            lp = Path(rec.local_path)
            img_map[rec.image_key] = (
                lp.name,
                lp,
                rec.mime_type or "image/jpeg",
                rec.width or 800,
                rec.height or 1200,
            )

    def _resolve_placeholders(raw_html: str) -> str:
        return resolve_image_placeholders(raw_html, img_map)

    body_chapters: list[tuple[str, str]] = []  # (title, resolved_body_html)
    color_chapter_html: str | None = None
    body_used_img_keys: set[str] = set()

    for ch in chapters:
        assert ch.content_path
        raw_html = Path(ch.content_path).read_text(encoding="utf-8")
        if not allow_incomplete and set(IMG_PLACEHOLDER_RE.findall(raw_html)) - img_map.keys() - skipped:
            raise ValueError(f"章节《{ch.title}》存在缺失的插图记录")
        if color_title and ch.title == color_title:
            color_chapter_html = raw_html
        else:
            for key in IMG_PLACEHOLDER_RE.findall(raw_html):
                body_used_img_keys.add(key)
            body_chapters.append((ch.title, _resolve_placeholders(raw_html)))

    # Deduplicate images in color chapter that already appear in body text
    if color_chapter_html is not None:
        for used_key in body_used_img_keys:
            color_chapter_html = re.sub(
                rf'<(?:div|span) class="illus">\s*<img[^>]*\{{\{{IMG:{re.escape(used_key)}\}}\}}[^>]*/>\s*</(?:div|span)>',
                "",
                color_chapter_html,
            )
        color_chapter_html = _resolve_placeholders(color_chapter_html).strip()
        # Only keep color.xhtml if it still contains at least one <img> or non-empty text
        color_soup = BeautifulSoup(color_chapter_html, HTML_PARSER)
        if not color_soup.find("img") and not color_soup.get_text(strip=True):
            color_chapter_html = None

    if not body_chapters and not color_chapter_html:
        raise ValueError("本卷没有可阅读的章节，无法打包 EPUB")

    manifest_items: list[tuple[str, str, str]] = [
        ("ncx", "toc.ncx", "application/x-dtbncx+xml"),
        ("style.css", "Styles/style.css", "text/css"),
    ]
    spine_ids: list[str] = []
    nav_items: list[tuple[str, str]] = []
    text_files: list[tuple[str, str]] = []  # (archive_path_under_OEBPS, xhtml_content)

    # Cover page (prefer '000', fallback to 'cover_fallback' or first available image if '000' 404'd)
    cover_img_id: str | None = None
    has_cover_page = False
    chosen_cover_key: str | None = None
    if "000" in img_map:
        chosen_cover_key = "000"
    elif "cover_fallback" in img_map:
        chosen_cover_key = "cover_fallback"
    elif img_map:
        chosen_cover_key = sorted(img_map.keys())[0]

    if chosen_cover_key is not None:
        fname, _, _, w, h = img_map[chosen_cover_key]
        cover_img_id = f"img_{chosen_cover_key}"
        has_cover_page = True
        manifest_items.append(("cover.xhtml", "Text/cover.xhtml", "application/xhtml+xml"))
        spine_ids.append("cover.xhtml")
        text_files.append(("Text/cover.xhtml", _cover_xhtml(f"../Images/{fname}", w, h)))

    # Color / illustration page
    if color_chapter_html:
        color_label = _convert_text("彩页", converter)
        conv_color_html = _convert_html_text_nodes(color_chapter_html, converter)
        manifest_items.append(("color.xhtml", "Text/color.xhtml", "application/xhtml+xml"))
        spine_ids.append("color.xhtml")
        nav_items.append((color_label, "Text/color.xhtml"))
        text_files.append(("Text/color.xhtml", _wrap_xhtml(color_label, conv_color_html)))

    # Body chapters
    for idx, (ch_title, ch_body) in enumerate(body_chapters):
        item_id = f"chap_{idx:03d}"
        href = f"Text/{idx:03d}.xhtml"
        manifest_items.append((item_id, href, "application/xhtml+xml"))
        spine_ids.append(item_id)
        conv_title = _convert_text(ch_title, converter)
        conv_body = _convert_html_text_nodes(ch_body, converter)
        nav_items.append((conv_title, href))
        text_files.append((href, _wrap_xhtml(conv_title, conv_body)))

    # Image manifest entries
    for key in sorted(img_map.keys()):
        fname, _, mime, _, _ = img_map[key]
        manifest_items.append((f"img_{key}", f"Images/{fname}", mime))

    book_uid = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'linovelib:{book_id}:{volume_index}')}"
    conv_book_title = _convert_text(book["title"], converter)
    conv_vol_name = _convert_text(vol["volume_name"], converter)
    conv_author = _convert_text(book["author"], converter)
    conv_publisher = _convert_text(book["publisher"], converter)
    conv_brief = _convert_text(book["brief"], converter)
    conv_tags = [_convert_text(t, converter) for t in book["tags"]]
    full_title = f"{conv_book_title}-{conv_vol_name}"

    toc_ncx = _build_toc_ncx(book_uid, full_title, nav_items)
    content_opf = _build_content_opf(
        book_uid=book_uid,
        book_title=conv_book_title,
        volume_name=conv_vol_name,
        volume_index=volume_index,
        author=conv_author,
        publisher=conv_publisher,
        brief=conv_brief,
        tags=conv_tags,
        manifest_items=manifest_items,
        spine_ids=spine_ids,
        cover_img_id=cover_img_id,
        has_cover_page=has_cover_page,
    )

    final_path = export_path(out_dir, conv_book_title, conv_vol_name, book_id, volume_index, "epub")
    tmp_path = final_path.with_name(f".{final_path.name}.tmp.{os.getpid()}.{time.time_ns()}")

    try:
        with zipfile.ZipFile(tmp_path, "w") as zf:
            # 1. mimetype MUST be first and uncompressed (ZIP_STORED)
            zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
            # 2. Container & OPF & NCX & CSS
            zf.writestr("META-INF/container.xml", _container_xml(), compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("OEBPS/toc.ncx", toc_ncx, compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("OEBPS/Styles/style.css", DEFAULT_CSS, compress_type=zipfile.ZIP_DEFLATED)
            # 3. XHTML files
            for rel_path, content in text_files:
                zf.writestr(f"OEBPS/{rel_path}", content, compress_type=zipfile.ZIP_DEFLATED)
            # 4. Verified images
            for key in sorted(img_map.keys()):
                fname, lp, _, _, _ = img_map[key]
                zf.write(lp, arcname=f"OEBPS/Images/{fname}", compress_type=zipfile.ZIP_STORED)

        # Post-build self-check before publishing
        verify_epub(tmp_path)
        os.replace(tmp_path, final_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    return EpubBuildResult(
        epub_path=final_path,
        chapter_count=len(body_chapters),
        image_count=len(img_map),
        verified=True,
    )
