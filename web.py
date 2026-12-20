from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import uuid
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.bookshelf import BookshelfStore
from core.config import (
    AppConfig,
    BASE_DIR,
    RESOURCE_DIR,
    SOURCE_LINOVELIB,
    SOURCE_WENKU8,
    VALID_EXPORT_FORMATS,
    is_valid_book_key,
    make_book_key,
    normalize_source,
    parse_volume_spec,
    sanitize_filename,
    split_book_key,
)
from core.epub_builder import VALID_CONVERT_MODES, _convert_text, _get_converter, build_volume_epub
from core.image_downloader import validate_and_normalize_image
from core.scraper import BiliNovelScraper
from core.storage import StateStore
from core.txt_exporter import build_volume_txt
from core.wenku8 import Wenku8Scraper

STATIC_DIR = RESOURCE_DIR / "static"


class TaskManager:
    """Single-worker async task manager with live logs, progress, cancel, and human-check pause/resume."""

    def __init__(self) -> None:
        self.config = AppConfig.load()
        self.config.ensure_dirs()
        self.store = StateStore(self.config.cache_dir)
        self.bookshelf = BookshelfStore(BASE_DIR)

        self.running: bool = False
        self.paused: bool = False
        self.run_id: str = ""
        self.current_task: asyncio.Task | None = None
        self.cancel_event = asyncio.Event()
        self.pause_event = asyncio.Event()
        self.pause_event.set()  # set = running, cleared = paused
        self.human_resume_event = asyncio.Event()
        self.paused_message: str | None = None

        self.progress: dict[str, Any] = {}
        self.logs: deque[dict[str, Any]] = deque(maxlen=300)
        self.reports: list[dict[str, Any]] = []
        self.current_job: dict[str, str] | None = None
        self.active_volume: tuple[str, int] | None = None
        self.remaining_vols_in_current_job: set[tuple[str, int]] | None = None
        self.pending_queue: deque[dict[str, str]] = deque()
        self._catalog_cache: dict[tuple[str, str, str], tuple[float, Any]] = {}
        self._catalog_cache_ttl: float = 300.0  # 5 minutes
        self._scraper_lock = asyncio.Lock()
        self._login_browser_active: bool = False
        self._notify_cb = None

    def _ensure_login_browser_closed(self) -> None:
        if self._login_browser_active:
            raise HTTPException(status_code=409, detail="文库登录浏览器窗口尚未关闭，请先完成登录并关闭该窗口")

    def _origin_for_source(self, source: str) -> str:
        return self.config.normalized_wenku8_origin() if normalize_source(source) == SOURCE_WENKU8 else self.config.normalized_origin()

    def _make_scraper(self, source: str, with_progress: bool = False):
        on_prog = self.update_progress if with_progress else None
        if normalize_source(source) == SOURCE_WENKU8:
            return Wenku8Scraper(
                self.config,
                self.store,
                on_log=self.add_log,
                on_progress=on_prog,
                on_pause_for_human=self.pause_for_human,
            )
        return BiliNovelScraper(
            self.config,
            self.store,
            on_log=self.add_log,
            on_progress=on_prog,
            on_pause_for_human=self.pause_for_human,
        )

    def get_cached_catalog(self, book_key: str):
        source, _ = split_book_key(book_key)
        key = (source, self._origin_for_source(source), str(book_key).strip())
        entry = self._catalog_cache.get(key)
        if not entry:
            return None
        ts, cat = entry
        if time.monotonic() - ts > self._catalog_cache_ttl:
            self._catalog_cache.pop(key, None)
            return None
        return cat

    def set_cached_catalog(self, book_key: str, cat) -> None:
        source, _ = split_book_key(book_key)
        key = (source, self._origin_for_source(source), str(book_key).strip())
        self._catalog_cache[key] = (time.monotonic(), cat)

    def get_protected_volumes(self) -> set[tuple[str, int]]:
        """Volumes currently being downloaded or not yet started (already-finished volumes can be deleted)."""
        protected: set[tuple[str, int]] = set()
        if not self.running:
            return protected
        if self.active_volume is not None:
            protected.add(self.active_volume)
        if self.remaining_vols_in_current_job is not None:
            protected.update(self.remaining_vols_in_current_job)
        elif self.current_job:
            for v in parse_volume_spec(self.current_job["volumes"]):
                protected.add((str(self.current_job["book_id"]), v))
        for q in list(self.pending_queue):
            for v in parse_volume_spec(q["volumes"]):
                protected.add((str(q["book_id"]), v))
        return protected

    def is_volume_protected(self, book_id: str, volume_index: int) -> bool:
        return (str(book_id).strip(), int(volume_index)) in self.get_protected_volumes()

    def is_volume_downloading(self, book_id: str, volume_index: int) -> bool:
        if not self.running:
            return False
        target = (str(book_id).strip(), int(volume_index))
        if self.active_volume is not None:
            return self.active_volume == target
        if self.current_job:
            return target in {(str(self.current_job["book_id"]), v) for v in parse_volume_spec(self.current_job["volumes"])}
        return False

    def set_notify_callback(self, cb) -> None:
        self._notify_cb = cb

    def _notify(self, title: str, message: str) -> None:
        if self._notify_cb:
            try:
                self._notify_cb(title, message)
            except Exception:
                pass

    def add_log(self, level: str, message: str) -> None:
        self.logs.append({"ts": time.strftime("%H:%M:%S"), "level": level, "message": message})

    def update_progress(self, payload: dict[str, Any]) -> None:
        self.progress = payload

    async def pause_for_human(self, message: str) -> None:
        self.paused_message = message
        self._notify("需要人工验证", "检测到站点验证，请在 Edge 窗口中完成后点「继续下载」。")
        self.human_resume_event.clear()
        await self.human_resume_event.wait()
        self.paused_message = None

    def resume_human(self) -> bool:
        if self.paused_message is None:
            return False
        self.paused_message = None
        self.human_resume_event.set()
        return True

    def pause(self) -> bool:
        if not self.running or self.paused:
            return False
        self.paused = True
        self.pause_event.clear()
        self.add_log("warning", "已请求暂停：当前页完成后将挂起（不会打包残缺书），可随时点击「继续」恢复。")
        return True

    def resume(self) -> bool:
        if not self.running or not self.paused:
            return False
        self.paused = False
        self.pause_event.set()
        self.add_log("info", "已恢复下载任务。")
        return True

    def cancel(self) -> bool:
        if not self.running:
            return False
        self.cancel_event.set()
        self.paused = False
        self.pause_event.set()
        self.human_resume_event.set()
        cleared = len(self.pending_queue)
        self.pending_queue.clear()
        extra = f"（已同时清空 {cleared} 个等待中任务）" if cleared else ""
        self.add_log("warning", f"收到取消请求，将在当前步骤结束后停止{extra}（已下内容保存在缓存中，不会打包残缺书）...")
        return True

    def remove_queued_item(self, job_id: str) -> bool:
        for item in list(self.pending_queue):
            if item["id"] == job_id:
                self.pending_queue.remove(item)
                self.add_log("info", f"已从等待队列移除: 书号 {item['book_id']} (卷号 {item['volumes']})")
                return True
        return False

    async def query_catalog(self, book_id: str, source: str = SOURCE_LINOVELIB) -> dict[str, Any]:
        if self.running:
            raise HTTPException(status_code=409, detail="当前有下载任务正在运行，请等待完成或取消后再查询目录")
        self._ensure_login_browser_closed()
        norm_source = normalize_source(source)
        book_key = make_book_key(norm_source, book_id)
        actual_source, raw_id = split_book_key(book_key)
        async with self._scraper_lock:
            scraper = self._make_scraper(actual_source, with_progress=False)
            try:
                cat = await scraper.fetch_catalog(book_key)
                self.set_cached_catalog(book_key, cat)
                done_vols: set[int] = set()
                shelf_book = self.bookshelf.get_book(book_key)
                if shelf_book:
                    done_vols.update(int(v) for v in shelf_book.get("downloaded_volumes", []))
                for r in self.store.list_cached_volumes():
                    if str(r["book_id"]) == book_key and r["status"] == "done":
                        done_vols.add(int(r["volume_index"]))
                return {
                    "book_id": cat.book_id,
                    "raw_book_id": raw_id,
                    "source": actual_source,
                    "copyright_removed": bool(getattr(cat, "copyright_removed", False)),
                    "title": cat.title,
                    "author": cat.author,
                    "publisher": cat.publisher,
                    "brief": cat.brief,
                    "tags": cat.tags,
                    "cover_url": cat.cover_url,
                    "downloaded_volumes": sorted(done_vols),
                    "volumes": [
                        {
                            "volume_index": v.volume_index,
                            "volume_name": v.volume_name,
                            "chapter_count": v.chapter_count,
                        }
                        for v in cat.volumes
                    ],
                }
            finally:
                await scraper.close()

    def start_download_queue(self, queue: list[tuple[str, str]]) -> dict[str, Any]:
        """Start downloading or append (book_key, volume_spec) items to the live dynamic queue."""
        if not queue:
            raise HTTPException(status_code=400, detail="没有需要下载的分卷")

        validated_jobs: list[dict[str, str]] = []
        for b_id, v_spec in queue:
            b_id_clean = str(b_id).strip()
            v_spec_clean = str(v_spec).strip()
            if not is_valid_book_key(b_id_clean):
                raise HTTPException(status_code=400, detail=f"无效的书号: {b_id_clean!r}")
            vols = parse_volume_spec(v_spec_clean)
            if not vols:
                raise HTTPException(status_code=400, detail=f"书号 {b_id_clean} 未指定有效卷号")
            source, raw_id = split_book_key(b_id_clean)
            validated_jobs.append(
                {
                    "id": uuid.uuid4().hex[:8],
                    "book_id": b_id_clean,
                    "raw_book_id": raw_id,
                    "source": source,
                    "volumes": v_spec_clean,
                }
            )

        # If a download is already running, dynamically append to pending_queue (volume-level deduplication)
        if self.running:
            if self.cancel_event.is_set():
                raise HTTPException(status_code=409, detail="正在取消当前任务，请稍候 1 秒后再试")
            existing_vols: set[tuple[str, int]] = set()
        else:
            self._ensure_login_browser_closed()
            existing_vols = None

        if existing_vols is not None:
            if self.current_job:
                for v in parse_volume_spec(self.current_job["volumes"]):
                    existing_vols.add((self.current_job["book_id"], v))
            for q in self.pending_queue:
                for v in parse_volume_spec(q["volumes"]):
                    existing_vols.add((q["book_id"], v))

            added = 0
            for job in validated_jobs:
                b_id = job["book_id"]
                new_vols = [v for v in parse_volume_spec(job["volumes"]) if (b_id, v) not in existing_vols]
                if not new_vols:
                    continue
                for v in new_vols:
                    existing_vols.add((b_id, v))
                filtered_job = {
                    "id": job["id"],
                    "book_id": b_id,
                    "raw_book_id": job["raw_book_id"],
                    "source": job["source"],
                    "volumes": ",".join(str(v) for v in new_vols),
                }
                self.pending_queue.append(filtered_job)
                added += 1
                self.add_log("info", f"已追加到等待队列: 书号 {b_id} (卷号 {filtered_job['volumes']})")
            if added == 0:
                raise HTTPException(status_code=409, detail="所选分卷已在下载或等待队列中")
            return {"ok": True, "queued": True, "added": added, "queue_size": len(self.pending_queue)}

        for job in validated_jobs:
            self.pending_queue.append(job)

        self.running = True
        self.paused = False
        self.run_id = uuid.uuid4().hex[:8]
        self.cancel_event.clear()
        self.pause_event.set()
        self.paused_message = None
        self.reports = []
        self.current_job = None
        self.progress = {"stage": "init", "current": 0, "total": len(validated_jobs), "message": "准备启动..."}
        self.logs.clear()
        self.add_log("info", f"创建下载队列，共 {len(validated_jobs)} 项任务")

        async def _runner() -> None:
            job_error_cnt = 0
            try:
                while True:
                    async with self._scraper_lock:
                        scraper = None
                        scraper_source: str | None = None
                        try:
                            while self.pending_queue and not self.cancel_event.is_set():
                                job = self.pending_queue.popleft()
                                self.current_job = job
                                b_id = job["book_id"]
                                job_source, raw_id = split_book_key(b_id)
                                v_spec = job["volumes"]
                                try:
                                    if scraper is None or scraper_source != job_source:
                                        if scraper is not None:
                                            await scraper.close()
                                        scraper = self._make_scraper(job_source, with_progress=True)
                                        scraper_source = job_source

                                    cat = self.get_cached_catalog(b_id)
                                    if cat is not None:
                                        self.add_log("info", f"命中近期目录缓存，跳过重复抓取目录: 《{cat.title}》")
                                    else:
                                        cat = await scraper.fetch_catalog(b_id)
                                        self.set_cached_catalog(b_id, cat)
                                    # Sync latest volume count if book is on bookshelf
                                    if self.bookshelf.get_book(b_id):
                                        self.bookshelf.upsert_book(
                                            book_id=b_id,
                                            title=cat.title,
                                            author=cat.author,
                                            publisher=cat.publisher,
                                            latest_volume_count=len(cat.volumes),
                                            cover_url=cat.cover_url,
                                        )
                                    if getattr(cat, "copyright_removed", False):
                                        raise RuntimeError(f"《{cat.title}》在源站因版权问题已下架，无法下载")
                                    valid_vols = parse_volume_spec(v_spec, max_volume=len(cat.volumes))
                                    self.remaining_vols_in_current_job = {(b_id, v) for v in valid_vols}
                                    for vol_idx in valid_vols:
                                        if self.cancel_event.is_set():
                                            break
                                        self.active_volume = (b_id, vol_idx)
                                        try:
                                            rep = await scraper.download_volume(
                                                book_id=b_id,
                                                volume_index=vol_idx,
                                                catalog=cat,
                                                cancel_event=self.cancel_event,
                                                pause_event=self.pause_event,
                                            )
                                        finally:
                                            self.active_volume = None
                                            if self.remaining_vols_in_current_job is not None:
                                                self.remaining_vols_in_current_job.discard((b_id, vol_idx))
                                        vol_packed = rep.is_complete or (rep.epub_result is not None) or (rep.txt_result is not None)
                                        if vol_packed:
                                            self.bookshelf.mark_volume_downloaded(b_id, vol_idx)
                                        self.reports.append(
                                            {
                                                "book_id": rep.book_id,
                                                "raw_book_id": raw_id,
                                                "source": job_source,
                                                "book_title": rep.book_title,
                                                "volume_index": rep.volume_index,
                                                "volume_name": rep.volume_name,
                                                "is_complete": vol_packed,
                                                "skip_images": bool(getattr(rep, "skip_images", False)),
                                                "skipped_dead_images": len(rep.failed_images) if rep.only_dead_images_failed else 0,
                                                "done_chapters": rep.done_chapters,
                                                "total_chapters": rep.total_chapters,
                                                "failed_chapters": rep.failed_chapters,
                                                "done_images": rep.done_images,
                                                "total_images": rep.total_images,
                                                "failed_images": rep.failed_images,
                                                "warnings": rep.warnings,
                                                "epub_path": str(rep.epub_result.epub_path) if rep.epub_result else None,
                                                "txt_path": str(rep.txt_result.txt_path) if getattr(rep, "txt_result", None) else None,
                                            }
                                        )
                                except Exception as job_err:
                                    job_error_cnt += 1
                                    self.add_log("error", f"队列任务失败 (书号 {b_id}, 卷号 {v_spec}): {job_err}")
                                finally:
                                    self.remaining_vols_in_current_job = None
                        except Exception as e:
                            job_error_cnt += 1
                            self.add_log("error", f"任务异常终止: {e}")
                        finally:
                            self.active_volume = None
                            self.remaining_vols_in_current_job = None
                            self.current_job = None
                            if scraper is not None:
                                await scraper.close()

                    # Atomically check if new tasks were enqueued during `await scraper.close()`
                    if self.pending_queue and not self.cancel_event.is_set():
                        self.add_log("info", "检测到收尾期间新追加的任务，继续执行队列...")
                        continue

                    self.add_log("info", "队列任务已全部结束。")
                    if self.cancel_event.is_set():
                        self.progress = {"stage": "done", "current": 0, "total": 0, "message": "已取消"}
                    elif self.reports or job_error_cnt > 0:
                        ok_cnt = sum(1 for r in self.reports if r["is_complete"])
                        fail_vol_cnt = len(self.reports) - ok_cnt
                        total_cnt = len(self.reports) + job_error_cnt
                        total_fail = fail_vol_cnt + job_error_cnt
                        if total_fail == 0:
                            self.progress = {
                                "stage": "done",
                                "current": ok_cnt,
                                "total": len(self.reports),
                                "message": "全部下载完成",
                            }
                            summary = f"成功打包 {ok_cnt} 卷，全部校验通过！"
                        else:
                            self.progress = {
                                "stage": "done",
                                "current": ok_cnt,
                                "total": total_cnt,
                                "message": f"下载结束（{total_fail} 项失败）",
                            }
                            summary = f"成功打包 {ok_cnt} 卷，{total_fail} 项失败，请查看日志"
                        self._notify("哔哩轻小说下载完成", summary)
                    else:
                        self.progress = {"stage": "done", "current": 0, "total": 0, "message": "队列已结束"}
                    break
            finally:
                self.running = False
                self.paused = False
                self.active_volume = None
                self.remaining_vols_in_current_job = None
                self.current_job = None
                self.pause_event.set()
                self.paused_message = None

        self.current_task = asyncio.create_task(_runner())
        return {"ok": True, "queued": False, "queue_size": len(self.pending_queue)}

    def start_download(self, book_id: str, volume_spec: str) -> dict[str, Any]:
        return self.start_download_queue([(book_id, volume_spec)])

    async def _fetch_cover_thumbnail(self, scraper, book_id: str, cover_url: str | None) -> None:
        if not cover_url or self.bookshelf.cover_path(book_id).exists():
            return
        source, _ = split_book_key(book_id)
        ref_origin = self._origin_for_source(source)
        raw: bytes | None = None
        try:
            import httpx

            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Referer": ref_origin + "/",
            }
            if source != SOURCE_WENKU8:
                cookie_str, ua = await scraper.browser.get_cookies_header()
                headers["User-Agent"] = ua
                if cookie_str:
                    headers["Cookie"] = cookie_str
            async with httpx.AsyncClient(headers=headers, timeout=15.0, follow_redirects=True, http2=False) as client:
                resp = await client.get(cover_url)
                resp.raise_for_status()
                raw = resp.content
        except Exception:
            try:
                raw = await scraper.browser.fetch_binary_via_browser(cover_url, referer_origin=ref_origin)
            except Exception:
                raw = None
        if raw:
            try:
                final_bytes, _, _, _, _ = validate_and_normalize_image(raw)
                self.bookshelf.save_cover(book_id, final_bytes)
            except Exception:
                pass

    async def add_to_bookshelf(self, book_id: str, source: str = SOURCE_LINOVELIB) -> dict[str, Any]:
        book_key = make_book_key(source, book_id)
        actual_source, _ = split_book_key(book_key)
        ref_origin = self._origin_for_source(actual_source)
        cached_cat = self.get_cached_catalog(book_key)
        if cached_cat is not None:
            if cached_cat.cover_url and not self.bookshelf.cover_path(book_key).exists():
                try:
                    import httpx

                    headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                        "Referer": ref_origin + "/",
                    }
                    async with httpx.AsyncClient(headers=headers, timeout=12.0, follow_redirects=True, http2=False) as client:
                        resp = await client.get(cached_cat.cover_url)
                        resp.raise_for_status()
                        final_bytes, _, _, _, _ = validate_and_normalize_image(resp.content)
                        self.bookshelf.save_cover(book_key, final_bytes)
                except Exception:
                    pass
            cached_done = [
                int(r["volume_index"])
                for r in self.store.list_cached_volumes()
                if str(r["book_id"]) == book_key and r["status"] == "done"
            ]
            return self.bookshelf.upsert_book(
                book_id=book_key,
                title=cached_cat.title,
                author=cached_cat.author,
                publisher=cached_cat.publisher,
                latest_volume_count=len(cached_cat.volumes),
                cover_url=cached_cat.cover_url,
                initial_downloaded=cached_done,
            )

        if self.running:
            raise HTTPException(status_code=409, detail="当前有下载任务正在运行，请等待完成或取消后再操作书架")
        self._ensure_login_browser_closed()
        async with self._scraper_lock:
            scraper = self._make_scraper(actual_source, with_progress=False)
            try:
                cat = await scraper.fetch_catalog(book_key)
                self.set_cached_catalog(book_key, cat)
                await self._fetch_cover_thumbnail(scraper, book_key, cat.cover_url)
                cached_done = [
                    int(r["volume_index"])
                    for r in self.store.list_cached_volumes()
                    if str(r["book_id"]) == book_key and r["status"] == "done"
                ]
                return self.bookshelf.upsert_book(
                    book_id=book_key,
                    title=cat.title,
                    author=cat.author,
                    publisher=cat.publisher,
                    latest_volume_count=len(cat.volumes),
                    cover_url=cat.cover_url,
                    initial_downloaded=cached_done,
                )
            finally:
                await scraper.close()

    async def check_bookshelf_updates(self, source: str | None = None) -> dict[str, Any]:
        if self.running:
            raise HTTPException(status_code=409, detail="当前有下载任务正在运行，请等待完成或取消后再检查更新")
        self._ensure_login_browser_closed()
        books = self.bookshelf.list_books()
        target_source = normalize_source(source) if source else None
        if target_source:
            books = [b for b in books if b.get("source", SOURCE_LINOVELIB) == target_source]
        if not books:
            return {"checked": 0, "total_new_volumes": 0, "books": []}
        async with self._scraper_lock:
            # Group by source so only one browser session ever holds browser_profile at a time
            checked = 0
            sources_to_check = (target_source,) if target_source else (SOURCE_LINOVELIB, SOURCE_WENKU8)
            for src in sources_to_check:
                src_books = [b for b in books if b.get("source", SOURCE_LINOVELIB) == src]
                if not src_books:
                    continue
                scraper = self._make_scraper(src, with_progress=False)
                try:
                    for b in src_books:
                        b_id = b["book_id"]
                        try:
                            cat = await scraper.fetch_catalog(b_id)
                            self.set_cached_catalog(b_id, cat)
                            await self._fetch_cover_thumbnail(scraper, b_id, cat.cover_url)
                            self.bookshelf.upsert_book(
                                book_id=b_id,
                                title=cat.title,
                                author=cat.author,
                                publisher=cat.publisher,
                                latest_volume_count=len(cat.volumes),
                                cover_url=cat.cover_url,
                            )
                            checked += 1
                        except Exception as e:
                            self.add_log("warning", f"检查书架《{b.get('title', b_id)}》更新失败: {e}")
                finally:
                    await scraper.close()
        updated = self.bookshelf.list_books()
        if target_source:
            updated = [b for b in updated if b.get("source", SOURCE_LINOVELIB) == target_source]
        total_new = sum(int(x["new_count"]) for x in updated)
        return {"checked": checked, "total_new_volumes": total_new, "books": updated}

    async def open_wenku8_login(self) -> dict[str, Any]:
        if self.running:
            raise HTTPException(status_code=409, detail="当前有下载任务正在运行，请等待完成或取消后再打开登录窗口")
        self._ensure_login_browser_closed()
        async with self._scraper_lock:
            scraper = Wenku8Scraper(self.config, self.store, on_log=self.add_log)
            self._login_browser_active = True
            try:
                await scraper.open_login_page()
            except Exception:
                self._login_browser_active = False
                await scraper.close()
                raise

            async def _wait_closed() -> None:
                saved_once = False
                try:
                    if scraper.browser._context is not None:
                        while scraper.browser._context.pages:
                            try:
                                auth_cnt = await scraper.persist_cookies_from_browser(preserve_existing_auth=True)
                                if auth_cnt > 0 and not saved_once:
                                    saved_once = True
                                    self.add_log("info", f"[文库] 已自动同步登录态 Cookie ({auth_cnt} 项) 至本地文件")
                            except Exception:
                                pass
                            await asyncio.sleep(1.0)
                except Exception:
                    pass
                finally:
                    try:
                        await scraper.persist_cookies_from_browser(preserve_existing_auth=True)
                    except Exception:
                        pass
                    try:
                        await scraper.close()
                    finally:
                        self._login_browser_active = False

            asyncio.create_task(_wait_closed())
            return {"ok": True, "url": f"{self.config.normalized_wenku8_origin()}/login.php"}

    def get_state(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "paused": self.paused,
            "run_id": self.run_id,
            "paused_message": self.paused_message,
            "current_job": self.current_job,
            "pending_queue": list(self.pending_queue),
            "progress": self.progress,
            "logs": list(self.logs),
            "reports": self.reports,
        }


