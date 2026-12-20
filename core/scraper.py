from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .browser import BrowserSession
from .config import AppConfig, SOURCE_LINOVELIB
from .epub_builder import EpubBuildResult, build_volume_epub
from .image_downloader import ImageDownloader, validate_and_normalize_image
from .storage import ChapterRecord, StateStore, atomic_write_bytes, atomic_write_text
from .text_cleaner import (
    HTML_PARSER,
    clean_chapter_page_html,
    is_broken_chapter_url as _is_broken_url,
    normalize_image_url,
    validate_repaired_chapter_url,
)
from .txt_exporter import TxtBuildResult, build_volume_txt


@dataclass
class VolumeSummary:
    volume_index: int  # 1-based
    volume_name: str
    chapter_count: int
    chapters: list[tuple[str, str]] = field(default_factory=list)  # (title, url)


@dataclass
class BookCatalog:
    book_id: str
    title: str
    author: str
    publisher: str
    brief: str
    tags: list[str]
    cover_url: str | None
    volumes: list[VolumeSummary]
    source: str = SOURCE_LINOVELIB
    copyright_removed: bool = False


def _is_permanent_image_not_found_error(err: str) -> bool:
    text = err or ""
    return ("源站图片不存在" in text) or bool(re.search(r"\bhttp\s+(?:404|410)\b", text.lower()))


@dataclass
class VolumeDownloadReport:
    book_id: str
    book_title: str
    volume_index: int
    volume_name: str
    total_chapters: int
    done_chapters: int
    failed_chapters: list[dict[str, str]]
    total_images: int
    done_images: int
    failed_images: list[dict[str, str]]
    warnings: list[str]
    epub_result: EpubBuildResult | None = None
    txt_result: TxtBuildResult | None = None
    skip_images: bool = False

    @property
    def is_complete(self) -> bool:
        if self.skip_images:
            return not self.failed_chapters and self.done_chapters == self.total_chapters
        return not self.failed_chapters and not self.failed_images and self.done_chapters == self.total_chapters

    @property
    def only_dead_images_failed(self) -> bool:
        if self.skip_images or self.failed_chapters or self.done_chapters != self.total_chapters or not self.failed_images:
            return False
        return all(_is_permanent_image_not_found_error(img.get("error", "")) for img in self.failed_images)


