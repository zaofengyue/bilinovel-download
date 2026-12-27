from __future__ import annotations

import asyncio
import io
import random
import re
import time
from pathlib import Path
from typing import Callable

import httpx
from PIL import Image

try:
    import pillow_avif  # noqa: F401  # Enables AVIF decoding in Pillow if installed
except ImportError:
    pass

from .browser import BrowserSession, sleep_or_cancel
from .config import AppConfig
from .storage import ImageRecord, StateStore, atomic_write_bytes
from .text_cleaner import IMG_CDN_FALLBACK_HOST

# EPUB-safe raster formats; anything else (e.g. AVIF/WEBP/BMP) is converted to high-quality JPEG
EPUB_NATIVE_FORMATS: dict[str, tuple[str, str]] = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "GIF": (".gif", "image/gif"),
}


def validate_and_normalize_image(raw_bytes: bytes) -> tuple[bytes, str, str, int, int]:
    """
    Strictly validate image bytes with Pillow.
    Returns (final_bytes, file_ext, mime_type, width, height).
    Converts non-standard formats (like AVIF/WEBP) to JPEG for universal EPUB reader compatibility.
    """
    if not raw_bytes or len(raw_bytes) < 32:
        raise ValueError("图片数据为空或过小")

    # Quick reject HTML error pages pretending to be images
    head = raw_bytes[:200].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<title>" in head:
        raise ValueError("返回内容为 HTML 错误页而非图片")

    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.verify()

    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()  # Ensure full pixel data decodes without truncation
        width, height = img.size
        fmt = (img.format or "").upper()
        if fmt in EPUB_NATIVE_FORMATS:
            ext, mime = EPUB_NATIVE_FORMATS[fmt]
            return raw_bytes, ext, mime, width, height

        # Convert WEBP / AVIF / etc. to JPEG (composite alpha onto white background so transparency never turns black)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(bg, rgba).convert("RGB")
        else:
            rgb = img.convert("RGB")
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=92, optimize=True)
        return buf.getvalue(), ".jpg", "image/jpeg", width, height


class PermanentImageNotFoundError(RuntimeError):
    """Raised when the remote image server permanently returns HTTP 404 / 410."""