manager = TaskManager()
app = FastAPI(title="哔哩轻小说高可靠 EPUB 下载器")


@app.middleware("http")
async def _localhost_csrf_guard(request: Request, call_next):
    """Block cross-origin mutating requests from external websites to localhost API."""
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch_site == "cross-site":
            return JSONResponse(status_code=403, content={"detail": "Forbidden cross-site request"})
        origin = (request.headers.get("origin") or "").strip()
        if origin:
            parsed = urlparse(origin)
            allowed_hosts = {"127.0.0.1", "localhost", "::1"}
            req_host = (request.headers.get("host") or "").split(":")[0].strip().lower()
            if req_host:
                allowed_hosts.add(req_host)
            if (parsed.hostname or "").lower() not in allowed_hosts:
                return JSONResponse(status_code=403, content={"detail": "Forbidden cross-origin request"})
    return await call_next(request)


class DownloadRequest(BaseModel):
    book_id: str
    volumes: str
    source: str = SOURCE_LINOVELIB


class RepackRequest(BaseModel):
    book_id: str
    volume_index: int
    allow_incomplete: bool = False


class ExportTxtRequest(BaseModel):
    book_id: str
    volume_index: int
    allow_incomplete: bool = True


class ConfigUpdate(BaseModel):
    site_origin: str | None = None
    wenku8_origin: str | None = None
    export_format: str | None = None
    text_convert: str | None = None
    out_dir: str | None = None
    min_interval_sec: float | None = None
    max_interval_sec: float | None = None
    chapter_concurrency: int | None = None
    image_concurrency: int | None = None
    max_retries: int | None = None
    browser_channel: str | None = None
    headless: bool | None = None