class BiliNovelScraper:
    """
    High-reliability BiliNovel scraper & volume download orchestrator.
    - Separates catalog inspection, chapter scraping, image downloading, and EPUB building.
    - Persists every chapter/image atomically in SQLite + local cache for 100% resumability.
    - Only builds EPUB when 100% of chapters & images pass verification (unless force=True).
    """

    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        on_log: Callable[[str, str], None] | None = None,
        on_progress: Callable[[dict], None] | None = None,
        on_pause_for_human: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.origin = config.normalized_origin()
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

    def _log(self, level: str, msg: str) -> None:
        if self._on_log:
            self._on_log(level, msg)

    def _emit_progress(self, payload: dict) -> None:
        if self._on_progress:
            self._on_progress(payload)

    async def close(self) -> None:
        await self.browser.close()

    async def fetch_catalog(self, book_id: str) -> BookCatalog:
        book_id = book_id.strip()
        if not book_id.isdigit():
            raise ValueError(f"书号必须为纯数字，收到: {book_id!r}")

        main_url = f"{self.origin}/novel/{book_id}.html"
        cata_url = f"{self.origin}/novel/{book_id}/catalog"

        self._log("info", f"正在获取书籍元数据: {main_url}")
        main_html = await self.browser.fetch_html(main_url)
        meta = self._parse_book_metadata(main_html)

        self._log("info", f"正在获取书籍目录: {cata_url}")
        cata_html = await self.browser.fetch_html(cata_url)
        volumes = self._parse_catalog(cata_html, meta["title"])

        self.store.upsert_book(
            book_id=book_id,
            title=meta["title"],
            author=meta["author"],
            publisher=meta["publisher"],
            brief=meta["brief"],
            tags=meta["tags"],
            cover_url=meta["cover_url"],
        )

        return BookCatalog(
            book_id=book_id,
            title=meta["title"],
            author=meta["author"],
            publisher=meta["publisher"],
            brief=meta["brief"],
            tags=meta["tags"],
            cover_url=meta["cover_url"],
            volumes=volumes,
        )

    def _parse_book_metadata(self, main_html: str) -> dict:
        soup = BeautifulSoup(main_html, HTML_PARSER)

        title_meta = soup.find("meta", {"property": "og:novel:book_name"})
        author_meta = soup.find("meta", {"property": "og:novel:author"})
        if not title_meta or not title_meta.get("content"):
            raise ValueError("无法解析书名，请检查书号是否正确或页面是否正常加载")

        title = str(title_meta["content"]).strip()
        author = str(author_meta["content"]).strip() if author_meta and author_meta.get("content") else "未知作者"

        brief = ""
        brief_div = soup.find("div", class_="book-dec")
        if brief_div:
            for inner_div in brief_div.find_all("div"):
                inner_div.decompose()
            p = brief_div.find("p")
            brief = p.get_text("\n", strip=True) if p else brief_div.get_text("\n", strip=True)

        publisher = ""
        tags: list[str] = []
        book_meta = soup.find("div", class_="book-label")
        if book_meta:
            pub_a = book_meta.find("a", class_="label")
            if pub_a:
                publisher = pub_a.get_text(strip=True)
            span_tag = book_meta.find("span")
            if span_tag:
                tags = [a.get_text(strip=True) for a in span_tag.find_all("a") if a.get_text(strip=True)]

        cover_url = None
        cover_div = soup.find("div", class_="book-img")
        if cover_div:
            img = cover_div.find("img")
            if img:
                raw_src = img.get("data-src") or img.get("src") or ""
                normalized = normalize_image_url(str(raw_src), site_origin=self.origin)
                if normalized and not _is_broken_url(normalized):
                    cover_url = normalized

        return {
            "title": title,
            "author": author,
            "publisher": publisher,
            "brief": brief,
            "tags": tags,
            "cover_url": cover_url,
        }

    def _parse_catalog(self, cata_html: str, book_title: str) -> list[VolumeSummary]:
        soup = BeautifulSoup(cata_html, HTML_PARSER)
        vol_divs = soup.find_all("div", class_="volume")
        volumes: list[VolumeSummary] = []

        for idx, vol_div in enumerate(vol_divs, start=1):
            h2 = vol_div.find("h2", class_="v-line")
            raw_vol_name = h2.get_text(strip=True) if h2 else f"第{idx}卷"
            vol_name = raw_vol_name.replace(book_title + " ", "").strip() or raw_vol_name

            chapters: list[tuple[str, str]] = []
            for li in vol_div.find_all("li", class_="col-4"):
                a = li.find("a")
                if not a:
                    continue
                chap_title = li.get_text(strip=True)
                href = str(a.get("href") or "").strip()
                chap_url = href if href.startswith("javascript") else urljoin(self.origin, href)
                chapters.append((chap_title, chap_url))

            volumes.append(
                VolumeSummary(
                    volume_index=idx,
                    volume_name=vol_name,
                    chapter_count=len(chapters),
                    chapters=chapters,
                )
            )
        return volumes

    async def download_volume(
        self,
        book_id: str,
        volume_index: int,
        catalog: BookCatalog | None = None,
        color_chapter_title: str | None = None,
        cancel_event: asyncio.Event | None = None,
        pause_event: asyncio.Event | None = None,
    ) -> VolumeDownloadReport:
        """
        Download a single volume with full resumability, link repair, strict verification, and EPUB build.
        """
        if catalog is None:
            catalog = await self.fetch_catalog(book_id)

        if volume_index < 1 or volume_index > len(catalog.volumes):
            raise ValueError(f"卷号 {volume_index} 超出范围 (1..{len(catalog.volumes)})")

        vol = catalog.volumes[volume_index - 1]
        chap_titles = [c[0] for c in vol.chapters]
        chap_urls = [c[1] for c in vol.chapters]

        # Determine illustration/color chapter title (supports Simplified & Traditional Chinese)
        if color_chapter_title is None:
            exact_names = ("插图", "插圖", "彩页", "彩頁")
            matched_exact = next((t for t in chap_titles if t in exact_names), None)
            if matched_exact:
                color_chapter_title = matched_exact
            else:
                matched = next((t for t in chap_titles if any(k in t for k in exact_names)), "")
                color_chapter_title = matched

        # Always ensure book metadata exists in SQLite (guards against cache deletion while catalog is cached in memory)
        self.store.upsert_book(
            book_id=book_id,
            title=catalog.title,
            author=catalog.author,
            publisher=catalog.publisher,
            brief=catalog.brief,
            tags=catalog.tags,
            cover_url=catalog.cover_url,
        )

        self.store.upsert_volume(
            book_id=book_id,
            volume_index=volume_index,
            volume_name=vol.volume_name,
            color_chapter_title=color_chapter_title,
            status="downloading",
        )

        export_fmt = self.config.normalized_export_format()
        want_epub = export_fmt in ("epub", "both")
        want_txt = export_fmt in ("txt", "both")
        skip_images = not want_epub

        # If this volume was previously downloaded in TXT-only mode (skipped images),
        # reset chapter cache when upgrading to EPUB so illustrations & cover are fetched cleanly.
        if want_epub and self.store.is_volume_txt_only(book_id, volume_index):
            self._log("info", "检测到本卷上次为仅 TXT 模式（未抓取插图），正在重置章节缓存以补全插图与封面...")
            self.store.reset_volume_chapters(book_id, volume_index)
        elif skip_images:
            self.store.set_volume_txt_only(book_id, volume_index, True)

        # Reuse any previously repaired valid URLs from SQLite BEFORE ensure_chapter overwrites non-done rows
        existing_records = self.store.get_chapters(book_id, volume_index)
        for idx, rec in enumerate(existing_records):
            if idx < len(chap_urls) and _is_broken_url(chap_urls[idx]) and not _is_broken_url(rec.url):
                chap_urls[idx] = rec.url

        # Register chapters in SQLite (preserving already-done chapters and recovered URLs)
        for idx, (t, u) in enumerate(zip(chap_titles, chap_urls)):
            self.store.ensure_chapter(book_id, volume_index, idx, t, u)

        # Repair broken chapter URLs before scraping
        forward_repair_indices = await self._repair_chapter_urls(book_id, volume_index, chap_titles, chap_urls)

        # If there is no color chapter, fall back to book's main page cover as image 000 (skipped in TXT-only mode)
        if not skip_images and not color_chapter_title and catalog.cover_url:
            self.store.register_image(book_id, volume_index, catalog.cover_url, preferred_key="000")
            self._log("info", "本卷无插图页，已使用书籍主页封面作为本卷封面 (000)")

        chapters_dir = self.store.chapters_dir(book_id, volume_index)
        records = self.store.get_chapters(book_id, volume_index)
        total_chaps = len(records)
        all_warnings: list[str] = []
        completed_chaps = 0
        progress_lock = asyncio.Lock()

        concurrency = 1 if forward_repair_indices else max(1, min(4, int(getattr(self.config, "chapter_concurrency", 2))))
        mode_label = "仅 TXT（跳过插图）" if skip_images else ("EPUB + TXT" if want_txt else "EPUB")
        self._log("info", f"开始抓取《{catalog.title} - {vol.volume_name}》，共 {total_chaps} 章（格式: {mode_label}，并发标签页: {concurrency}）")

        async def _process_chapter(idx: int, rec: ChapterRecord) -> None:
            nonlocal completed_chaps
            if pause_event is not None:
                await pause_event.wait()
            if cancel_event and cancel_event.is_set():
                return

            # Resume check: skip already completed chapters whose file still exists
            if rec.status == "done" and rec.content_path and Path(rec.content_path).exists():
                self._log("info", f"[跳过已缓存] ({idx + 1}/{total_chaps}) {rec.title}")
                # Even when skipped from cache, still perform forward link repair if the next chapter is broken!
                if idx in forward_repair_indices and idx + 1 < total_chaps and _is_broken_url(chap_urls[idx + 1]):
                    src_url = chap_urls[idx] if not _is_broken_url(chap_urls[idx]) else rec.url
                    if not _is_broken_url(src_url):
                        try:
                            last_page_url = (
                                re.sub(r"\.html$", f"_{rec.page_count}.html", src_url)
                                if rec.page_count > 1
                                else src_url
                            )
                            snap = await self.browser.fetch_chapter_page(last_page_url)
                            fixed_next = validate_repaired_chapter_url(
                                snap.next_href, self.origin, book_id, chap_urls, idx + 1
                            )
                            if fixed_next:
                                chap_urls[idx + 1] = fixed_next
                                self.store.ensure_chapter(
                                    book_id, volume_index, idx + 1, chap_titles[idx + 1], fixed_next
                                )
                                self._log("info", f"已从已缓存章末页正向修复下一章链接: {chap_titles[idx + 1]} -> {fixed_next}")
                            else:
                                self._log("warning", f"已缓存章末页的下一章链接未通过校验 ({snap.next_href!r})，拒绝伪修复/串章")
                        except Exception as repair_err:
                            self._log("warning", f"从已缓存章正向修复下一章链接失败: {repair_err}")
                async with progress_lock:
                    all_warnings.extend(rec.warnings)
                    completed_chaps += 1
                    self._emit_progress(
                        {
                            "stage": "chapters",
                            "book_id": book_id,
                            "volume_index": volume_index,
                            "current": completed_chaps,
                            "total": total_chaps,
                            "message": f"跳过已缓存: {rec.title}",
                        }
                    )
                return

            current_url = chap_urls[idx]
            need_next_chap_url = idx in forward_repair_indices
            is_color_chap = bool(color_chapter_title and rec.title == color_chapter_title)

            try:
                if _is_broken_url(current_url):
                    raise ValueError(f"章节链接无效且自动修复失败: {current_url!r}")

                chap_html, page_count, chap_warnings, next_chap_url = await self._scrape_single_chapter(
                    book_id=book_id,
                    volume_index=volume_index,
                    title=rec.title,
                    start_url=current_url,
                    is_color_chap=is_color_chap,
                    need_next_chap_url=need_next_chap_url,
                    cancel_event=cancel_event,
                    pause_event=pause_event,
                    skip_images=skip_images,
                )

                dest_path = chapters_dir / f"{idx:03d}.html"
                atomic_write_text(dest_path, chap_html)
                self.store.mark_chapter_done(book_id, volume_index, idx, str(dest_path), page_count, chap_warnings)

                async with progress_lock:
                    all_warnings.extend(chap_warnings)
                    completed_chaps += 1
                    self._emit_progress(
                        {
                            "stage": "chapters",
                            "book_id": book_id,
                            "volume_index": volume_index,
                            "current": completed_chaps,
                            "total": total_chaps,
                            "message": f"已完成: {rec.title}",
                        }
                    )

                if need_next_chap_url and next_chap_url and idx + 1 < total_chaps:
                    fixed_next = validate_repaired_chapter_url(
                        next_chap_url, self.origin, book_id, chap_urls, idx + 1
                    )
                    if fixed_next:
                        chap_urls[idx + 1] = fixed_next
                        self.store.ensure_chapter(book_id, volume_index, idx + 1, chap_titles[idx + 1], fixed_next)
                        self._log("info", f"已正向修复下一章链接: {chap_titles[idx + 1]} -> {fixed_next}")
                    else:
                        self._log("warning", f"正向修复链接未通过校验 ({next_chap_url!r})，拒绝伪修复/串章")

            except asyncio.CancelledError:
                self._log("warning", f"章节下载已取消: {rec.title}")
            except Exception as e:
                self.store.mark_chapter_failed(book_id, volume_index, idx, str(e))
                self._log("error", f"章节下载失败 ({idx + 1}/{total_chaps}) {rec.title}: {e}")
                async with progress_lock:
                    completed_chaps += 1
                    self._emit_progress(
                        {
                            "stage": "chapters",
                            "book_id": book_id,
                            "volume_index": volume_index,
                            "current": completed_chaps,
                            "total": total_chaps,
                            "message": f"失败: {rec.title}",
                        }
                    )

        if concurrency == 1:
            for idx, rec in enumerate(records):
                if cancel_event and cancel_event.is_set():
                    self._log("warning", "任务已取消")
                    break
                await _process_chapter(idx, rec)
        else:
            # Process color chapter first (if any) so cover image '000' is deterministically registered
            color_items = [(i, r) for i, r in enumerate(records) if color_chapter_title and r.title == color_chapter_title]
            body_items = [(i, r) for i, r in enumerate(records) if not (color_chapter_title and r.title == color_chapter_title)]
            for idx, rec in color_items:
                if cancel_event and cancel_event.is_set():
                    break
                await _process_chapter(idx, rec)

            sem = asyncio.Semaphore(concurrency)

            async def _bounded(idx: int, rec: ChapterRecord) -> None:
                async with sem:
                    await _process_chapter(idx, rec)

            if not (cancel_event and cancel_event.is_set()):
                await asyncio.gather(*(_bounded(i, r) for i, r in body_items))

        # Download & verify all registered images (skipped completely in TXT-only mode)
        if not skip_images and not (cancel_event and cancel_event.is_set()):
            self._log("info", "开始下载并校验本卷插图...")

            def _img_prog(done: int, total: int) -> None:
                self._emit_progress(
                    {
                        "stage": "images",
                        "book_id": book_id,
                        "volume_index": volume_index,
                        "current": done,
                        "total": total,
                        "message": f"插图下载校验 {done}/{total}",
                    }
                )

            await self.image_downloader.download_volume_images(
                book_id=book_id,
                volume_index=volume_index,
                on_progress=_img_prog,
                cancel_event=cancel_event,
                pause_event=pause_event,
            )

            # Best-effort cover fallback: if primary cover '000' failed (e.g. 404) or absent,
            # try fetching the book homepage cover once so the EPUB still has a valid cover.
            if catalog.cover_url and not (cancel_event and cancel_event.is_set()):
                cur_imgs = self.store.get_images(book_id, volume_index)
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
                    await self._try_fetch_fallback_cover(book_id, volume_index, catalog.cover_url)

        # Build completion report
        report = self._build_report(book_id, catalog.title, volume_index, vol.volume_name, all_warnings, skip_images=skip_images)

        can_auto_pack = report.is_complete or (not skip_images and report.only_dead_images_failed)
        if can_auto_pack and not (cancel_event and cancel_event.is_set()):
            epub_path_str: str | None = None
            if want_epub:
                if report.only_dead_images_failed:
                    dead_cnt = len(report.failed_images)
                    self._log(
                        "warning",
                        f"所有章节已完成，仅 {dead_cnt} 张插图为源站 404/410 死链，自动跳过失效图片并构建 EPUB...",
                    )
                    report.warnings.append(f"已自动跳过 {dead_cnt} 张源站 404/410 失效插图")
                else:
                    self._log("info", "所有章节与插图均已校验通过，开始构建 EPUB...")
                self._emit_progress(
                    {
                        "stage": "packing",
                        "book_id": book_id,
                        "volume_index": volume_index,
                        "current": 1,
                        "total": 1,
                        "message": "正在打包并自检 EPUB...",
                    }
                )
                epub_result = build_volume_epub(
                    self.store,
                    book_id,
                    volume_index,
                    Path(self.config.out_dir),
                    allow_incomplete=report.only_dead_images_failed,
                    text_convert=self.config.text_convert,
                )
                report.epub_result = epub_result
                epub_path_str = str(epub_result.epub_path)
                self._log(
                    "info",
                    f"EPUB 生成并通过自检: {epub_result.epub_path} ({epub_result.chapter_count} 章, {epub_result.image_count} 图)",
                )

            if want_txt:
                self._emit_progress(
                    {
                        "stage": "packing",
                        "book_id": book_id,
                        "volume_index": volume_index,
                        "current": 1,
                        "total": 1,
                        "message": "正在导出 UTF-8 TXT...",
                    }
                )
                txt_result = build_volume_txt(
                    self.store,
                    book_id,
                    volume_index,
                    Path(self.config.out_dir),
                    allow_incomplete=False,
                    text_convert=self.config.text_convert,
                )
                report.txt_result = txt_result
                self._log(
                    "info",
                    f"TXT 导出完成: {txt_result.txt_path} ({txt_result.chapter_count} 章, {txt_result.char_count} 字)",
                )

            self.store.upsert_volume(
                book_id=book_id,
                volume_index=volume_index,
                volume_name=vol.volume_name,
                status="done",
                epub_path=epub_path_str,
            )
        else:
            self.store.upsert_volume(
                book_id=book_id,
                volume_index=volume_index,
                volume_name=vol.volume_name,
                status="incomplete",
            )
            self._log(
                "warning",
                f"本卷未全部成功（失败章节: {len(report.failed_chapters)}, 失败图片: {len(report.failed_images)}），"
                "暂不打包残缺文件，请使用「重试失败项」继续。",
            )

        return report

    async def _repair_chapter_urls(
        self, book_id: str, volume_index: int, chap_titles: list[str], chap_urls: list[str]
    ) -> set[int]:
        """Attempt backward repair for broken chapter URLs; return indices needing forward repair."""
        forward_needed: set[int] = set()
        n = len(chap_urls)

        async def _try_backward(i: int) -> bool:
            if i >= n - 1:
                return False
            if _is_broken_url(chap_urls[i + 1]):
                if not await _try_backward(i + 1):
                    return False
            snap = await self.browser.fetch_chapter_page(chap_urls[i + 1])
            fixed = validate_repaired_chapter_url(snap.prev_href, self.origin, book_id, chap_urls, i)
            if fixed:
                chap_urls[i] = fixed
                self.store.ensure_chapter(book_id, volume_index, i, chap_titles[i], fixed)
                self._log("info", f"反向修复章节链接成功: {chap_titles[i]} -> {fixed}")
                return True
            return False

        for i in range(n):
            if _is_broken_url(chap_urls[i]):
                self._log("warning", f"检测到失效链接: [{i + 1}] {chap_titles[i]}，尝试自动修复...")
                ok = await _try_backward(i)
                if not ok and i > 0:
                    forward_needed.add(i - 1)
        return forward_needed

    async def _scrape_single_chapter(
        self,
        book_id: str,
        volume_index: int,
        title: str,
        start_url: str,
        is_color_chap: bool,
        need_next_chap_url: bool,
        cancel_event: asyncio.Event | None = None,
        pause_event: asyncio.Event | None = None,
        skip_images: bool = False,
    ) -> tuple[str, int, list[str], str | None]:
        """Scrape all paginated sub-pages of one chapter."""
        pages_html: list[str] = []
        warnings: list[str] = []
        page_no = 1
        current_url = start_url
        next_chap_url: str | None = None
        first_image_seen = False

        def _reg_img(url: str) -> str:
            nonlocal first_image_seen
            if skip_images:
                return ""
            if is_color_chap and not first_image_seen:
                first_image_seen = True
                return self.store.register_image(book_id, volume_index, url, preferred_key="000")
            return self.store.register_image(book_id, volume_index, url)

        while True:
            if pause_event is not None:
                await pause_event.wait()
            if cancel_event and cancel_event.is_set():
                raise asyncio.CancelledError("任务已取消")
            self._log("info", f"  抓取 {title} - 第 {page_no} 页")
            snap = await self.browser.fetch_chapter_page(current_url)
            cleaned = clean_chapter_page_html(
                text_content_html=snap.text_content_html,
                has_woff2=snap.has_woff2,
                register_image=_reg_img,
                is_cover_first_image=is_color_chap,
                site_origin=self.origin,
            )
            pages_html.append(cleaned.paragraphs_html)
            for w in cleaned.warnings:
                warnings.append(f"{title} 第{page_no}页: {w}")

            # Check if next paginated page (e.g. xxx_2.html) exists in page links (exact path match)
            expected_next_path = re.sub(r"\.html$", f"_{page_no + 1}.html", urlparse(start_url).path)
            if any(urlparse(urljoin(current_url, link)).path == expected_next_path for link in snap.page_links):
                page_no += 1
                current_url = urljoin(self.origin, expected_next_path)
            else:
                if need_next_chap_url and snap.next_href and not _is_broken_url(snap.next_href):
                    next_chap_url = urljoin(self.origin, snap.next_href)
                break

        combined = "\n".join(p for p in pages_html if p)
        if not combined.strip() and not (is_color_chap and (first_image_seen or skip_images)):
            raise ValueError("章节所有分页清洗后内容均为空")

        return combined, page_no, warnings, next_chap_url

    async def _try_fetch_fallback_cover(self, book_id: str, volume_index: int, cover_url: str) -> None:
        """Best-effort fetch of catalog.cover_url as 'cover_fallback' when cover '000' is missing/404."""
        try:
            raw: bytes | None = None
            try:
                import httpx

                cookie_str, ua = await self.browser.get_cookies_header()
                headers = {"User-Agent": ua, "Referer": self.origin + "/"}
                if cookie_str:
                    headers["Cookie"] = cookie_str
                async with httpx.AsyncClient(headers=headers, timeout=15.0, follow_redirects=True, http2=False) as client:
                    resp = await client.get(cover_url)
                    resp.raise_for_status()
                    raw = resp.content
            except Exception:
                try:
                    raw = await self.browser.fetch_binary_via_browser(cover_url)
                except Exception:
                    raw = None
            if not raw:
                return
            final_bytes, ext, mime, w, h = validate_and_normalize_image(raw)
            actual_key = self.store.register_image(book_id, volume_index, cover_url, preferred_key="cover_fallback")
            img_dir = self.store.volume_dir(book_id, volume_index) / "images"
            img_dir.mkdir(parents=True, exist_ok=True)
            dest = img_dir / f"{actual_key}{ext}"
            atomic_write_bytes(dest, final_bytes)
            self.store.mark_image_done(book_id, volume_index, actual_key, str(dest), mime, w, h)
            self._log("info", f"已使用书籍主页封面作为本卷兜底封面 [{actual_key}]: {cover_url}")
        except Exception:
            pass

    def _build_report(
        self,
        book_id: str,
        book_title: str,
        volume_index: int,
        volume_name: str,
        warnings: list[str],
        skip_images: bool = False,
    ) -> VolumeDownloadReport:
        chapters: list[ChapterRecord] = self.store.get_chapters(book_id, volume_index)
        images = self.store.get_images(book_id, volume_index)

        done_chaps = sum(1 for c in chapters if c.status == "done")
        failed_chaps = [
            {"index": str(c.chapter_index + 1), "title": c.title, "error": c.error or "未完成"}
            for c in chapters
            if c.status != "done"
        ]
        done_imgs = 0 if skip_images else sum(1 for i in images if i.status == "done")
        failed_imgs = (
            []
            if skip_images
            else [
                {"key": i.image_key, "url": i.url, "error": i.error or "未完成"}
                for i in images
                if i.status != "done"
            ]
        )

        return VolumeDownloadReport(
            book_id=book_id,
            book_title=book_title,
            volume_index=volume_index,
            volume_name=volume_name,
            total_chapters=len(chapters),
            done_chapters=done_chaps,
            failed_chapters=failed_chaps,
            total_images=0 if skip_images else len(images),
            done_images=done_imgs,
            failed_images=failed_imgs,
            warnings=warnings,
            skip_images=skip_images,
        )
