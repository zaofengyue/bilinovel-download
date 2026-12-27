from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

try:
    import lxml  # noqa: F401
    HTML_PARSER = "lxml"
except ImportError:
    HTML_PARSER = "html.parser"

from .config import BASE_DIR, RESOURCE_DIR

DEFAULT_SITE_ORIGIN = "https://www.linovelib.com"
IMG_CDN_FALLBACK_HOST = "https://img3.readpai.com"

CHINESE_PUNCTUATION = set(
    "，。！？、；：“”‘’（）《》〈〉【】『』〖〗…—～＋－＝×÷·「」〘〙〚〛.,!?;:'\"()- \t\r\n"
)

NOTICE_MARKERS = (
    "以下为告示，读者请无视",
    "以下為告示，讀者請無視",
)

# Known truncation / anti-scrape placeholder strings indicating incomplete chapter content
TRUNCATION_MARKERS = (
    "内容加载失败",
    "內容加載失敗",
    "请刷新或更换浏览器",
    "請刷新或更換瀏覽器",
)

# XML 1.0 illegal control characters (must be stripped to guarantee well-formed XHTML)
ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


class TruncatedContentError(ValueError):
    """Raised when a chapter page contains site truncation/load-failure placeholder text."""


def strip_illegal_xml_chars(text: str) -> str:
    return ILLEGAL_XML_CHARS_RE.sub("", text)


def _load_rubbish_secret_data() -> tuple[dict[str, str], set[str]]:
    """Load the woff2 PUA mapping table and zero-width blank decoy set."""
    candidates = [
        RESOURCE_DIR / "rubbish_secret_map.py",
        RESOURCE_DIR / "core" / "rubbish_secret_map.py",
        BASE_DIR / "rubbish_secret_map.py",
        Path(__file__).resolve().parent / "rubbish_secret_map.py",
        Path(__file__).resolve().parent.parent.parent / "backend" / "rubbish_secret_map.py",
    ]
    for path in candidates:
        if path.exists():
            spec = importlib.util.spec_from_file_location("_rubbish_secret_map", str(path))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                mapping = getattr(mod, "rubbish_secret_map", None)
                blanks = getattr(mod, "blank_list", None)
                if isinstance(mapping, dict):
                    blank_set = set(blanks) if isinstance(blanks, (list, set, tuple)) else set()
                    return mapping, blank_set
    return {}, set()


RUBBISH_SECRET_MAP, RUBBISH_BLANK_SET = _load_rubbish_secret_data()


@dataclass
class CleanedPage:
    paragraphs_html: str
    image_urls: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    empty: bool = False


def normalize_image_url(raw_src: str, site_origin: str = DEFAULT_SITE_ORIGIN) -> str:
    """Normalize BiliNovel image URLs while preserving the site's actual CDN host."""
    src = raw_src.strip()
    if not src or src.startswith("data:"):
        return ""
    if src.startswith("//"):
        return "https:" + src
    if src.startswith(("http://", "https://")):
        return src
    if src.startswith("/"):
        return urljoin(site_origin, src)
    return urljoin(site_origin + "/", src)


def is_broken_chapter_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return not u or "javascript" in u or "cid" in u


def validate_repaired_chapter_url(
    raw_href: str | None,
    origin: str,
    book_id: str,
    chap_urls: list[str],
    target_idx: int,
) -> str | None:
    """
    Normalize and validate a repaired chapter URL:
    1. Must resolve to a genuine chapter path `^/novel/{book_id}/\\d+\\.html$` (rejects /catalog, book main page, etc.).
    2. Must NOT collide with any other chapter's existing valid URL in this volume (prevents self-loop & chapter-skip).
    """
    if not raw_href or is_broken_chapter_url(raw_href):
        return None
    fixed = urljoin(origin, raw_href)
    fixed = re.sub(r"_\d+(?=\.html$)", "", fixed)
    path = urlparse(fixed).path
    if not re.match(rf"^/novel/{re.escape(str(book_id))}/\d+\.html$", path):
        return None
    for j, existing in enumerate(chap_urls):
        if j == target_idx or is_broken_chapter_url(existing):
            continue
        existing_norm_path = re.sub(r"_\d+(?=\.html$)", "", urlparse(existing).path)
        if existing_norm_path == path:
            return None
    return fixed