class BookshelfAddRequest(BaseModel):
    book_id: str
    source: str = SOURCE_LINOVELIB


class BookshelfDownloadNewRequest(BaseModel):
    book_id: str | None = None
    source: str | None = None


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/api/config")
async def get_config() -> dict[str, Any]:
    return asdict(manager.config)


@app.post("/api/config")
async def update_config(payload: ConfigUpdate) -> dict[str, Any]:
    data = payload.model_dump(exclude_none=True)
    for k, v in data.items():
        setattr(manager.config, k, v)
    manager.config.__post_init__()
    if manager.config.max_interval_sec < manager.config.min_interval_sec:
        manager.config.max_interval_sec = manager.config.min_interval_sec
    manager.config.chapter_concurrency = max(1, min(4, int(manager.config.chapter_concurrency)))
    if manager.config.text_convert not in VALID_CONVERT_MODES:
        manager.config.text_convert = "none"
    if manager.config.export_format not in VALID_EXPORT_FORMATS:
        manager.config.export_format = "epub"
    manager.config.ensure_dirs()
    manager.config.save()
    return asdict(manager.config)


@app.get("/api/catalog/{book_id}")
async def api_catalog(book_id: str, source: str = SOURCE_LINOVELIB) -> dict[str, Any]:
    try:
        return await manager.query_catalog(book_id, source=source)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/wenku8/open-login")
