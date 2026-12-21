from __future__ import annotations

import asyncio
import html as html_lib
import json
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .config import AppConfig, BASE_DIR, SOURCE_WENKU8, make_book_key, split_book_key
from .epub_builder import build_volume_epub
from .storage import ChapterRecord, StateStore, atomic_write_text
from .text_cleaner import HTML_PARSER, normalize_image_url, strip_illegal_xml_chars
from .txt_exporter import build_volume_txt

WENKU8_COOKIES_PATH = BASE_DIR / "wenku8_cookies.json"

VERIFICATION_MARKERS = (
    "Just a moment",
    "Checking your browser",
    "cf-browser-verification",
    "Attention Required!",
    "Verify you are human",
    "人机身份验证",
    "安全验证",
)

COPYRIGHT_MARKERS = (
    "因版权问题，文库不再提供该小说的阅读",
    "因版权问题，文库不再提供",
    "不再提供该小说的阅读",
    "该小说已下架",
    "因版權問題，文庫不再提供該小說的閱讀",
    "因版權問題，文庫不再提供",
    "不再提供該小說的閱讀",
)

LOGIN_MARKERS = (
    "您还没有登录",
    "您還沒有登錄",
    "请先登录",
    "請先登錄",
    "必须登录后",
    "必須登錄後",
    "登录后才能",
    "登錄後才能",
    "尚未登录",
    "尚未登錄",
)


_AUTH_COOKIE_KEYWORDS = ("jieqiuserinfo", "jieqi", "auth", "user")


def has_auth_cookie(cookies: list[dict]) -> bool:
    for c in cookies:
        name = str(c.get("name") or "").lower()
        val = str(c.get("value") or "")
        if val and any(k in name for k in _AUTH_COOKIE_KEYWORDS):
            return True
    return False


def save_wenku8_cookies(
    cookies: list[dict],
    user_agent: str = "",
    path: Path | None = None,
    preserve_existing_auth: bool = False,
) -> None:
    target = path or WENKU8_COOKIES_PATH
    old_cookies, old_ua = load_wenku8_cookies(target)
    merged_ua = (user_agent or "").strip() or old_ua

    if preserve_existing_auth and old_cookies and has_auth_cookie(old_cookies) and not has_auth_cookie(cookies):
        # Do not wipe previously saved authenticated cookies with an unauthenticated login-page snapshot
        merged_cookies = list(old_cookies)
    else:
        by_key: dict[tuple[str, str, str], dict] = {}
        for c in old_cookies:
            k = (str(c.get("domain") or "").lower(), str(c.get("name") or ""), str(c.get("path") or "/"))
            by_key[k] = c
        for c in cookies:
            k = (str(c.get("domain") or "").lower(), str(c.get("name") or ""), str(c.get("path") or "/"))
            by_key[k] = c
        merged_cookies = list(by_key.values())

    payload = {
        "user_agent": merged_ua,
        "cookies": merged_cookies,
    }
    atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2))


def load_wenku8_cookies(path: Path | None = None) -> tuple[list[dict], str]:
    target = path or WENKU8_COOKIES_PATH
    if not target.exists():
        return [], ""
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("cookies"), list):
            return [c for c in data["cookies"] if isinstance(c, dict)], str(data.get("user_agent") or "")
    except Exception:
        pass
    return [], ""


def format_cookies_header(cookies: list[dict], target_url: str = "") -> str:
    now = time.time()
    target_host = (urlparse(target_url).hostname or "").lower() if target_url else ""
    selected: dict[str, tuple[int, str]] = {}
    for c in cookies:
        name = str(c.get("name") or "").strip()
        value = c.get("value")
        if not name or value is None:
            continue
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and 0 < exp <= now:
            continue
        dom = str(c.get("domain") or "").strip().lower()
        dom_clean = dom.lstrip(".")
        specificity = 0
        if target_host and dom_clean:
            if target_host == dom_clean:
                specificity = len(dom_clean) + 100
            elif target_host.endswith("." + dom_clean):
                specificity = len(dom_clean)
            else:
                continue
        prev = selected.get(name)
        if prev is None or specificity >= prev[0]:
            selected[name] = (specificity, str(value))
    return "; ".join(f"{name}={val}" for name, (_, val) in selected.items())

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class CopyrightRemovedError(RuntimeError):
    """Raised when a Wenku8 novel or chapter has been removed due to copyright."""


class LoginRequiredError(RuntimeError):
    """Raised when Wenku8 requires signing in to view the requested page."""


