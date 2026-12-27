from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from typing import Awaitable, Callable
from urllib.parse import urlparse

from .config import AppConfig

# Ad / analytics / heavy non-essential hosts to block for faster, cleaner page loads
BLOCKED_URL_PATTERNS = (
    "googlesyndication.com",
    "googletagmanager.com",
    "google-analytics.com",
    "doubleclick.net",
    "hm.baidu.com",
    "cnzz.com",
    "umeng.com",
    "pagead2.",
)

# Interactive human-verification / access-denied markers (must pause for user intervention)
CHALLENGE_MARKERS = (
    "Access denied",
    "Just a moment...",
    "Attention Required! | Cloudflare",
    "challenge-platform",
    "Checking if the site connection is secure",
    "请完成安全验证",
)

# Pure rate-limit markers (safe to auto-cooldown and retry without manual click)
RATE_LIMIT_MARKERS = (
    "429 Too Many Requests",
    "Error 1015",
    "You are being rate limited",
)

# Combined generic titles/snippets indicating a Cloudflare challenge, rate-limit, or access-restricted page
VERIFICATION_MARKERS = CHALLENGE_MARKERS + RATE_LIMIT_MARKERS + (
    "Cloudflare Ray ID",
    "Error 521",
)

# Single-shot JS executed inside the browser to:
# 1. Remove position:absolute decoy <p> tags by exact 1:1 index (no data-* misfire).
# 2. Mark <p> tags rendered with custom 'read' woff2 font via data-woff2="1".
# 3. Extract Simplified/Traditional prev/next links and all anchor hrefs.
EXTRACT_CHAPTER_JS = r"""
() => {
    const content = document.querySelector('#TextContent');
    if (!content) {
        return { found: false, title: document.title, fullHtml: document.documentElement.outerHTML };
    }

    const clone = content.cloneNode(true);
    const livePs = content.querySelectorAll('p');
    const clonePs = clone.querySelectorAll('p');
    const indicesToRemove = [];

    for (let i = 0; i < livePs.length && i < clonePs.length; i++) {
        const style = window.getComputedStyle(livePs[i]);
        if (!style) continue;
        if (style.position === 'absolute') {
            indicesToRemove.push(i);
            continue;
        }
        const ff = (style.fontFamily || '').toLowerCase();
        if (ff.includes('read')) {
            clonePs[i].setAttribute('data-woff2', '1');
        }
    }

    // Remove decoys in reverse index order so remaining indices stay valid
    for (let j = indicesToRemove.length - 1; j >= 0; j--) {
        clonePs[indicesToRemove[j]].remove();
    }

    // Extract prev/next navigation links (prefer ReadParams JS globals, then nav selectors, then all anchors)
    let prevHref = null;
    let nextHref = null;
    if (typeof window.ReadParams === 'object' && window.ReadParams) {
        if (window.ReadParams.url_previous && !String(window.ReadParams.url_previous).includes('javascript')) {
            prevHref = String(window.ReadParams.url_previous);
        }
        if (window.ReadParams.url_next && !String(window.ReadParams.url_next).includes('javascript')) {
            nextHref = String(window.ReadParams.url_next);
        }
    }
    const checkAnchors = (nodes, exactOnly) => {
        const prevExact = ['上一页', '上一頁', '上一章'];
        const nextExact = ['下一页', '下一頁', '下一章'];
        for (const a of nodes) {
            const txt = (a.textContent || '').trim();
            const href = a.getAttribute('href');
            if (!href || href.includes('javascript')) continue;
            const matchPrev = exactOnly
                ? prevExact.includes(txt)
                : prevExact.some(k => txt.includes(k));
            const matchNext = exactOnly
                ? nextExact.includes(txt)
                : nextExact.some(k => txt.includes(k));
            if (!prevHref && matchPrev) {
                prevHref = href;
            }
            if (!nextHref && matchNext) {
                nextHref = href;
            }
        }
    };
    checkAnchors(document.querySelectorAll('.mlfy_page a, #footlink a, .read-page a'), false);
    if (!prevHref || !nextHref) {
        checkAnchors(document.querySelectorAll('a[href]'), true);
    }

    const fullHtml = document.documentElement.outerHTML;
    const hasWoff2 = fullHtml.includes('woff2');

    return {
        found: true,
        title: document.title,
        textContentHtml: clone.outerHTML,
        hasWoff2,
        prevHref,
        nextHref,
        pageLinks: Array.from(document.querySelectorAll('a[href]')).map(a => a.getAttribute('href'))
    };
}
"""