async def api_wenku8_open_login() -> dict[str, Any]:
    try:
        return await manager.open_wenku8_login()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/tasks/download")
async def api_start_download(req: DownloadRequest) -> dict[str, Any]:
    try:
        book_key = make_book_key(req.source, req.book_id.strip())
        return manager.start_download(book_key, req.volumes.strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/tasks/queue/{job_id}")
async def api_remove_queued_job(job_id: str) -> dict[str, Any]:
    return {"ok": manager.remove_queued_item(job_id.strip())}


@app.post("/api/tasks/pause")
async def api_pause() -> dict[str, Any]:
    return {"ok": manager.pause()}


@app.post("/api/tasks/resume")
async def api_resume() -> dict[str, Any]:
    return {"ok": manager.resume()}


@app.post("/api/tasks/cancel")
async def api_cancel() -> dict[str, Any]:
    return {"ok": manager.cancel()}


@app.post("/api/tasks/logs/clear")
async def api_clear_logs() -> dict[str, Any]:
    manager.logs.clear()
    return {"ok": True}


@app.post("/api/open-download-dir")
async def api_open_download_dir() -> dict[str, Any]:
    p = Path(manager.config.out_dir)
    p.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(p))
    return {"ok": True, "path": str(p)}


@app.post("/api/tasks/resume-human")
async def api_resume_human() -> dict[str, Any]:
    return {"ok": manager.resume_human()}