def decode_wenku8_bytes(raw: bytes, content_type: str | None = None) -> str:
    """Decode Wenku8 response bytes cleanly (most Wenku8 pages are GBK/GB18030)."""
    ct = (content_type or "").lower()
    if "utf-8" in ct or "utf8" in ct:
        return raw.decode("utf-8", errors="replace")
    if "gb" in ct:
        return raw.decode("gb18030", errors="replace")

    head = raw[:2048].decode("ascii", errors="ignore").lower()
    if 'charset=utf-8' in head or 'charset="utf-8"' in head:
        return raw.decode("utf-8", errors="replace")
    if 'charset=gb' in head or 'charset="gb' in head:
        return raw.decode("gb18030", errors="replace")

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def is_copyright_removed(html: str, require_short: bool = False) -> bool:
    if not html:
        return False
    if require_short:
        # On chapter pages, avoid false positives if translator notes or novel body mention copyright phrases
        soup = BeautifulSoup(html, HTML_PARSER)
        content = soup.find("div", id="content")
        target = content.get_text(" ", strip=True) if content is not None else soup.get_text(" ", strip=True)
        if len(target) > 600:
            return False
        return any(m in target for m in COPYRIGHT_MARKERS)
    return any(m in html for m in COPYRIGHT_MARKERS)


def _extract_html_title(html: str) -> str:
    if not html:
        return ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.IGNORECASE | re.DOTALL)
    if not m:
        return ""
    return re.sub(r"\s+", " ", html_lib.unescape(m.group(1))).strip()


def is_login_required(html: str, url: str = "") -> bool:
    low_url = (url or "").lower()
    if "/login.php" in low_url:
        return True
    if not html:
        return False

    # Never misclassify real book detail, catalog, or chapter pages as login walls
    if "og:novel:book_name" in html or "小说作者：" in html or "小说作者:" in html:
        return False
    if 'class="vcss"' in html and 'class="ccss"' in html:
        return False
    if "vcss" in html and "ccss" in html and "<a " in html:
        return False

    soup = BeautifulSoup(html, HTML_PARSER)
    content_div = soup.find("div", id="content")
    if content_div is not None:
        has_login_form_in_content = bool(
            content_div.find("input", {"name": "password"})
            and content_div.find("form", action=re.compile(r"login\.php", re.I))
        )
        if not has_login_form_in_content and len(content_div.get_text(" ", strip=True)) > 80:
            return False

    # True login form page (e.g. redirected to /login.php or server returned login form HTML)
    for form in soup.find_all("form"):
        action = str(form.get("action") or "").lower()
        if "login.php" in action and form.find("input", {"name": "password"}):
            return True

    # Short explicit login prompt page
    body_text = soup.get_text(" ", strip=True)
    return len(body_text) < 2000 and any(m in body_text for m in LOGIN_MARKERS)


def parse_wenku8_book_meta(main_html: str, origin: str) -> dict:
    """Parse Wenku8 book detail page (`book/{id}.htm`)."""
    soup = BeautifulSoup(main_html, HTML_PARSER)
    copyright_removed = is_copyright_removed(main_html)

    # Title: prefer #content table span/b or og:title or <title>
    title = ""
    og_title = soup.find("meta", {"property": "og:novel:book_name"})
    if og_title and og_title.get("content"):
        title = str(og_title["content"]).strip()
    if not title:
        content_div = soup.find("div", id="content")
        if content_div:
            first_b = content_div.find("b")
            if first_b:
                title = first_b.get_text(strip=True)
    if not title and soup.title:
        raw_t = soup.title.get_text(strip=True)
        raw_t = re.split(r"[-_｜|]", raw_t)[0].strip()
        title = raw_t
    if not title:
        raise ValueError("无法解析轻小说文库书名，请检查书号是否正确或是否需要登录")

    author = "未知作者"
    publisher = ""
    tags: list[str] = []
    brief = ""

    full_text = soup.get_text("\n", strip=True)
    m_author = re.search(r"小说作者[:：]\s*([^\s\n]+)", full_text)
    if m_author:
        author = m_author.group(1).strip()
    m_pub = re.search(r"文库分类[:：]\s*([^\s\n]+)", full_text)
    if m_pub:
        publisher = m_pub.group(1).strip()
    m_tags = re.search(r"作品Tags[:：]\s*([^\n]+)", full_text)
    if m_tags:
        tags = [t.strip() for t in re.split(r"[\s,，/]+", m_tags.group(1)) if t.strip()]

    # Brief usually sits after "内容简介："
    for span in soup.find_all("span"):
        st = span.get_text(" ", strip=True)
        if st.startswith("内容简介"):
            parent = span.parent
            if parent:
                raw_brief = parent.get_text("\n", strip=True)
                raw_brief = re.sub(r"^内容简介[:：]?\s*", "", raw_brief).strip()
                if raw_brief:
                    brief = raw_brief
                    break

    cover_url = None
    for img in soup.find_all("img"):
        src = str(img.get("src") or "").strip()
        if "/image/" in src or "/cover/" in src:
            normalized = normalize_image_url(src, site_origin=origin)
            if normalized:
                cover_url = normalized
                break

    return {
        "title": title,
        "author": author,
        "publisher": publisher,
        "brief": brief,
        "tags": tags,
        "cover_url": cover_url,
        "copyright_removed": copyright_removed,
    }


