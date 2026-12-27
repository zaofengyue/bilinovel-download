"""Shared volume cache and export rules for both sources."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import AppConfig
from .epub_builder import EpubBuildResult, build_volume_epub
from .storage import ChapterRecord, StateStore
from .txt_exporter import TxtBuildResult, build_volume_txt


def _is_permanent_image_not_found_error(err: str) -> bool:
    text = err or ""
    return text.startswith("源站图片不存在") or bool(re.fullmatch(r"HTTP (404|410)", text, re.I))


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
    def exported(self) -> bool:
        return self.epub_result is not None or self.txt_result is not None

    @property
    def is_complete(self) -> bool:
        if self.total_chapters <= 0:
            return False
        if self.skip_images:
            return not self.failed_chapters and self.done_chapters == self.total_chapters
        return not self.failed_chapters and not self.failed_images and self.done_chapters == self.total_chapters

    @property
    def only_dead_images_failed(self) -> bool:
        if not self.total_chapters or self.skip_images or self.failed_chapters or self.done_chapters != self.total_chapters or not self.failed_images:
            return False
        return all(_is_permanent_image_not_found_error(img.get("error", "")) for img in self.failed_images)


def prepare_chapters(
    store: StateStore, book_id: str, index: int, chapters: list[tuple[str, str]],
    color_title: str, skip_images: bool,
) -> list[ChapterRecord]:
    if not chapters:
        raise ValueError("本卷未解析到章节，请刷新目录")
    if not skip_images and store.is_volume_txt_only(book_id, index):
        store.reset_volume_chapters(book_id, index)
    store.sync_chapters(book_id, index, chapters, color_title)
    records = store.get_chapters(book_id, index)
    for rec in records:
        if rec.status == "done" and not rec.usable(color_title):
            rec.status = "pending"
            store.mark_chapter_failed(book_id, index, rec.chapter_index, "缓存文件缺失或内容异常")
    # Reading a complete illustrated cache as TXT does not downgrade it.
    if skip_images and any(r.status != "done" for r in records):
        store.set_volume_txt_only(book_id, index, True)
    return records


async def finish_volume(
    store: StateStore, config: AppConfig, book_id: str, title: str, index: int, volume_name: str,
    warnings: list[str], fmt: str, cancel: asyncio.Event | None,
    log: Callable[[str, str], None], progress: Callable[[dict], None],
) -> VolumeDownloadReport:
    chapters = store.get_chapters(book_id, index)
    images = [] if fmt == "txt" else store.get_images(book_id, index)
    failed_chapters = [
        {"index": str(c.chapter_index + 1), "title": c.title, "error": c.error or "未完成"}
        for c in chapters if c.status != "done"
    ]
    failed_images = [
        {"key": i.image_key, "url": i.url, "error": i.error or "未完成"}
        for i in images if i.status != "done"
    ]
    result = VolumeDownloadReport(
        book_id=book_id, book_title=title, volume_index=index, volume_name=volume_name,
        total_chapters=len(chapters), done_chapters=len(chapters) - len(failed_chapters),
        failed_chapters=failed_chapters, total_images=len(images),
        done_images=len(images) - len(failed_images), failed_images=failed_images,
        warnings=warnings, skip_images=fmt == "txt",
    )
    if (cancel and cancel.is_set()) or not (result.is_complete or result.only_dead_images_failed):
        store.mark_incomplete(book_id, index)
        log("warning", "本卷未导出，已保留缓存，可继续下载。")
        return result

    def stage(message: str) -> None:
        progress({"stage": "packing", "book_id": book_id, "volume_index": index,
                  "current": 1, "total": 1, "message": message})
        log("info", message)

    output = Path(config.out_dir)
    conversion = config.text_convert
    try:
        if fmt in ("epub", "both"):
            if result.only_dead_images_failed:
                msg = f"已跳过 {len(failed_images)} 张源站 404/410 失效插图"
                warnings.append(msg)
                log("warning", msg)
            stage("正在构建并自检 EPUB...")
            result.epub_result = await asyncio.to_thread(
                build_volume_epub, store, book_id, index, output,
                text_convert=conversion, skipped_image_keys={img["key"] for img in failed_images},
            )
            log("info", f"EPUB 生成并通过自检: {result.epub_result.epub_path}")
        if fmt in ("txt", "both"):
            stage("正在导出 UTF-8 TXT...")
            result.txt_result = await asyncio.to_thread(
                build_volume_txt, store, book_id, index, output, text_convert=conversion,
            )
            log("info", f"TXT 导出完成: {result.txt_result.txt_path}")
        store.upsert_volume(book_id, index, volume_name, status="done",
                            epub_path=str(result.epub_result.epub_path) if result.epub_result else None)
    except (Exception, asyncio.CancelledError):
        store.mark_incomplete(book_id, index)
        raise
    return result