def restore_woff2_paragraph(text: str) -> tuple[str, list[str]]:
    """
    Restore woff2-obfuscated PUA characters and drop ONLY the zero-width decoy characters
    defined in read.woff2 (RUBBISH_BLANK_SET), preserving rare CJK & Traditional characters.
    """
    out: list[str] = []
    unmapped: set[str] = set()
    for ch in text:
        code = ord(ch)
        if ch in RUBBISH_SECRET_MAP:
            out.append(RUBBISH_SECRET_MAP[ch])
        elif 0xE000 <= code <= 0xF8FF:
            unmapped.add(f"U+{code:04X}")
            out.append(ch)
        elif ch in RUBBISH_BLANK_SET:
            # Zero-width decoy character defined in read.woff2 — drop cleanly
            continue
        else:
            out.append(ch)
    warnings: list[str] = []
    if unmapped:
        sample = ", ".join(sorted(unmapped)[:8])
        warnings.append(f"检测到未映射的混淆字体字符 ({len(unmapped)} 种): {sample}")
    return "".join(out), warnings


def _strip_notice_in_dom(container: Tag) -> None:
    """Remove the trailing notice text/element and all subsequent siblings (including bare text) at DOM level."""
    for node in list(container.descendants):
        if type(node) is NavigableString:
            txt = str(node)
            if any(marker in txt for marker in NOTICE_MARKERS):
                # 1. Remove everything from the notice marker onward inside this text node
                idx = min((txt.find(m) for m in NOTICE_MARKERS if m in txt), default=-1)
                prefix = re.sub(r"[—\-─]+$", "", txt[:idx]) if idx >= 0 else ""

                # 2. Remove all following siblings at every ancestor level up to container
                cur = node
                while cur is not None and cur is not container:
                    for sib in list(cur.next_siblings):
                        sib.extract()
                    cur = cur.parent

                top = node
                while top.parent is not None and top.parent is not container:
                    top = top.parent

                if prefix.strip():
                    node.replace_with(prefix)
                else:
                    node.extract()

                # Clean trailing <br/> inside top if notice shared a <p> with body text, and drop top if now empty
                if isinstance(top, Tag) and top is not container:
                    while top.contents:
                        last_child = top.contents[-1]
                        if type(last_child) is NavigableString and not str(last_child).strip():
                            last_child.extract()
                        elif isinstance(last_child, Tag) and last_child.name == "br":
                            last_child.decompose()
                        else:
                            break
                    if not top.find("img") and not top.get_text(strip=True):
                        top.decompose()
                break

    # Remove trailing <br/> or empty text nodes left right before the notice in container
    while container.contents:
        last = container.contents[-1]
        if type(last) is NavigableString and not str(last).strip():
            last.extract()
        elif isinstance(last, Tag) and last.name == "br":
            last.decompose()
        else:
            break


def _is_sole_image_parent(parent: Tag, img: Tag) -> bool:
    """Return True if parent (<p> or <div>) contains only this <img> and whitespace."""
    if parent.name not in ("p", "span", "div") or parent.get("id") == "TextContent":
        return False
    for child in parent.contents:
        if child is img:
            continue
        if type(child) is NavigableString and not str(child).strip():
            continue
        return False
    return True