@dataclass
class Wenku8VolumeSummary:
    volume_index: int
    volume_name: str
    chapter_count: int
    chapters: list[tuple[str, str]] = field(default_factory=list)


def parse_wenku8_catalog(cata_html: str, cata_url: str, book_title: str = "") -> list[Wenku8VolumeSummary]:
    """Parse Wenku8 catalog page (`novel/{id//1000}/{id}/index.htm`) using `td.vcss` / `td.ccss`."""
    soup = BeautifulSoup(cata_html, HTML_PARSER)
    table = soup.find("table", class_="css") or soup
    volumes: list[Wenku8VolumeSummary] = []
    cur_vol_name: str | None = None
    cur_chapters: list[tuple[str, str]] = []

    def _flush() -> None:
        if cur_vol_name is not None and cur_chapters:
            vol_idx = len(volumes) + 1
            cleaned_name = cur_vol_name.replace(book_title, "").strip() if book_title else cur_vol_name
            volumes.append(
                Wenku8VolumeSummary(
                    volume_index=vol_idx,
                    volume_name=cleaned_name or cur_vol_name,
                    chapter_count=len(cur_chapters),
                    chapters=list(cur_chapters),
                )
            )

    for td in table.find_all("td"):
        cls = td.get("class") or []
        if "vcss" in cls:
            _flush()
            cur_vol_name = td.get_text(" ", strip=True)
            cur_chapters = []
        elif "ccss" in cls:
            a = td.find("a")
            if not a:
                continue
            chap_title = a.get_text(" ", strip=True)
            href = str(a.get("href") or "").strip()
            if not chap_title or not href:
                continue
            chap_url = urljoin(cata_url, href)
            if cur_vol_name is None:
                cur_vol_name = "正文"
            cur_chapters.append((chap_title, chap_url))

    _flush()
    return volumes


def clean_wenku8_chapter_html(
    page_html: str,
    page_url: str,
    register_image: Callable[[str], str] | None = None,
) -> tuple[str, list[str]]:
    """
    Extract and clean Wenku8 chapter `#content` into XHTML-safe paragraph & illustration HTML.
    When `register_image` is None (e.g. TXT-only mode), images are cleanly dropped without registration.
    """
    if is_copyright_removed(page_html, require_short=True):
        raise CopyrightRemovedError("该章节在轻小说文库因版权问题已下架")
    if is_login_required(page_html, page_url):
        raise LoginRequiredError("轻小说文库提示需要登录，请先在「设置 → 文库账号登录」中完成登录")

    soup = BeautifulSoup(page_html, HTML_PARSER)
    content = soup.find("div", id="content")
    if content is None:
        raise ValueError("未找到正文容器 (#content)")

    # Remove Wenku8 boilerplate headers/footers/scripts
    for bad in content.find_all(["script", "style", "noscript", "iframe"]):
        bad.decompose()
    for bad_id in ("contentdp", "contentdp2"):
        el = content.find(id=bad_id)
        if el:
            el.decompose()
    for ul in content.find_all("ul", id="contentdp"):
        ul.decompose()

    # Replace illustration blocks first so their markers survive line splitting
    img_tokens: list[tuple[str, str]] = []
    if register_image is not None:
        for img in list(content.find_all("img")):
            raw_src = str(img.get("data-src") or img.get("src") or "").strip()
            if not raw_src:
                img.decompose()
                continue
            img_url = urljoin(page_url, raw_src)
            key = register_image(img_url)
            token = f"__WENKU8_IMG_TOKEN_{len(img_tokens)}__"
            img_tokens.append((token, f'<div class="illus"><img src="{{{{IMG:{key}}}}}" alt="illustration" /></div>'))
            parent = img.parent
            if parent and parent.name in ("div", "a") and "divimage" in (parent.get("class") or []):
                parent.replace_with(token)
            else:
                img.replace_with(token)
    else:
        for div in list(content.find_all("div", class_="divimage")):
            div.decompose()
        for img in list(content.find_all("img")):
            img.decompose()

    for br in content.find_all("br"):
        br.replace_with("\n")

    raw_text = content.get_text("", strip=False)
    raw_text = strip_illegal_xml_chars(raw_text)

    token_map = dict(img_tokens)
    out_parts: list[str] = []
    for line in raw_text.splitlines():
        cleaned = line.replace("\xa0", " ").replace("\u3000", " ").strip()
        if not cleaned:
            continue
        # Skip common Wenku8 inline footer tip lines
        if cleaned.startswith("本文来自 轻小说文库") or cleaned.startswith("最新最全的日本动漫轻小说"):
            continue
        if cleaned in token_map:
            out_parts.append(token_map[cleaned])
        elif any(tok in cleaned for tok in token_map):
            # Mixed line containing text + image token
            parts = re.split(r"(__WENKU8_IMG_TOKEN_\d+__)", cleaned)
            for p in parts:
                p_strip = p.strip()
                if not p_strip:
                    continue
                if p_strip in token_map:
                    out_parts.append(token_map[p_strip])
                else:
                    out_parts.append(f"<p>{html_lib.escape(p_strip)}</p>")
        else:
            out_parts.append(f"<p>{html_lib.escape(cleaned)}</p>")

    combined = "\n".join(out_parts).strip()
    if not combined:
        raise ValueError("章节清洗后正文为空（可能已下架或页面异常）")
    return combined, []