@dataclass
class ChapterPageSnapshot:
    url: str
    text_content_html: str
    has_woff2: bool
    prev_href: str | None
    next_href: str | None
    page_links: list[str]


class _RateLimitExhaustedError(RuntimeError):
    pass


class _HumanCheckExhaustedError(RuntimeError):
    pass


async def sleep_or_cancel(seconds: float, cancel: asyncio.Event | None) -> None:
    if cancel is None:
        await asyncio.sleep(seconds)
        return
    try:
        await asyncio.wait_for(cancel.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return
    raise asyncio.CancelledError("任务已取消")


class BrowserSession:
    """
    Playwright persistent browser manager for BiliNovel.
    - Uses local Edge/Chrome (or Playwright Chromium) with persistent profile.
    - Blocks ad/analytics requests for speed and stability.
    - Pauses cleanly when a human verification / access-restricted page is encountered,
      waiting for the user to resolve it in the visible browser window.
    """

    def __init__(
        self,
        config: AppConfig,
        on_log: Callable[[str, str], None] | None = None,
        on_pause_for_human: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self._on_log = on_log
        self._on_pause_for_human = on_pause_for_human
        self._pw = None
        self._context = None
        self._pages: list = []
        self._page_pool: asyncio.Queue | None = None
        self._start_lock = asyncio.Lock()
        self._human_check_lock = asyncio.Lock()
        self._allow_full_resources = False
        self._last_human_check_resolved_at = 0.0
        self._rate_limit_until = 0.0
        self.cancel_event: asyncio.Event | None = None

    def _log(self, level: str, msg: str) -> None:
        if self._on_log:
            self._on_log(level, msg)

    async def start(
        self,
        force_visible: bool = False,
        allow_full_resources: bool = False,
    ) -> None:
        if self._context is not None:
            if allow_full_resources:
                self._allow_full_resources = True
            return
        async with self._start_lock:
            if self._context is not None:
                if allow_full_resources:
                    self._allow_full_resources = True
                return
            from playwright.async_api import async_playwright

            self.config.ensure_dirs()
            self._pw = await async_playwright().start()
            if allow_full_resources:
                self._allow_full_resources = True

            effective_headless = False if force_visible else self.config.headless
            launch_kwargs = {
                "user_data_dir": self.config.user_data_dir,
                "headless": effective_headless,
                "viewport": {"width": 1280, "height": 860},
                "args": ["--disable-blink-features=AutomationControlled"],
            }
            channel = (self.config.browser_channel or "").strip().lower()
            if channel in ("msedge", "chrome"):
                launch_kwargs["channel"] = channel

            try:
                self._context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)
            except Exception as e:
                if "channel" in launch_kwargs:
                    self._log("warning", f"启动 {channel} 失败 ({e})，尝试回退到 Playwright 内置 Chromium...")
                    launch_kwargs.pop("channel", None)
                    self._context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)
                else:
                    raise

            # Set night=1 cookie for the configured site domain to match site reading mode
            host = urlparse(self.config.normalized_origin()).hostname or "www.linovelib.com"
            await self._context.add_cookies(
                [{"name": "night", "value": "1", "domain": host, "path": "/"}]
            )

            # Block ads, analytics, media, and (during normal scraping) images/fonts for 2-3x faster page loads
            async def _route_handler(route) -> None:
                req = route.request
                url = req.url
                if any(bad in url for bad in BLOCKED_URL_PATTERNS) or req.resource_type == "media":
                    await route.abort()
                elif not self._allow_full_resources and req.resource_type in ("image", "font"):
                    await route.abort()
                else:
                    await route.continue_()

            await self._context.route("**/*", _route_handler)

            # Initialize multi-tab page pool
            tab_count = max(1, min(4, int(getattr(self.config, "chapter_concurrency", 2))))
            self._pages = []
            self._page_pool = asyncio.Queue()
            first_page = self._context.pages[0] if self._context.pages else await self._context.new_page()
            first_page.set_default_timeout(self.config.page_timeout_ms)
            self._pages.append(first_page)
            self._page_pool.put_nowait(first_page)
            for _ in range(tab_count - 1):
                p = await self._context.new_page()
                p.set_default_timeout(self.config.page_timeout_ms)
                self._pages.append(p)
                self._page_pool.put_nowait(p)

            self._log(
                "info",
                f"浏览器会话已启动 (channel={channel or 'chromium'}, headless={effective_headless}, tabs={tab_count})",
            )

    async def close(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
            self._pages = []
            self._page_pool = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None

    async def _sleep_interval(self) -> None:
        lo = max(0.0, float(self.config.min_interval_sec))
        hi = max(lo, float(self.config.max_interval_sec))
        if hi > 0:
            await sleep_or_cancel(random.uniform(lo, hi), self.cancel_event)

    async def _wait_rate_limit(self) -> None:
        while True:
            if self.cancel_event and self.cancel_event.is_set():
                raise asyncio.CancelledError
            rem = self._rate_limit_until - time.monotonic()
            if rem <= 0:
                return
            await sleep_or_cancel(rem, self.cancel_event)

    def _trigger_rate_limit_cooldown(self, status: int, attempt: int, is_cf_1015: bool = False) -> float:
        if is_cf_1015:
            # Cloudflare Error 1015 sliding-window cooldown schedule (seconds)
            schedule = (10.0, 18.0, 26.0, 35.0, 40.0)
            base = schedule[min(max(0, attempt - 1), len(schedule) - 1)]
            delay = base + random.uniform(0.5, 2.0)
        else:
            schedule = (5.0, 10.0, 15.0, 20.0, 25.0)
            base = schedule[min(max(0, attempt - 1), len(schedule) - 1)]
            delay = base + random.uniform(0.5, 1.5)
        target = time.monotonic() + delay
        if target > self._rate_limit_until:
            self._rate_limit_until = target
            label = "Cloudflare Error 1015" if is_cf_1015 else f"HTTP {status}"
            self._log(
                "warning",
                f"站点返回 {label} 限流，所有标签页自动冷却 {delay:.1f}s 后重试（第 {attempt}/5 次）...",
            )
        return delay

    def _has_challenge_marker(self, html: str, title: str) -> bool:
        combined = f"{title}\n{html[:16000]}"
        return any(marker in combined for marker in CHALLENGE_MARKERS)

    def _has_verification_marker(self, html: str, title: str) -> bool:
        combined = f"{title}\n{html[:16000]}"
        return any(marker in combined for marker in VERIFICATION_MARKERS)

    def _is_cf_1015(self, html: str, title: str, status: int | None = None) -> bool:
        sample = html if status in (429, 503) else html[:16000]
        combined = f"{title}\n{sample}"
        return "Error 1015" in combined or "You are being rate limited" in combined

    def _is_pure_rate_limit(self, html: str, title: str, status: int | None = None) -> bool:
        sample = html if status in (429, 503) else html[:16000]
        combined = f"{title}\n{sample}"
        # Explicit rate-limit pages (e.g. Cloudflare Error 1015) take priority even if CF's
        # error template also includes 'Access denied' or 'challenge-platform' scripts.
        if any(marker in combined for marker in RATE_LIMIT_MARKERS):
            return True
        if self._has_challenge_marker(html, title):
            return False
        if status in (429, 503):
            return True
        return False

    async def _is_blocked_or_challenge(self, html: str, title: str, status: int | None = None) -> bool:
        if status in (403, 429, 503, 520, 521, 522, 525):
            return True
        return self._has_verification_marker(html, title)

    async def _handle_human_check(self, url: str, page=None, status: int | None = None, title: str = "") -> None:
        async with self._human_check_lock:
            # If another concurrent tab just resolved the same verification burst within 5s, skip duplicate prompt
            if time.monotonic() - self._last_human_check_resolved_at < 5.0:
                return
            diag = f" (status={status}, title={title!r})" if (status is not None or title) else ""
            if self._on_pause_for_human:
                msg = f"访问 {url} 时遇到站点校验或限流页面{diag}。请在打开的浏览器窗口中手动完成验证后继续。"
                self._log("warning", msg)
                self._allow_full_resources = True
                try:
                    # Reload once with full resources (images/fonts) enabled so challenge UI renders cleanly
                    if page is not None:
                        try:
                            await page.reload(wait_until="domcontentloaded", timeout=15000)
                        except Exception:
                            pass
                    await self._on_pause_for_human(msg)
                    self._last_human_check_resolved_at = time.monotonic()
                finally:
                    self._allow_full_resources = False
            else:
                # Fallback if no interactive callback is provided: raise cleanly instead of infinite loop
                msg = f"访问 {url} 时遇到站点校验或访问受限页面{diag}。当前模式未启用人工验证弹窗，已停止本次请求，请稍后重试或通过登录窗口刷新会话。"
                self._log("warning", msg)
                raise _HumanCheckExhaustedError(msg)

    async def fetch_html(self, url: str, wait_selector: str | None = None) -> str:
        """Navigate to URL with retries, timeout, and human-check pause handling."""
        await self.start()
        assert self._page_pool is not None
        page = await self._page_pool.get()
        try:
            last_err: Exception | None = None
            attempt = 0
            max_retries = max(1, int(self.config.max_retries))
            auto_rl_attempts = 0
            max_auto_rl = 5
            human_attempts = 0
            max_human = 3
            while True:
                try:
                    await self._wait_rate_limit()
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=self.config.page_timeout_ms)
                    status = resp.status if resp is not None else None
                    if wait_selector:
                        try:
                            await page.wait_for_selector(wait_selector, timeout=8000)
                        except Exception:
                            pass
                    title = await page.title()
                    html = await page.content()
                    if self._is_pure_rate_limit(html, title, status=status):
                        is_1015 = self._is_cf_1015(html, title, status=status)
                        if auto_rl_attempts < max_auto_rl:
                            auto_rl_attempts += 1
                            self._trigger_rate_limit_cooldown(int(status or 429), auto_rl_attempts, is_cf_1015=is_1015)
                            await self._wait_rate_limit()
                            continue
                        label = "Cloudflare Error 1015" if is_1015 else (f"HTTP {status}" if status is not None else "限流页")
                        raise _RateLimitExhaustedError(f"站点持续限流 ({label})，已自动冷却重试 {max_auto_rl} 次仍未恢复，请稍后续传")
                    if await self._is_blocked_or_challenge(html, title, status=status):
                        if human_attempts >= max_human:
                            raise _HumanCheckExhaustedError(f"连续 {max_human} 次人工验证后仍被拦截 (status={status}, title={title!r})")
                        human_attempts += 1
                        await self._handle_human_check(url, page=page, status=status, title=title)
                        continue
                    await self._sleep_interval()
                    return html
                except (_RateLimitExhaustedError, _HumanCheckExhaustedError):
                    raise
                except Exception as e:
                    last_err = e
                    attempt += 1
                    if attempt >= max_retries:
                        break
                    backoff = min(15.0, (2 ** (attempt - 1)) + random.uniform(0.5, 1.5))
                    self._log("warning", f"页面加载失败 (第 {attempt}/{max_retries} 次): {url} -> {e}，{backoff:.1f}s 后重试")
                    await sleep_or_cancel(backoff, self.cancel_event)

            raise RuntimeError(f"多次重试后仍无法加载页面 {url}: {last_err}")
        finally:
            self._page_pool.put_nowait(page)

    async def fetch_chapter_page(self, url: str) -> ChapterPageSnapshot:
        """Load a chapter page and extract clean #TextContent in one JS round-trip."""
        await self.start()
        assert self._page_pool is not None
        page = await self._page_pool.get()
        try:
            last_err: Exception | None = None
            attempt = 0
            max_retries = max(1, int(self.config.max_retries))
            auto_rl_attempts = 0
            max_auto_rl = 5
            human_attempts = 0
            max_human = 3
            while True:
                try:
                    await self._wait_rate_limit()
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=self.config.page_timeout_ms)
                    status = resp.status if resp is not None else None
                    # Wait for #TextContent to render (handles dynamic styles/scripts cleanly without blind sleep)
                    try:
                        await page.wait_for_selector("#TextContent", timeout=10000)
                    except Exception:
                        pass
                    # Brief settle for inline anti-scrape scripts to apply computed styles
                    await asyncio.sleep(0.35)

                    data = await page.evaluate(EXTRACT_CHAPTER_JS)
                    if not data.get("found"):
                        title = str(data.get("title") or "")
                        full_html = str(data.get("fullHtml") or "")
                        if self._is_pure_rate_limit(full_html, title, status=status):
                            is_1015 = self._is_cf_1015(full_html, title, status=status)
                            if auto_rl_attempts < max_auto_rl:
                                auto_rl_attempts += 1
                                self._trigger_rate_limit_cooldown(int(status or 429), auto_rl_attempts, is_cf_1015=is_1015)
                                await self._wait_rate_limit()
                                continue
                            label = "Cloudflare Error 1015" if is_1015 else (f"HTTP {status}" if status is not None else "限流页")
                            raise _RateLimitExhaustedError(f"站点持续限流 ({label})，已自动冷却重试 {max_auto_rl} 次仍未恢复，请稍后续传")
                        if await self._is_blocked_or_challenge(full_html, title, status=status):
                            if human_attempts >= max_human:
                                raise _HumanCheckExhaustedError(f"连续 {max_human} 次人工验证后仍被拦截 (status={status}, title={title!r})")
                            human_attempts += 1
                            await self._handle_human_check(url, page=page, status=status, title=title)
                            continue
                        raise ValueError(f"未在页面中找到正文容器 #TextContent (title={title!r}, status={status})")

                    await self._sleep_interval()
                    return ChapterPageSnapshot(
                        url=url,
                        text_content_html=str(data["textContentHtml"]),
                        has_woff2=bool(data["hasWoff2"]),
                        prev_href=data.get("prevHref"),
                        next_href=data.get("nextHref"),
                        page_links=[str(x) for x in (data.get("pageLinks") or []) if x],
                    )
                except (_RateLimitExhaustedError, _HumanCheckExhaustedError):
                    raise
                except Exception as e:
                    last_err = e
                    attempt += 1
                    if attempt >= max_retries:
                        break
                    backoff = min(15.0, (2 ** (attempt - 1)) + random.uniform(0.5, 1.5))
                    self._log("warning", f"正文页抓取失败 (第 {attempt}/{max_retries} 次): {url} -> {e}，{backoff:.1f}s 后重试")
                    await sleep_or_cancel(backoff, self.cancel_event)

            raise RuntimeError(f"多次重试后仍无法抓取正文页 {url}: {last_err}")
        finally:
            self._page_pool.put_nowait(page)

    async def get_cookies_header(self, target_url: str | None = None) -> tuple[str, str]:
        """Without an explicit destination only return the user agent."""
        await self.start()
        assert self._context is not None and self._page_pool is not None
        page = await self._page_pool.get()
        try:
            cookies = await self._context.cookies([target_url]) if target_url else []
            cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
            ua = await page.evaluate("() => navigator.userAgent")
            return cookie_str, str(ua)
        finally:
            self._page_pool.put_nowait(page)

    async def export_domain_cookies(self, origin: str) -> tuple[list[dict], str]:
        """Persist cookies belonging to the configured site, including non-root paths."""
        if self._context is None:
            return [], ""
        host = urlparse(origin).hostname
        if not host:
            return [], ""
        matched = []
        for cookie in await self._context.cookies():
            domain = str(cookie.get("domain") or "").lower()
            if domain == host or (domain.startswith(".") and (host == domain[1:] or host.endswith(domain))):
                matched.append(cookie)
        ua = ""
        try:
            pages = [p for p in self._context.pages if not p.is_closed()]
            if pages:
                ua = str(await pages[0].evaluate("() => navigator.userAgent"))
        except Exception:
            pass
        return matched, ua

    async def import_cookies(self, cookies: list[dict]) -> int:
        """Inject persisted cookies (including session cookies) into the active browser context."""
        if self._context is None or not cookies:
            return 0
        sanitized: list[dict] = []
        for c in cookies:
            name = c.get("name")
            value = c.get("value")
            domain = c.get("domain")
            if not name or value is None or not domain:
                continue
            item: dict = {
                "name": str(name),
                "value": str(value),
                "domain": str(domain),
                "path": str(c.get("path") or "/"),
            }
            if c.get("httpOnly") is not None:
                item["httpOnly"] = bool(c["httpOnly"])
            if c.get("secure") is not None:
                item["secure"] = bool(c["secure"])
            same_site = c.get("sameSite")
            if same_site in ("Strict", "Lax", "None"):
                item["sameSite"] = same_site
                if same_site == "None":
                    item["secure"] = True
            exp = c.get("expires")
            if isinstance(exp, (int, float)) and exp > 0:
                item["expires"] = float(exp)
            sanitized.append(item)
        if not sanitized:
            return 0
        try:
            await self._context.add_cookies(sanitized)
            return len(sanitized)
        except Exception:
            # Fallback: inject cookies individually so one invalid entry never blocks the rest
            added = 0
            for item in sanitized:
                try:
                    await self._context.add_cookies([item])
                    added += 1
                except Exception:
                    continue
            return added

    async def fetch_binary_via_browser(self, url: str, referer_origin: str | None = None) -> bytes:
        """Fallback: fetch an image binary via Playwright's APIRequestContext (shares browser cookies, bypasses CORS)."""
        await self.start()
        assert self._context is not None
        ref_base = (referer_origin or self.config.normalized_origin()).rstrip("/")
        headers = {
            "Referer": ref_base + "/",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        resp = await self._context.request.get(
            url,
            headers=headers,
            timeout=max(30000, int(self.config.image_timeout_sec * 1000)),
        )
        try:
            if not resp.ok:
                raise RuntimeError(f"Playwright request HTTP {resp.status}")
            return await resp.body()
        finally:
            await resp.dispose()