class ImageDownloader:
    """Async httpx image downloader with Pillow validation, atomic writes, and browser fallback."""

    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        browser: BrowserSession,
        on_log: Callable[[str, str], None] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.browser = browser
        self._on_log = on_log

    def _log(self, level: str, msg: str) -> None:
        if self._on_log:
            self._on_log(level, msg)

    async def download_volume_images(
        self,
        book_id: str,
        volume_index: int,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_event: asyncio.Event | None = None,
        pause_event: asyncio.Event | None = None,
        referer_origin: str | None = None,
        lazy_browser: bool = False,
    ) -> tuple[int, int]:
        """
        Download and verify all pending/failed images for a volume.
        Returns (done_count, failed_count).
        """
        records = self.store.get_images(book_id, volume_index)
        total = len(records)
        if total == 0:
            if on_progress:
                on_progress(0, 0)
            return 0, 0

        # Verify already-done images still exist on disk; otherwise re-queue them
        todo: list[ImageRecord] = []
        done_count = 0
        for rec in records:
            if await asyncio.to_thread(rec.usable):
                done_count += 1
            else:
                todo.append(rec)

        if on_progress:
            on_progress(done_count, total)
        if not todo:
            return done_count, 0

        ref_base = (referer_origin or self.config.normalized_origin()).rstrip("/")
        if lazy_browser and self.browser._context is None:
            ua = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            )
        else:
            _, ua = await self.browser.get_cookies_header()
        headers = {
            "User-Agent": ua,
            "Referer": ref_base + "/",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }

        img_dir = self.store.images_dir(book_id, volume_index)
        progress_lock = asyncio.Lock()
        rate_limit_until = 0.0

        async def _cancellable_sleep(seconds: float) -> None:
            end = time.monotonic() + max(0.0, seconds)
            while True:
                if cancel_event and cancel_event.is_set():
                    return
                rem = end - time.monotonic()
                if rem <= 0:
                    return
                await asyncio.sleep(min(0.5, rem))

        async def _wait_rate_limit() -> None:
            while True:
                if cancel_event and cancel_event.is_set():
                    return
                rem = rate_limit_until - time.monotonic()
                if rem <= 0:
                    return
                await asyncio.sleep(min(0.5, rem))

        def _trigger_429_cooldown(retry_after: str | None, attempt: int) -> float:
            nonlocal rate_limit_until
            delay = 0.0
            if retry_after and retry_after.strip().isdigit():
                delay = min(30.0, max(5.0, float(retry_after.strip())))
            if delay <= 0:
                delay = min(25.0, 6.0 + attempt * 3.0 + random.uniform(0.5, 2.0))
            target = time.monotonic() + delay
            if target > rate_limit_until:
                rate_limit_until = target
            return delay

        async def _run_pass(
            items: list[ImageRecord],
            concurrency: int,
            prefer_browser_first: bool = False,
        ) -> tuple[list[ImageRecord], int]:
            nonlocal done_count
            still_failed: list[ImageRecord] = []
            permanent_failed = 0
            sem = asyncio.Semaphore(max(1, concurrency))
            read_timeout = max(45.0, float(self.config.image_timeout_sec))
            timeout = httpx.Timeout(connect=15.0, read=read_timeout, write=15.0, pool=15.0)
            limits = httpx.Limits(max_connections=max(4, concurrency * 2), max_keepalive_connections=max(2, concurrency))

            async with httpx.AsyncClient(
                headers=headers,
                timeout=timeout,
                limits=limits,
                follow_redirects=True,
                http2=False,
            ) as client:

                async def _worker(rec: ImageRecord) -> None:
                    nonlocal done_count, permanent_failed
                    if pause_event is not None:
                        await pause_event.wait()
                    if cancel_event and cancel_event.is_set():
                        return
                    async with sem:
                        if pause_event is not None:
                            await pause_event.wait()
                        if cancel_event and cancel_event.is_set():
                            return
                        await _wait_rate_limit()
                        # Gentle stagger avoids triggering readpai.com 429 burst limits
                        await asyncio.sleep(random.uniform(0.3, 0.7))
                        try:
                            final_bytes, ext, mime, w, h = await self._fetch_and_validate_with_retries(
                                client,
                                rec.url,
                                prefer_browser_first=prefer_browser_first,
                                wait_rate_limit=_wait_rate_limit,
                                on_429=_trigger_429_cooldown,
                                referer_origin=ref_base,
                                cancel_event=cancel_event,
                            )
                            dest = img_dir / f"{rec.image_key}{ext}"
                            atomic_write_bytes(dest, final_bytes)
                            self.store.mark_image_done(book_id, volume_index, rec.image_key, str(dest), mime, w, h)
                            async with progress_lock:
                                done_count += 1
                                if on_progress:
                                    on_progress(done_count, total)
                        except asyncio.CancelledError:
                            if cancel_event and cancel_event.is_set():
                                return
                            raise
                        except PermanentImageNotFoundError as e:
                            self.store.mark_image_failed(book_id, volume_index, rec.image_key, str(e))
                            self._log("warning", f"插图 [{rec.image_key}] 源站 404/410 永久失效，已跳过重试: {rec.url}")
                            async with progress_lock:
                                permanent_failed += 1
                        except Exception as e:
                            self.store.mark_image_failed(book_id, volume_index, rec.image_key, str(e))
                            self._log("warning", f"插图 [{rec.image_key}] 本轮下载失败: {rec.url} -> {e}")
                            async with progress_lock:
                                still_failed.append(rec)

                await asyncio.gather(*(_worker(rec) for rec in items))
            return still_failed, permanent_failed

        # Round 1: normal concurrent pass
        failed_items, total_permanent_failed = await _run_pass(
            todo, concurrency=max(1, int(self.config.image_concurrency))
        )

        # Automatic calm recovery rounds (serial, with longer 429 cooldown + browser network fallback)
        # Permanent 404/410 dead links are excluded so they never waste recovery cooldowns.
        for recovery_round in range(1, 3):
            if not failed_items or (cancel_event and cancel_event.is_set()):
                break
            cooldown = 8.0 * recovery_round
            self._log(
                "warning",
                f"有 {len(failed_items)} 张插图下载失败，等待 {cooldown:.0f}s 避开图床限流后自动进行第 {recovery_round} 轮单并发补救...",
            )
            await _cancellable_sleep(cooldown)
            if pause_event is not None:
                await pause_event.wait()
            if cancel_event and cancel_event.is_set():
                break
            failed_items, round_perm = await _run_pass(
                failed_items,
                concurrency=1,
                prefer_browser_first=(recovery_round >= 2),
            )
            total_permanent_failed += round_perm

        for rec in failed_items:
            self._log("error", f"插图 [{rec.image_key}] 经多轮重试与补救后仍失败: {rec.url}")

        return done_count, len(failed_items) + total_permanent_failed

    def _candidate_urls(self, url: str) -> list[str]:
        candidates = [url]
        m = re.match(r"^https?://img\d*\.readpai\.com(/.*)$", url, flags=re.IGNORECASE)
        if m:
            alt = f"{IMG_CDN_FALLBACK_HOST}{m.group(1)}"
            if alt != url:
                candidates.append(alt)
        return candidates

    async def _fetch_and_validate_with_retries(
        self,
        client: httpx.AsyncClient,
        url: str,
        prefer_browser_first: bool = False,
        wait_rate_limit: Callable[[], object] | None = None,
        on_429: Callable[[str | None, int], float] | None = None,
        referer_origin: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> tuple[bytes, str, str, int, int]:
        """Fetch AND strictly validate image inside the retry loop with shared 429 cooldown handling."""
        candidate_urls = self._candidate_urls(url)
        httpx_err: Exception | None = None
        httpx_not_found_urls = 0

        async def _try_browser() -> tuple[bytes, str, str, int, int]:
            browser_err: Exception | None = None
            browser_not_found_urls = 0
            for target_url in candidate_urls:
                try:
                    if wait_rate_limit:
                        await wait_rate_limit()
                    if cancel_event and cancel_event.is_set():
                        raise asyncio.CancelledError
                    raw = await self.browser.fetch_binary_via_browser(target_url, referer_origin=referer_origin)
                    return await asyncio.to_thread(validate_and_normalize_image, raw)
                except Exception as e:
                    browser_err = e
                    err_str = str(e)
                    if "HTTP 404" in err_str or "HTTP 410" in err_str:
                        browser_not_found_urls += 1
                        continue
                    await sleep_or_cancel(random.uniform(1.0, 2.0), cancel_event)
            if browser_not_found_urls == len(candidate_urls):
                raise PermanentImageNotFoundError(f"源站图片不存在 ({browser_err})")
            raise RuntimeError(f"浏览器网络栈拉取失败: {browser_err}")

        if prefer_browser_first:
            try:
                return await _try_browser()
            except Exception:
                pass

        for target_url in candidate_urls:
            for attempt in range(1, self.config.max_retries + 1):
                try:
                    if wait_rate_limit:
                        await wait_rate_limit()
                    if cancel_event and cancel_event.is_set():
                        raise asyncio.CancelledError
                    resp = await client.get(target_url)
                    if resp.status_code == 429:
                        delay = on_429(resp.headers.get("Retry-After"), attempt) if on_429 else (6.0 + attempt * 3.0)
                        self._log("warning", f"图床返回 429 限流，所有插图下载暂停冷却 {delay:.1f}s 后重试...")
                        httpx_err = httpx.HTTPStatusError("429 Too Many Requests", request=resp.request, response=resp)
                        if wait_rate_limit:
                            await wait_rate_limit()
                        else:
                            await sleep_or_cancel(delay, cancel_event)
                        continue
                    if resp.status_code in (404, 410):
                        httpx_not_found_urls += 1
                        httpx_err = httpx.HTTPStatusError(
                            f"HTTP {resp.status_code} Not Found", request=resp.request, response=resp
                        )
                        # Permanent not-found: do not waste retries on this URL
                        break
                    resp.raise_for_status()
                    return await asyncio.to_thread(validate_and_normalize_image, resp.content)
                except Exception as e:
                    httpx_err = e
                    backoff = min(12.0, (1.8 ** (attempt - 1)) + random.uniform(0.5, 1.2))
                    await sleep_or_cancel(backoff, cancel_event)

        # Fallback: fetch via Playwright's APIRequestContext (shares cookies, no CORS block)
        try:
            self._log("warning", f"httpx 下载/校验图片失败，尝试浏览器网络栈回退拉取: {url}")
            return await _try_browser()
        except PermanentImageNotFoundError:
            if httpx_not_found_urls == len(candidate_urls):
                raise PermanentImageNotFoundError(f"源站图片不存在 (HTTP 404/410): {url}")
            raise RuntimeError(f"请求结果不一致，保留重试: {httpx_err}") from httpx_err
        except Exception as fallback_err:
            raise RuntimeError(f"httpx 失败 ({httpx_err}) 且浏览器回退失败 ({fallback_err})")
