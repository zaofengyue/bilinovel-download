from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Comment, NavigableString

try:
    import lxml  # noqa: F401
    HTML_PARSER = "lxml"
except ImportError:
    HTML_PARSER = "html.parser"

from .config import BASE_DIR, RESOURCE_DIR

DEFAULT_SITE_ORIGIN = "https://www.linovelib.com"
IMG_CDN_FALLBACK_HOST = "https://img3.readpai.com"

CHINESE_PUNCTUATION = (
    "，。！？、；：“”‘’（）《》〈〉【】『』〖〗…—～＋－＝×÷·「」〘〙〚〛.,!?;:'\"()- "
)

NOTICE_MARKER = "————————————以下为告示，读者请无视——————————————"

# Known truncation / anti-scrape placeholder strings indicating incomplete chapter content
TRUNCATION_MARKERS = (
    "内容加载失败",
    "內容加載失敗",
    "请刷新或更换浏览器",
    "請刷新或更換瀏覽器",
)


class TruncatedContentError(ValueError):
    """Raised when a chapter page contains site truncation/load-failure placeholder text."""


def _load_rubbish_secret_map() -> dict[str, str]:
    """Load the woff2 Private Use Area mapping table from bundled resources, local core/, or sibling backend/."""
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
                if isinstance(mapping, dict):
                    return mapping
    return {}


RUBBISH_SECRET_MAP: dict[str, str] = _load_rubbish_secret_map()


@dataclass
class CleanedPage:
    paragraphs_html: str
    image_urls: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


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


def restore_woff2_paragraph(text: str) -> tuple[str, list[str]]:
    """Restore woff2-obfuscated PUA characters and report any unmapped PUA codepoints."""
    out: list[str] = []
    unmapped: set[str] = set()
    for ch in text:
        code = ord(ch)
        if ch in RUBBISH_SECRET_MAP:
            out.append(RUBBISH_SECRET_MAP[ch])
        elif 0xE000 <= code <= 0xF8FF:
            unmapped.add(f"U+{code:04X}")
            out.append(ch)
        else:
            out.append(ch)
    warnings: list[str] = []
    if unmapped:
        sample = ", ".join(sorted(unmapped)[:8])
        warnings.append(f"检测到未映射的混淆字体字符 ({len(unmapped)} 种): {sample}")
    return "".join(out), warnings


def clean_chapter_page_html(
    text_content_html: str,
    has_woff2: bool,
    register_image: Callable[[str], str],
    is_cover_first_image: bool = False,
    site_origin: str = DEFAULT_SITE_ORIGIN,
) -> CleanedPage:
    """
    Clean the inner HTML of #TextContent (already stripped of position:absolute decoy nodes in browser JS).
    Replaces <img> tags with deterministic local placeholders `{{IMG:key}}` so EPUB builder can resolve
    real file extensions after image verification.
    """
    warnings: list[str] = []
    image_urls: list[str] = []

    soup = BeautifulSoup(text_content_html, HTML_PARSER)
    container = soup.find("div", id="TextContent") or soup.body or soup

    # Remove known noise/ad containers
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

    # Remove anti-scrape custom <p123> warning tags
    for tag in list(container.find_all(re.compile(r"^p\d+$"))):
        tag.decompose()

    # Remove HTML comments
    for comment in container.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    # Strip data-* attributes on <p>
    for p in container.find_all("p"):
        for attr in [k for k in list(p.attrs.keys()) if k.startswith("data-")]:
            del p[attr]

    # Process images
    for img in container.find_all("img"):
        raw_src = img.get("data-src") or img.get("src") or ""
        img_url = normalize_image_url(str(raw_src), site_origin=site_origin)
        if not img_url:
            img.decompose()
            continue

        img_key = register_image(img_url)
        image_urls.append(img_url)

        if is_cover_first_image and img_key == "000":
            # First image in color/illustration chapter is treated as volume cover
            img.decompose()
        else:
            placeholder = soup.new_tag("img", attrs={"alt": img_key, "src": f"{{{{IMG:{img_key}}}}}"})
            wrapper = soup.new_tag("div", attrs={"class": "illus"})
            wrapper.append(placeholder)
            img.replace_with(wrapper)

    # Restore woff2 obfuscated paragraphs if present (text nodes only, preserving <br/> and <img>)
    if has_woff2:
        p_tags = container.find_all("p")
        for p in reversed(p_tags[-10:]):
            for node in list(p.descendants):
                if type(node) is NavigableString:
                    txt = str(node)
                    if any(0xE000 <= ord(c) <= 0xF8FF for c in txt):
                        restored, p_warnings = restore_woff2_paragraph(txt)
                        node.replace_with(restored)
                        warnings.extend(p_warnings)

    # Serialize inner HTML
    inner_html = container.decode_contents()

    # Strip trailing notice block if present
    notice_idx = inner_html.find(NOTICE_MARKER)
    if notice_idx != -1:
        inner_html = inner_html[:notice_idx]
        # Clean trailing <br/> tags before the notice
        inner_html = re.sub(r"(?:<br\s*/?>\s*)+$", "", inner_html, flags=re.IGNORECASE)

    inner_html = inner_html.strip()

    # Sanity check: reject truncated/load-failure disguised content immediately
    plain_text = BeautifulSoup(inner_html, HTML_PARSER).get_text(strip=True)
    for marker in TRUNCATION_MARKERS:
        if marker in plain_text:
            raise TruncatedContentError(f"检测到正文被截断或伪装加载失败（包含 '{marker}'），拒绝保存")

    if not plain_text and not image_urls:
        warnings.append("该页清洗后正文与图片均为空，请检查原网页是否加载异常")

    return CleanedPage(paragraphs_html=inner_html, image_urls=image_urls, warnings=warnings)
