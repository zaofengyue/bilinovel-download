from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.config import AppConfig, RESOURCE_DIR, parse_volume_spec
from core.epub_builder import build_volume_epub
from core.scraper import BiliNovelScraper
from core.storage import StateStore

STATIC_DIR = RESOURCE_DIR / "static"


class TaskManager:
    """Single-worker async task manager with live logs, progress, cancel, and human-check pause/resume."""

    def __init__(self) -> None:
        self.config = AppConfig.load()
        self.config.ensure_dirs()
        self.store = StateStore(self.config.cache_dir)

        self.running: bool = False
        self.paused: bool = False
        self.current_task: asyncio.Task | None = None
        self.cancel_event = asyncio.Event()
        self.pause_event = asyncio.Event()
        self.pause_event.set()  # set = running, cleared = paused
        self.human_resume_event = asyncio.Event()
        self.paused_message: str | None = None

        self.progress: dict[str, Any] = {}
        self.logs: deque[dict[str, Any]] = deque(maxlen=300)
        self.reports: list[dict[str, Any]] = []
        self._scraper_lock = asyncio.Lock()

    def add_log(self, level: str, message: str) -> None:
        self.logs.append({"ts": time.strftime("%H:%M:%S"), "level": level, "message": message})

    def update_progress(self, payload: dict[str, Any]) -> None:
        self.progress = payload

    async def pause_for_human(self, message: str) -> None:
        self.paused_message = message
        self.human_resume_event.clear()
        await self.human_resume_event.wait()
        self.paused_message = None

    def resume_human(self) -> bool:
        if self.paused_message is None:
            return False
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
        self.add_log("warning", "收到取消请求，将在当前步骤结束后停止（已下内容保存在缓存中，不会打包残缺书）...")
        return True

    async def query_catalog(self, book_id: str) -> dict[str, Any]:
        if self.running:
            raise HTTPException(status_code=409, detail="当前有下载任务正在运行，请等待完成或取消后再查询目录")
        async with self._scraper_lock:
            scraper = BiliNovelScraper(
                self.config,
                self.store,
                on_log=self.add_log,
                on_pause_for_human=self.pause_for_human,
            )
            try:
                cat = await scraper.fetch_catalog(book_id)
                return {
                    "book_id": cat.book_id,
                    "title": cat.title,
                    "author": cat.author,
                    "publisher": cat.publisher,
                    "brief": cat.brief,
                    "tags": cat.tags,
                    "cover_url": cat.cover_url,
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

    def start_download(self, book_id: str, volume_spec: str) -> None:
        if self.running:
            raise HTTPException(status_code=409, detail="已有下载任务正在运行")

        # Validate syntax up front
        volumes = parse_volume_spec(volume_spec)
        if not volumes:
            raise HTTPException(status_code=400, detail="请至少指定一个有效卷号，如 1 或 1-3")

        self.running = True
        self.paused = False
        self.cancel_event.clear()
        self.pause_event.set()
        self.paused_message = None
        self.reports = []
        self.progress = {"stage": "init", "current": 0, "total": len(volumes), "message": "准备启动..."}
        self.logs.clear()
        self.add_log("info", f"创建下载任务: 书号 {book_id}, 卷号 {volume_spec}")

        async def _runner() -> None:
            async with self._scraper_lock:
                scraper = BiliNovelScraper(
                    self.config,
                    self.store,
                    on_log=self.add_log,
                    on_progress=self.update_progress,
                    on_pause_for_human=self.pause_for_human,
                )
                try:
                    cat = await scraper.fetch_catalog(book_id)
                    valid_vols = parse_volume_spec(volume_spec, max_volume=len(cat.volumes))
                    for vol_idx in valid_vols:
                        if self.cancel_event.is_set():
                            break
                        rep = await scraper.download_volume(
                            book_id=book_id,
                            volume_index=vol_idx,
                            catalog=cat,
                            cancel_event=self.cancel_event,
                            pause_event=self.pause_event,
                        )
                        self.reports.append(
                            {
                                "book_id": rep.book_id,
                                "book_title": rep.book_title,
                                "volume_index": rep.volume_index,
                                "volume_name": rep.volume_name,
                                "is_complete": rep.is_complete,
                                "done_chapters": rep.done_chapters,
                                "total_chapters": rep.total_chapters,
                                "failed_chapters": rep.failed_chapters,
                                "done_images": rep.done_images,
                                "total_images": rep.total_images,
                                "failed_images": rep.failed_images,
                                "warnings": rep.warnings,
                                "epub_path": str(rep.epub_result.epub_path) if rep.epub_result else None,
                            }
                        )
                    self.add_log("info", "队列任务已结束。")
                except Exception as e:
                    self.add_log("error", f"任务异常终止: {e}")
                finally:
                    await scraper.close()
                    self.running = False
                    self.paused = False
                    self.pause_event.set()
                    self.paused_message = None

        self.current_task = asyncio.create_task(_runner())

    def get_state(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "paused": self.paused,
            "paused_message": self.paused_message,
            "progress": self.progress,
            "logs": list(self.logs),
            "reports": self.reports,
        }


manager = TaskManager()
app = FastAPI(title="哔哩轻小说高可靠 EPUB 下载器")


class DownloadRequest(BaseModel):
    book_id: str
    volumes: str


class RepackRequest(BaseModel):
    book_id: str
    volume_index: int
    allow_incomplete: bool = False


class ConfigUpdate(BaseModel):
    site_origin: str | None = None
    out_dir: str | None = None
    min_interval_sec: float | None = None
    max_interval_sec: float | None = None
    chapter_concurrency: int | None = None
    image_concurrency: int | None = None
    max_retries: int | None = None
    browser_channel: str | None = None
    headless: bool | None = None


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
    manager.config.ensure_dirs()
    manager.config.save()
    return asdict(manager.config)


@app.get("/api/catalog/{book_id}")
async def api_catalog(book_id: str) -> dict[str, Any]:
    try:
        return await manager.query_catalog(book_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/tasks/download")
async def api_start_download(req: DownloadRequest) -> dict[str, Any]:
    try:
        manager.start_download(req.book_id.strip(), req.volumes.strip())
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/tasks/pause")
async def api_pause() -> dict[str, Any]:
    return {"ok": manager.pause()}


@app.post("/api/tasks/resume")
async def api_resume() -> dict[str, Any]:
    return {"ok": manager.resume()}


@app.post("/api/tasks/cancel")
async def api_cancel() -> dict[str, Any]:
    return {"ok": manager.cancel()}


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
    return manager.store.list_cached_volumes()


@app.delete("/api/cache")
async def api_clear_all_cache() -> dict[str, Any]:
    if manager.running:
        raise HTTPException(status_code=409, detail="当前有下载任务正在运行，请先取消或等待完成后再清空缓存")
    deleted = manager.store.clear_all_cache()
    return {"ok": True, "deleted": deleted}


@app.delete("/api/cache/{book_id}/{volume_index}")
async def api_delete_cache(book_id: str, volume_index: int) -> dict[str, Any]:
    if manager.running:
        raise HTTPException(status_code=409, detail="当前有下载任务正在运行，请暂停/取消或等待完成后再删除缓存")
    deleted = manager.store.delete_volume_cache(book_id.strip(), volume_index)
    return {"ok": deleted}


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
    try:
        res = build_volume_epub(
            manager.store,
            req.book_id,
            req.volume_index,
            Path(manager.config.out_dir),
            allow_incomplete=req.allow_incomplete,
        )
        return {
            "ok": True,
            "epub_path": str(res.epub_path),
            "chapter_count": res.chapter_count,
            "image_count": res.image_count,
            "verified": res.verified,
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