@app.get("/api/tasks/state")
async def api_task_state() -> dict[str, Any]:
    return manager.get_state()


@app.get("/api/cache")
async def api_cache() -> list[dict[str, Any]]:
    rows = manager.store.list_cached_volumes()
    out: list[dict[str, Any]] = []
    for r in rows:
        b_id = str(r.get("book_id", ""))
        if is_valid_book_key(b_id):
            source, raw_id = split_book_key(b_id)
        else:
            source, raw_id = SOURCE_LINOVELIB, b_id
        out.append({**r, "source": source, "raw_book_id": raw_id})
    return out


@app.post("/api/export-txt")
async def api_export_txt(req: ExportTxtRequest) -> dict[str, Any]:
    b_id = req.book_id.strip()
    if not is_valid_book_key(b_id):
        raise HTTPException(status_code=400, detail="无效的书号")
    if manager.is_volume_downloading(b_id, req.volume_index):
        raise HTTPException(status_code=409, detail="该卷正在下载中，请等待本卷完成后再导出 TXT")
    try:
        res = await asyncio.to_thread(
            build_volume_txt,
            manager.store,
            b_id,
            req.volume_index,
            Path(manager.config.out_dir),
            req.allow_incomplete,
            manager.config.text_convert,
        )
        return {
            "ok": True,
            "txt_path": str(res.txt_path),
            "chapter_count": res.chapter_count,
            "char_count": res.char_count,
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/cache")
async def api_clear_all_cache(only_done: bool = False, source: str | None = None) -> dict[str, Any]:
    target_source = normalize_source(source) if source else None
    if not only_done and not target_source and not manager.running:
        deleted = await asyncio.to_thread(manager.store.clear_all_cache)
        return {"ok": True, "deleted": deleted, "skipped": 0, "only_done": False, "source": None}

    protected = manager.get_protected_volumes()
    rows = manager.store.list_cached_volumes()

    def _delete_filtered() -> tuple[int, int]:
        deleted_cnt = 0
        skipped_cnt = 0
        for r in rows:
            if only_done and r.get("status") != "done":
                continue
            b_id = str(r["book_id"]).strip()
            if target_source:
                row_src = split_book_key(b_id)[0] if is_valid_book_key(b_id) else SOURCE_LINOVELIB
                if row_src != target_source:
                    continue
            v_idx = int(r["volume_index"])
            if (b_id, v_idx) in protected:
                skipped_cnt += 1
                continue
            if manager.store.delete_volume_cache(b_id, v_idx):
                deleted_cnt += 1
        return deleted_cnt, skipped_cnt

    deleted, skipped = await asyncio.to_thread(_delete_filtered)
    return {"ok": True, "deleted": deleted, "skipped": skipped, "only_done": only_done, "source": target_source}


@app.post("/api/cache/retry-incomplete")
async def api_retry_all_incomplete(source: str | None = None) -> dict[str, Any]:
    target_source = normalize_source(source) if source else None
    rows = manager.store.list_cached_volumes()
    by_book: dict[str, list[int]] = {}
    for r in rows:
        if r.get("status") != "done":
            b_id = str(r["book_id"])
            if target_source:
                row_src = split_book_key(b_id)[0] if is_valid_book_key(b_id) else SOURCE_LINOVELIB
                if row_src != target_source:
                    continue
            by_book.setdefault(b_id, []).append(int(r["volume_index"]))
    queue = [(b_id, ",".join(str(v) for v in sorted(set(vols)))) for b_id, vols in by_book.items()]
    if not queue:
        raise HTTPException(status_code=400, detail="当前站点没有未完成的缓存卷")
    res = manager.start_download_queue(queue)
    return {**res, "books": len(queue)}


@app.delete("/api/cache/{book_id}/{volume_index}")
async def api_delete_cache(book_id: str, volume_index: int) -> dict[str, Any]:
    b_id = book_id.strip()
    if manager.is_volume_protected(b_id, volume_index):
        raise HTTPException(status_code=409, detail="该卷正在下载或等待队列中，请等待完成或取消后再删除")
    try:
        deleted = await asyncio.to_thread(manager.store.delete_volume_cache, b_id, volume_index)
        return {"ok": deleted}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _pick_folder_windows(initial_dir: str) -> str | None:
    """Open a topmost native Windows folder picker without flashing any console window."""
    safe_init = (initial_dir or "").replace("'", "''")
    ps_script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$owner = New-Object System.Windows.Forms.Form; "
        "$owner.TopMost = $true; "
        "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$dlg.Description = '选择 EPUB 下载目录'; "
        "$dlg.UseDescriptionForTitle = $true; "
        "$dlg.ShowNewFolderButton = $true; "
        f"if (Test-Path '{safe_init}') {{ $dlg.SelectedPath = '{safe_init}' }}; "
        "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }; "
        "$owner.Dispose()"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
        timeout=180,
    )
    chosen = (proc.stdout or "").strip()
    return chosen or None