class Wenku8Scraper:
    """
    Wenku8 (`www.wenku8.net` / `www.wenku8.com`) scraper adapter.
    - Reuses persistent BrowserSession cookies for fast `httpx` concurrent fetches.
    - Falls back to visible Playwright browser on 403/CF challenges.
    - Fast-fails copyright-removed novels/chapters and login walls with clear messages.
    - Honors `export_format` ("epub" | "txt" | "both"), skipping images entirely in "txt" mode.
    """

    source = SOURCE_WENKU8

    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        on_log: Callable[[str, str], None] | None = None,
        on_progress: Callable[[dict], None] | None = None,
        on_pause_for_human: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        from .browser import BrowserSession
        from .image_downloader import ImageDownloader

        self.config = config
        self.origin = config.normalized_wenku8_origin()
        self.store = store
        self._on_log = on_log
        self._on_progress = on_progress
        self.browser = BrowserSession(
            config=config,
            on_log=on_log,
            on_pause_for_human=on_pause_for_human,
        )
        self.image_downloader = ImageDownloader(
            config=config,
            store=store,
            browser=self.browser,
            on_log=on_log,
        )
        self._browser_started = False
        self._cookies_injected = False
        self._prefer_browser = False
        self._http_client = None
        self._dispatch_lock = asyncio.Lock()
        self._last_dispatch_at = 0.0

    def _log(self, level: str, msg: str) -> None:
        if self._on_log:
            self._on_log(level, msg)

    def _emit_progress(self, payload: dict) -> None:
        if self._on_progress:
            self._on_progress(payload)

    async def close(self) -> None:
        if self._http_client is not None:
            try:
                await self._http_client.aclose()
            except Exception:
                pass
            self._http_client = None
        # Always close BrowserSession cleanly even if it was lazily started by ImageDownloader
        await self.browser.close()
        self._browser_started = False

    async def open_login_page(self) -> None:
        """Launch visible browser with full resources directly to Wenku8 login page."""
        login_url = f"{self.origin}/login.php"
        self._browser_started = True
        await self.browser.start(force_visible=True, allow_full_resources=True)
        await self._ensure_browser_cookies_injected()
        assert self.browser._page_pool is not None
        page = await self.browser._page_pool.get()
        try:
            await page.goto(login_url, wait_until="domcontentloaded", timeout=self.config.page_timeout_ms)
        finally:
            self.browser._page_pool.put_nowait(page)

    async def _get_http_client(self, read_timeout: float):
        import httpx

        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=12.0, read=read_timeout, write=12.0, pool=12.0),
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
                follow_redirects=True,
                http2=False,
            )
        return self._http_client

    async def persist_cookies_from_browser(self, preserve_existing_auth: bool = True) -> int:
        """Persist current Wenku8 cookies (including session cookies) safely without wiping saved auth or UA."""
        cookies, ua = await self.browser.export_domain_cookies("wenku8")
        if not cookies:
            return 0
        save_wenku8_cookies(cookies, ua, preserve_existing_auth=preserve_existing_auth)
        return len(cookies) if has_auth_cookie(cookies) else 0

    async def _ensure_browser_cookies_injected(self) -> None:
        if self._cookies_injected:
            return
        cookies, _ = load_wenku8_cookies()
        if cookies and self.browser._context is not None:
            try:
                cnt = await self.browser.import_cookies(cookies)
                if cnt > 0:
                    self._cookies_injected = True
            except Exception:
                pass

    async def _stagger_dispatch(self) -> None:
        """Keep a gentle spacing between Wenku8 request starts so concurrent tabs don't trip CF Error 1015."""
        async with self._dispatch_lock:
            now = asyncio.get_running_loop().time()
            gap = random.uniform(0.9, 1.5)
            wait_s = (self._last_dispatch_at + gap) - now
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            self._last_dispatch_at = asyncio.get_running_loop().time()

    async def _fetch_html(self, url: str, log_label: str | None = None) -> str:
        """Try lightweight httpx first (with persisted cookies); once 403/CF is hit, switch to browser directly."""
        await self._stagger_dispatch()
        if log_label:
            self._log("info", log_label)
        if not self._prefer_browser:
            saved_cookies, saved_ua = load_wenku8_cookies()
            headers = {
                "User-Agent": saved_ua or DEFAULT_UA,
                "Referer": self.origin + "/",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
            }
            if saved_cookies:
                c_str = format_cookies_header(saved_cookies, target_url=url)
                if c_str:
                    headers["Cookie"] = c_str
            if self._browser_started:
                try:
                    cookie_str, ua = await self.browser.get_cookies_header()
                    if cookie_str:
                        headers["Cookie"] = cookie_str
                    if ua:
                        headers["User-Agent"] = ua
                except Exception:
                    pass

            last_err: Exception | None = None
            read_timeout = max(20.0, float(self.config.page_timeout_ms) / 1000.0)
            client = await self._get_http_client(read_timeout)
            for attempt in range(1, min(2, max(1, self.config.max_retries)) + 1):
                try:
                    resp = await client.get(url, headers=headers)
                    if resp.status_code in (403, 429, 503):
                        self._prefer_browser = True
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    resp.raise_for_status()
                    text = decode_wenku8_bytes(resp.content, resp.headers.get("content-type"))
                    if any(m in text[:4000] for m in VERIFICATION_MARKERS):
                        self._prefer_browser = True
                        raise RuntimeError("遇到 Cloudflare 验证页面")
                    if is_login_required(text, str(resp.url)):
                        self._prefer_browser = True
                        raise RuntimeError("直连命中登录页，切换浏览器使用持久化 Cookie")
                    return text
                except Exception as e:
                    last_err = e
                    if self._prefer_browser:
                        break
                    await asyncio.sleep(0.5 * attempt)

            self._log("warning", f"文库直连失败 ({last_err})，自动切换浏览器抓取: {url}")

        # Fallback / primary browser mode (inject persisted session cookies before first navigation)
        self._browser_started = True
        await self.browser.start()
        await self._ensure_browser_cookies_injected()
        html = await self.browser.fetch_html(url)
        # Keep persisted cookies fresh (e.g. refreshed cf_clearance or session cookies)
        try:
            await self.persist_cookies_from_browser()
        except Exception:
            pass
        return html

    async def fetch_catalog(self, book_id: str):
        from .scraper import BookCatalog, VolumeSummary

        book_key = make_book_key(SOURCE_WENKU8, book_id)
        _, raw_id = split_book_key(book_key)
        bucket = int(raw_id) // 1000

        main_url = f"{self.origin}/book/{raw_id}.htm"
        cata_url = f"{self.origin}/novel/{bucket}/{raw_id}/index.htm"

        self._log("info", f"[文库] 正在获取书籍信息: {main_url}")
        main_html = await self._fetch_html(main_url)
        if is_login_required(main_html, main_url):
            page_title = _extract_html_title(main_html)
            self._log("warning", f"[文库] 书籍页判定为未登录 (title={page_title!r}, len={len(main_html)})")
            raise LoginRequiredError("轻小说文库要求登录，请先在「设置 → 打开浏览器登录」中登录（登录时可勾选记住登录）")
        meta = parse_wenku8_book_meta(main_html, self.origin)

        volumes: list[VolumeSummary] = []
        copyright_removed = bool(meta["copyright_removed"])
        if not copyright_removed:
            self._log("info", f"[文库] 正在获取书籍目录: {cata_url}")
            cata_html = await self._fetch_html(cata_url)
            if is_login_required(cata_html, cata_url):
                page_title = _extract_html_title(cata_html)
                self._log("warning", f"[文库] 目录页判定为未登录 (title={page_title!r}, len={len(cata_html)})")
                raise LoginRequiredError("轻小说文库要求登录才能查看目录")
            if is_copyright_removed(cata_html, require_short=True):
                copyright_removed = True
            else:
                volumes = parse_wenku8_catalog(cata_html, cata_url, meta["title"])
        else:
            self._log("warning", f"[文库] 《{meta['title']}》已标记为因版权问题下架")

        self.store.upsert_book(
            book_id=book_key,
            title=meta["title"],
            author=meta["author"],
            publisher=meta["publisher"],
            brief=meta["brief"],
            tags=meta["tags"],
            cover_url=meta["cover_url"],
        )

        return BookCatalog(
            book_id=book_key,
            title=meta["title"],
            author=meta["author"],
            publisher=meta["publisher"],
            brief=meta["brief"],
            tags=meta["tags"],
            cover_url=meta["cover_url"],
            volumes=[
                VolumeSummary(
                    volume_index=v.volume_index,
                    volume_name=v.volume_name,
                    chapter_count=v.chapter_count,
                    chapters=v.chapters,
                )
                for v in volumes
            ],
            source=SOURCE_WENKU8,
            copyright_removed=copyright_removed,
        )

    async def _try_fetch_fallback_cover(self, book_key: str, volume_index: int, cover_url: str) -> None:
        """Best-effort fetch of catalog.cover_url when Wenku8 cover '000' is missing/404."""
        try:
            import httpx
            from .image_downloader import validate_and_normalize_image
            from .storage import atomic_write_bytes

            raw: bytes | None = None
            try:
                headers = {"User-Agent": DEFAULT_UA, "Referer": self.origin + "/"}
                async with httpx.AsyncClient(headers=headers, timeout=15.0, follow_redirects=True, http2=False) as client:
                    resp = await client.get(cover_url)
                    resp.raise_for_status()
                    raw = resp.content
            except Exception:
                try:
                    raw = await self.browser.fetch_binary_via_browser(cover_url, referer_origin=self.origin)
                except Exception:
                    raw = None
            if not raw:
                return
            final_bytes, ext, mime, w, h = validate_and_normalize_image(raw)
            actual_key = self.store.register_image(book_key, volume_index, cover_url, preferred_key="cover_fallback")
            img_dir = self.store.volume_dir(book_key, volume_index) / "images"
            img_dir.mkdir(parents=True, exist_ok=True)
            dest = img_dir / f"{actual_key}{ext}"
            atomic_write_bytes(dest, final_bytes)
            self.store.mark_image_done(book_key, volume_index, actual_key, str(dest), mime, w, h)
            self._log("info", f"[文库] 已使用书籍主页封面作为兜底封面 [{actual_key}]: {cover_url}")
        except Exception:
            pass

    async def download_volume(
        self,
        book_id: str,
        volume_index: int,
        catalog=None,
        color_chapter_title: str | None = None,
        cancel_event: asyncio.Event | None = None,
        pause_event: asyncio.Event | None = None,
    ):
        from .scraper import VolumeDownloadReport

        book_key = make_book_key(SOURCE_WENKU8, book_id)
        if catalog is None:
            catalog = await self.fetch_catalog(book_key)
        if catalog.copyright_removed:
            raise CopyrightRemovedError(f"《{catalog.title}》在轻小说文库因版权问题已下架，无法下载")
        if volume_index < 1 or volume_index > len(catalog.volumes):
            raise ValueError(f"卷号 {volume_index} 超出范围 (1..{len(catalog.volumes)})")

        export_fmt = self.config.normalized_export_format()
        want_epub = export_fmt in ("epub", "both")
        want_txt = export_fmt in ("txt", "both")
        skip_images = not want_epub

        vol = catalog.volumes[volume_index - 1]
        chap_titles = [c[0] for c in vol.chapters]
        chap_urls = [c[1] for c in vol.chapters]

        if color_chapter_title is None:
            exact_names = ("插图", "插圖", "彩页", "彩頁")
            matched_exact = next((t for t in chap_titles if t in exact_names), None)
            color_chapter_title = matched_exact or next((t for t in chap_titles if any(k in t for k in exact_names)), "")

        self.store.upsert_book(
            book_id=book_key,
            title=catalog.title,
            author=catalog.author,
            publisher=catalog.publisher,
            brief=catalog.brief,
            tags=catalog.tags,
            cover_url=catalog.cover_url,
        )
        self.store.upsert_volume(
            book_id=book_key,
            volume_index=volume_index,
            volume_name=vol.volume_name,
            color_chapter_title=color_chapter_title,
            status="downloading",
        )

        # If previously downloaded in TXT-only mode, reset chapters when upgrading to EPUB so images are fetched
        if want_epub and self.store.is_volume_txt_only(book_key, volume_index):
            self._log("info", "[文库] 检测到本卷上次为仅 TXT 模式（未抓取插图），正在重置章节缓存以补全插图与封面...")
            self.store.reset_volume_chapters(book_key, volume_index)
        elif skip_images:
            self.store.set_volume_txt_only(book_key, volume_index, True)

        for idx, (t, u) in enumerate(zip(chap_titles, chap_urls)):
            self.store.ensure_chapter(book_key, volume_index, idx, t, u)

        chapters_dir = self.store.chapters_dir(book_key, volume_index)
        records = self.store.get_chapters(book_key, volume_index)
        total_chaps = len(records)
        all_warnings: list[str] = []
        completed_chaps = 0
        progress_lock = asyncio.Lock()
        first_image_seen = False

        concurrency = max(1, min(4, int(getattr(self.config, "chapter_concurrency", 2))))
        mode_label = "仅 TXT（跳过插图）" if skip_images else ("EPUB + TXT" if want_txt else "EPUB")
        self._log("info", f"[文库] 开始抓取《{catalog.title} - {vol.volume_name}》，共 {total_chaps} 章（格式: {mode_label}，并发: {concurrency}）")

        async def _process_chapter(idx: int, rec: ChapterRecord) -> None:
            nonlocal completed_chaps, first_image_seen
            if pause_event is not None:
                await pause_event.wait()
            if cancel_event and cancel_event.is_set():
                return

            if rec.status == "done" and rec.content_path and Path(rec.content_path).exists():
                self._log("info", f"[跳过已缓存] ({idx + 1}/{total_chaps}) {rec.title}")
                async with progress_lock:
                    completed_chaps += 1
                    self._emit_progress(
                        {
                            "stage": "chapters",
                            "book_id": book_key,
                            "volume_index": volume_index,
                            "current": completed_chaps,
                            "total": total_chaps,
                            "message": f"已缓存: {rec.title}",
                        }
                    )
                return

            try:
                is_color = bool(color_chapter_title and rec.title == color_chapter_title)
                if skip_images and is_color:
                    # Pure illustration chapters are skipped cleanly in TXT-only mode
                    dest_path = chapters_dir / f"{idx:03d}.html"
                    atomic_write_text(dest_path, "")
                    self.store.mark_chapter_done(book_key, volume_index, idx, str(dest_path), 1, [])
                    async with progress_lock:
                        completed_chaps += 1
                    return

                page_html = await self._fetch_html(
                    rec.url,
                    log_label=f"  [文库] 抓取 ({idx + 1}/{total_chaps}) {rec.title}",
                )

                def _reg_img(url: str) -> str:
                    nonlocal first_image_seen
                    if is_color and not first_image_seen:
                        first_image_seen = True
                        return self.store.register_image(book_key, volume_index, url, preferred_key="000")
                    return self.store.register_image(book_key, volume_index, url)

                chap_html, warns = clean_wenku8_chapter_html(
                    page_html,
                    rec.url,
                    register_image=None if skip_images else _reg_img,
                )
                dest_path = chapters_dir / f"{idx:03d}.html"
                atomic_write_text(dest_path, chap_html)
                self.store.mark_chapter_done(book_key, volume_index, idx, str(dest_path), 1, warns)

                async with progress_lock:
                    all_warnings.extend(warns)
                    completed_chaps += 1
                    self._emit_progress(
                        {
                            "stage": "chapters",
                            "book_id": book_key,
                            "volume_index": volume_index,
                            "current": completed_chaps,
                            "total": total_chaps,
                            "message": f"已完成: {rec.title}",
                        }
                    )
            except (CopyrightRemovedError, LoginRequiredError) as e:
                self.store.mark_chapter_failed(book_key, volume_index, idx, str(e))
                self._log("error", f"[文库] 章节不可下载 ({idx + 1}/{total_chaps}) {rec.title}: {e}")
                async with progress_lock:
                    completed_chaps += 1
            except asyncio.CancelledError:
                self._log("warning", f"章节下载已取消: {rec.title}")
            except Exception as e:
                self.store.mark_chapter_failed(book_key, volume_index, idx, str(e))
                self._log("error", f"[文库] 章节下载失败 ({idx + 1}/{total_chaps}) {rec.title}: {e}")
                async with progress_lock:
                    completed_chaps += 1

        sem = asyncio.Semaphore(concurrency)

        async def _bounded(idx: int, rec: ChapterRecord) -> None:
            async with sem:
                await _process_chapter(idx, rec)

        # Scrape color chapter first when downloading images so cover '000' is deterministic
        if not skip_images and color_chapter_title:
            color_items = [(i, r) for i, r in enumerate(records) if r.title == color_chapter_title]
            body_items = [(i, r) for i, r in enumerate(records) if r.title != color_chapter_title]
            for idx, rec in color_items:
                if cancel_event and cancel_event.is_set():
                    break
                await _process_chapter(idx, rec)
            if not (cancel_event and cancel_event.is_set()):
                await asyncio.gather(*(_bounded(i, r) for i, r in body_items))
        else:
            await asyncio.gather(*(_bounded(i, r) for i, r in enumerate(records)))

        if not skip_images and not (cancel_event and cancel_event.is_set()):
            if not color_chapter_title and catalog.cover_url:
                self.store.register_image(book_key, volume_index, catalog.cover_url, preferred_key="000")
            self._log("info", "[文库] 开始下载并校验本卷插图...")

            def _img_prog(done: int, total: int) -> None:
                self._emit_progress(
                    {
                        "stage": "images",
                        "book_id": book_key,
                        "volume_index": volume_index,
                        "current": done,
                        "total": total,
                        "message": f"插图下载校验 {done}/{total}",
                    }
                )

            await self.image_downloader.download_volume_images(
                book_id=book_key,
                volume_index=volume_index,
                on_progress=_img_prog,
                cancel_event=cancel_event,
                pause_event=pause_event,
                referer_origin=self.origin,
                lazy_browser=True,
            )

            # Fallback to book homepage cover if primary cover '000' failed (e.g. 404) or absent
            if catalog.cover_url and not (cancel_event and cancel_event.is_set()):
                from .scraper import _is_permanent_image_not_found_error

                cur_imgs = self.store.get_images(book_key, volume_index)
                has_done_cover = any(
                    i.image_key in ("000", "cover_fallback")
                    and i.status == "done"
                    and i.local_path
                    and Path(i.local_path).exists()
                    for i in cur_imgs
                )
                already_dead_same_url = any(
                    i.url == catalog.cover_url and _is_permanent_image_not_found_error(i.error or "")
                    for i in cur_imgs
                )
                if not has_done_cover and not already_dead_same_url:
                    await self._try_fetch_fallback_cover(book_key, volume_index, catalog.cover_url)

        # Build report & outputs
        chapters = self.store.get_chapters(book_key, volume_index)
        images = self.store.get_images(book_key, volume_index)
        done_chaps = sum(1 for c in chapters if c.status == "done")
        failed_chaps = [
            {"index": str(c.chapter_index + 1), "title": c.title, "error": c.error or "未完成"}
            for c in chapters
            if c.status != "done"
        ]
        done_imgs = sum(1 for i in images if i.status == "done")
        failed_imgs = (
            []
            if skip_images
            else [{"key": i.image_key, "url": i.url, "error": i.error or "未完成"} for i in images if i.status != "done"]
        )

        report = VolumeDownloadReport(
            book_id=book_key,
            book_title=catalog.title,
            volume_index=volume_index,
            volume_name=vol.volume_name,
            total_chapters=len(chapters),
            done_chapters=done_chaps,
            failed_chapters=failed_chaps,
            total_images=0 if skip_images else len(images),
            done_images=0 if skip_images else done_imgs,
            failed_images=failed_imgs,
            warnings=all_warnings,
            skip_images=skip_images,
        )

        can_auto_pack = report.is_complete or (not skip_images and report.only_dead_images_failed)
        if can_auto_pack and not (cancel_event and cancel_event.is_set()):
            epub_path_str: str | None = None
            if want_epub:
                if report.only_dead_images_failed:
                    dead_cnt = len(report.failed_images)
                    self._log("warning", f"[文库] 仅 {dead_cnt} 张插图为 404/410 死链，自动跳过并构建 EPUB...")
                    report.warnings.append(f"已自动跳过 {dead_cnt} 张源站 404/410 失效插图")
                else:
                    self._log("info", "[文库] 开始构建并自检 EPUB...")
                epub_res = build_volume_epub(
                    self.store,
                    book_key,
                    volume_index,
                    Path(self.config.out_dir),
                    allow_incomplete=report.only_dead_images_failed,
                    text_convert=self.config.text_convert,
                )
                report.epub_result = epub_res
                epub_path_str = str(epub_res.epub_path)
                self._log("info", f"[文库] EPUB 生成并通过自检: {epub_res.epub_path}")

            if want_txt:
                self._log("info", "[文库] 开始导出 UTF-8 TXT...")
                txt_res = build_volume_txt(
                    self.store,
                    book_key,
                    volume_index,
                    Path(self.config.out_dir),
                    allow_incomplete=False,
                    text_convert=self.config.text_convert,
                )
                report.txt_result = txt_res
                self._log("info", f"[文库] TXT 导出完成: {txt_res.txt_path} ({txt_res.chapter_count} 章, {txt_res.char_count} 字)")

            self.store.upsert_volume(
                book_id=book_key,
                volume_index=volume_index,
                volume_name=vol.volume_name,
                status="done",
                epub_path=epub_path_str,
            )
        else:
            self.store.upsert_volume(
                book_id=book_key,
                volume_index=volume_index,
                volume_name=vol.volume_name,
                status="incomplete",
            )
            self._log(
                "warning",
                f"[文库] 本卷未全部成功（失败章节: {len(report.failed_chapters)}, 失败图片: {len(report.failed_images)}），暂不打包。",
            )

        return report