def clean_chapter_page_html(
    text_content_html: str,
    has_woff2: bool,
    register_image: Callable[[str], str],
    is_cover_first_image: bool = False,
    site_origin: str = DEFAULT_SITE_ORIGIN,
) -> CleanedPage:
    """
    Clean #TextContent HTML into well-formed XHTML 1.1 fragment:
    - Strips ads, scripts, comments, illegal XML control chars, and trailing notice block at DOM level.
    - Restores woff2 obfuscated paragraphs AFTER stripping notice block, removing zero-width decoy chars.
    - Avoids nesting block <div class="illus"> inside <p> to maintain strict XHTML 1.1 compliance.
    """
    warnings: list[str] = []
    image_urls: list[str] = []

    sanitized_input = strip_illegal_xml_chars(text_content_html)
    soup = BeautifulSoup(sanitized_input, HTML_PARSER)
    container = soup.find("div", id="TextContent") or soup.body or soup

    # 1. Remove known noise/ad containers
    for sel in [
        "#show-more-images",
        "#hidden-images",
        ".google-auto-placed",
        ".ap_container",
        ".dag",
        "script",
        "style",
        "ins",
    ]:
        for node in container.select(sel):
            node.decompose()

    # 2. Remove anti-scrape custom <p123> warning tags
    for tag in list(container.find_all(re.compile(r"^p\d+$"))):
        tag.decompose()

    # 3. Remove HTML comments
    for comment in container.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    # 4. Strip trailing notice block in DOM BEFORE woff2 restoration (fixes P0-1 & P0-2)
    _strip_notice_in_dom(container)

    # 5. Restore woff2 obfuscated text nodes (only when node actually contains PUA chars, avoiding false positives)
    if has_woff2:
        for p in container.find_all("p"):
            for node in list(p.descendants):
                if type(node) is NavigableString:
                    txt = str(node)
                    if any(0xE000 <= ord(c) <= 0xF8FF for c in txt):
                        restored, p_warnings = restore_woff2_paragraph(txt)
                        node.replace_with(restored)
                        warnings.extend(p_warnings)

    # 6. Strip data-* attributes on <p>
    for p in container.find_all("p"):
        for attr in [k for k in list(p.attrs.keys()) if k.startswith("data-")]:
            del p[attr]

    # 7. Process images (prevent <p><div class="illus">...</div></p> XHTML 1.1 violation)
    for img in list(container.find_all("img")):
        raw_src = img.get("data-src") or img.get("src") or ""
        img_url = normalize_image_url(str(raw_src), site_origin=site_origin)
        parent = img.parent if isinstance(img.parent, Tag) else None
        if not img_url:
            if parent and _is_sole_image_parent(parent, img):
                parent.decompose()
            else:
                img.decompose()
            continue

        img_key = register_image(img_url)
        if not img_key:
            # Image skipped intentionally (e.g. TXT-only fast download mode)
            if parent and _is_sole_image_parent(parent, img):
                parent.decompose()
            else:
                img.decompose()
            continue
        image_urls.append(img_url)

        if is_cover_first_image and img_key == "000":
            # First image in color/illustration chapter is treated as volume cover
            if parent and _is_sole_image_parent(parent, img):
                parent.decompose()
            else:
                img.decompose()
        else:
            placeholder = soup.new_tag("img", attrs={"alt": img_key, "src": f"{{{{IMG:{img_key}}}}}"})
            if parent and _is_sole_image_parent(parent, img):
                wrapper = soup.new_tag("div", attrs={"class": "illus"})
                wrapper.append(placeholder)
                parent.replace_with(wrapper)
            elif parent and parent.name == "p":
                # Inline image inside text paragraph: use <span> to keep XHTML 1.1 valid
                wrapper = soup.new_tag("span", attrs={"class": "illus"})
                wrapper.append(placeholder)
                img.replace_with(wrapper)
            else:
                wrapper = soup.new_tag("div", attrs={"class": "illus"})
                wrapper.append(placeholder)
                img.replace_with(wrapper)

    # 8. Serialize cleanly and enforce XHTML self-closing void tags (<br/>, <hr/>, <img .../>)
    inner_html = strip_illegal_xml_chars(container.decode_contents()).strip()
    inner_html = re.sub(r"<br\s*>", "<br/>", inner_html, flags=re.IGNORECASE)
    inner_html = re.sub(r"<hr\s*>", "<hr/>", inner_html, flags=re.IGNORECASE)
    inner_html = re.sub(r"<img([^>]*?)(?<!/)>", r"<img\1/>", inner_html, flags=re.IGNORECASE)

    # 9. Sanity check: reject truncated/load-failure disguised content immediately
    plain_text = BeautifulSoup(inner_html, HTML_PARSER).get_text(strip=True)
    for marker in TRUNCATION_MARKERS:
        if marker in plain_text:
            raise TruncatedContentError(f"检测到正文被截断或伪装加载失败（包含 '{marker}'），拒绝保存")

    if not plain_text and not image_urls:
        warnings.append("该页清洗后正文与图片均为空，请检查原网页是否加载异常")

    return CleanedPage(
        paragraphs_html=inner_html, image_urls=image_urls, warnings=warnings,
        empty=not plain_text and not image_urls,
    )