@app.post("/api/browse-dir")
async def api_browse_dir() -> dict[str, Any]:
    if sys.platform != "win32":
        raise HTTPException(status_code=400, detail="当前系统不支持原生目录选择对话框，请手动输入路径")
    chosen = await asyncio.to_thread(_pick_folder_windows, manager.config.out_dir)
    return {"ok": bool(chosen), "path": chosen}


@app.post("/api/repack")
async def api_repack(req: RepackRequest) -> dict[str, Any]:
    b_id = req.book_id.strip()
    if not is_valid_book_key(b_id):
        raise HTTPException(status_code=400, detail="无效的书号")
    if manager.is_volume_downloading(b_id, req.volume_index):
        raise HTTPException(status_code=409, detail="该卷正在下载中，请等待本卷下载完成后再重打包")
    try:
        res = await asyncio.to_thread(
            build_volume_epub,
            manager.store,
            b_id,
            req.volume_index,
            Path(manager.config.out_dir),
            req.allow_incomplete,
            manager.config.text_convert,
        )
        if res.verified:
            chaps = manager.store.get_chapters(b_id, req.volume_index)
            all_chaps_done = bool(chaps) and all(
                c.status == "done" and bool(c.content_path) and Path(c.content_path).exists() for c in chaps
            )
            if not req.allow_incomplete or all_chaps_done:
                vol = manager.store.get_volume(b_id, req.volume_index)
                if vol:
                    manager.store.upsert_volume(
                        book_id=b_id,
                        volume_index=req.volume_index,
                        volume_name=vol["volume_name"],
                        status="done",
                        epub_path=str(res.epub_path),
                    )
                manager.bookshelf.mark_volume_downloaded(b_id, req.volume_index)
        return {
            "ok": True,
            "epub_path": str(res.epub_path),
            "chapter_count": res.chapter_count,
            "image_count": res.image_count,
            "verified": res.verified,
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


# --- Independent Bookshelf APIs ---
@app.get("/api/bookshelf")
async def api_bookshelf_list() -> list[dict[str, Any]]:
    return manager.bookshelf.list_books()


@app.post("/api/bookshelf/add")
async def api_bookshelf_add(req: BookshelfAddRequest) -> dict[str, Any]:
    try:
        return await manager.add_to_bookshelf(req.book_id.strip(), source=req.source)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/bookshelf/{book_id}")
async def api_bookshelf_remove(book_id: str) -> dict[str, Any]:
    try:
        return {"ok": manager.bookshelf.remove_book(book_id.strip())}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/bookshelf/cover/{book_id}")
async def api_bookshelf_cover(book_id: str):
    try:
        cp = manager.bookshelf.cover_path(book_id.strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not cp.exists():
        raise HTTPException(status_code=404, detail="No cover cached")
    return FileResponse(cp, media_type="image/jpeg")


@app.post("/api/bookshelf/check-updates")
async def api_bookshelf_check_updates(source: str | None = None) -> dict[str, Any]:
    try:
        return await manager.check_bookshelf_updates(source=source)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/bookshelf/open-dir/{book_id}")
async def api_bookshelf_open_dir(book_id: str) -> dict[str, Any]:
    b_id = book_id.strip()
    if not is_valid_book_key(b_id):
        raise HTTPException(status_code=400, detail="无效的书号")
    target_dir: Path | None = None

    # 1. Prefer the exact directory of an already-built EPUB recorded in cache
    for r in manager.store.list_cached_volumes():
        if str(r.get("book_id")) == b_id and r.get("epub_path"):
            parent = Path(str(r["epub_path"])).parent
            if parent.is_dir():
                target_dir = parent
                break

    # 2. Match download/<book_title>/ (including OpenCC-converted title variants)
    if target_dir is None:
        book_info = manager.bookshelf.get_book(b_id) or manager.store.get_book(b_id)
        title = (book_info.get("title") or "").strip() if book_info else ""
        if title:
            out_root = Path(manager.config.out_dir)
            candidates: list[str] = [title]
            for mode in (manager.config.text_convert, "t2s", "tw2sp", "s2t"):
                if mode and mode != "none":
                    try:
                        conv = _convert_text(title, _get_converter(mode))
                        if conv and conv not in candidates:
                            candidates.append(conv)
                    except Exception:
                        pass
            for cand in candidates:
                cand_dir = out_root / sanitize_filename(cand)
                if cand_dir.is_dir():
                    target_dir = cand_dir
                    break

    if target_dir is None:
        raise HTTPException(status_code=404, detail="该书尚未在下载目录生成文件夹，请先下载至少一卷")

    if sys.platform == "win32":
        os.startfile(str(target_dir))
    return {"ok": True, "path": str(target_dir)}


@app.post("/api/bookshelf/download-new")
async def api_bookshelf_download_new(req: BookshelfDownloadNewRequest) -> dict[str, Any]:
    books = manager.bookshelf.list_books()
    if req.book_id:
        books = [b for b in books if str(b["book_id"]) == req.book_id.strip()]
    elif req.source:
        target_source = normalize_source(req.source)
        books = [b for b in books if b.get("source", SOURCE_LINOVELIB) == target_source]
    queue: list[tuple[str, str]] = []
    for b in books:
        missing = b.get("missing_volumes") or []
        if missing:
            queue.append((str(b["book_id"]), ",".join(str(v) for v in missing)))
    if not queue:
        raise HTTPException(status_code=400, detail="当前站点没有需要下载的新卷")
    res = manager.start_download_queue(queue)
    return {**res, "books": len(queue)}
