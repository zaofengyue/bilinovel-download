from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

from rich.console import Console
from rich.table import Table

# Allow running directly as `python cli.py` from novel_downloader/
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.bookshelf import BookshelfStore
from core.config import AppConfig, BASE_DIR, parse_volume_spec
from core.epub_builder import build_volume_epub
from core.scraper import BiliNovelScraper
from core.storage import StateStore

console = Console()


def _cli_log(level: str, msg: str) -> None:
    color = {"info": "cyan", "warning": "yellow", "error": "bold red"}.get(level, "white")
    console.print(f"[{color}][{level.upper()}][/{color}] {msg}")


async def _cli_pause_for_human(msg: str) -> None:
    console.print(f"\n[bold yellow]>>> {msg}[/bold yellow]")
    await asyncio.to_thread(input, "在浏览器中处理完成后，请按回车键继续...")


async def cmd_catalog(book_id: str, config: AppConfig) -> int:
    store = StateStore(config.cache_dir)
    scraper = BiliNovelScraper(config, store, on_log=_cli_log, on_pause_for_human=_cli_pause_for_human)
    try:
        cat = await scraper.fetch_catalog(book_id)
        console.print(f"\n[bold green]{cat.title}[/bold green]  作者: {cat.author}  文库: {cat.publisher or '-'}")
        if cat.tags:
            console.print(f"标签: {', '.join(cat.tags)}")
        table = Table(title="分卷目录")
        table.add_column("卷号", justify="right", style="cyan")
        table.add_column("卷名", style="white")
        table.add_column("章节数", justify="right", style="magenta")
        for v in cat.volumes:
            table.add_row(str(v.volume_index), v.volume_name, str(v.chapter_count))
        console.print(table)
        return 0
    finally:
        await scraper.close()


async def cmd_download(book_id: str, volume_spec: str, config: AppConfig) -> int:
    store = StateStore(config.cache_dir)
    scraper = BiliNovelScraper(config, store, on_log=_cli_log, on_pause_for_human=_cli_pause_for_human)
    try:
        cat = await scraper.fetch_catalog(book_id)
        volumes = parse_volume_spec(volume_spec, max_volume=len(cat.volumes))
        if not volumes:
            console.print("[red]未指定有效卷号。[/red]")
            return 1

        shelf = BookshelfStore(BASE_DIR)
        shelf.sync_catalog(cat)
        all_ok = True
        for vol_idx in volumes:
            try:
                report = await scraper.download_volume(book_id, vol_idx, catalog=cat)
            except Exception as exc:
                store.mark_incomplete(book_id, vol_idx)
                all_ok = False
                console.print(f"[red]第 {vol_idx} 卷失败: {exc}[/red]")
                continue
            console.print(
                f"\n[bold]第 {vol_idx} 卷《{report.volume_name}》结果:[/bold] "
                f"章节 {report.done_chapters}/{report.total_chapters} | "
                f"图片 {report.done_images}/{report.total_images}"
            )
            if report.warnings:
                console.print(f"[yellow]告警 ({len(report.warnings)} 条):[/yellow]")
                for w in report.warnings[:10]:
                    console.print(f"  - {w}")
            if report.exported:
                shelf.mark_volume_downloaded(book_id, vol_idx)
            if report.txt_result is not None:
                console.print(f"[bold green]已导出 TXT:[/bold green] {report.txt_result.txt_path}")
            if report.epub_result is not None:
                if report.only_dead_images_failed:
                    console.print(
                        f"[bold green]已跳过 {len(report.failed_images)} 张 404 死图并生成自检通过:[/bold green] "
                        f"{report.epub_result.epub_path}"
                    )
                else:
                    console.print(f"[bold green]已生成并通过自检:[/bold green] {report.epub_result.epub_path}")
            elif not report.exported:
                all_ok = False
                if report.failed_chapters:
                    console.print("[red]失败章节:[/red]")
                    for fc in report.failed_chapters:
                        console.print(f"  - [{fc['index']}] {fc['title']}: {fc['error']}")
                if report.failed_images:
                    console.print("[red]失败图片:[/red]")
                    for fi in report.failed_images:
                        console.print(f"  - [{fi['key']}] {fi['url']}: {fi['error']}")
                console.print("[yellow]提示: 重新运行相同命令即可断点续传，仅重试失败项。[/yellow]")

        return 0 if all_ok else 2
    finally:
        await scraper.close()


def cmd_repack(book_id: str, volume_index: int, allow_incomplete: bool, config: AppConfig) -> int:
    store = StateStore(config.cache_dir)
    res = build_volume_epub(
        store,
        book_id,
        volume_index,
        Path(config.out_dir),
        allow_incomplete=allow_incomplete,
        text_convert=config.text_convert,
    )
    if res.verified:
        chaps = store.get_chapters(book_id, volume_index)
        all_chaps_done = bool(chaps) and all(
            c.status == "done" and bool(c.content_path) and Path(c.content_path).exists() for c in chaps
        )
        if not allow_incomplete or all_chaps_done:
            vol = store.get_volume(book_id, volume_index)
            if vol:
                store.upsert_volume(
                    book_id=book_id,
                    volume_index=volume_index,
                    volume_name=vol["volume_name"],
                    status="done",
                    epub_path=str(res.epub_path),
                )
            BookshelfStore(BASE_DIR).mark_volume_downloaded(book_id, volume_index)
    console.print(
        f"[bold green]重打包成功并通过自检:[/bold green] {res.epub_path} "
        f"({res.chapter_count} 章, {res.image_count} 图)"
    )
    return 0


def cmd_status(config: AppConfig) -> int:
    store = StateStore(config.cache_dir)
    rows = store.list_cached_volumes()
    if not rows:
        console.print("暂无缓存记录。")
        return 0
    table = Table(title="本地缓存与下载状态")
    table.add_column("书号", style="cyan")
    table.add_column("书名")
    table.add_column("卷号", justify="right")
    table.add_column("卷名")
    table.add_column("章节", justify="right")
    table.add_column("图片", justify="right")
    table.add_column("状态")
    for r in rows:
        status_style = "green" if r["status"] == "done" else "yellow"
        table.add_row(
            str(r["book_id"]),
            str(r["book_title"] or "-"),
            str(r["volume_index"]),
            str(r["volume_name"]),
            f"{r['done_chapters']}/{r['total_chapters']}",
            f"{r['done_images']}/{r['total_images']}",
            f"[{status_style}]{r['status']}[/{status_style}]",
        )
    console.print(table)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bilinovel", description="哔哩轻小说高可靠 EPUB 下载器 (Playwright + 断点续传)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cat = sub.add_parser("catalog", help="查询书籍信息与分卷目录")
    p_cat.add_argument("book_id", help="哔哩轻小说书号，如 2704")

    p_dl = sub.add_parser("download", help="下载指定卷并生成 EPUB（自动断点续传/重试失败项）")
    p_dl.add_argument("book_id", help="书号，如 2704")
    p_dl.add_argument("volumes", help="卷号或范围，如 1 或 1-3 或 1,3,5")
    p_dl.add_argument("--out", dest="out_dir", help="自定义输出目录")
    p_dl.add_argument("--headless", action="store_true", help="无头模式（默认可见窗口以便手动处理验证）")

    p_repack = sub.add_parser("repack", help="仅从本地缓存重新打包 EPUB（不联网）")
    p_repack.add_argument("book_id", help="书号")
    p_repack.add_argument("volume_index", type=int, help="卷号 (从 1 开始)")
    p_repack.add_argument("--allow-incomplete", action="store_true", help="允许跳过未完成章节强制打包")

    sub.add_parser("status", help="查看本地缓存与下载完成状态")

    p_web = sub.add_parser("web", help="启动本地 Web 图形界面")
    p_web.add_argument("--host", default=None, help="监听地址，默认 127.0.0.1")
    p_web.add_argument("--port", type=int, default=None, help="监听端口，默认 8765")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    config = AppConfig.load()

    if args.command == "catalog":
        return asyncio.run(cmd_catalog(args.book_id, config))
    if args.command == "download":
        if args.out_dir:
            config.out_dir = args.out_dir
        if args.headless:
            config.headless = True
        return asyncio.run(cmd_download(args.book_id, args.volumes, config))
    if args.command == "repack":
        return cmd_repack(args.book_id, args.volume_index, args.allow_incomplete, config)
    if args.command == "status":
        return cmd_status(config)
    if args.command == "web":
        import uvicorn
        from web import app as web_app

        host = args.host or config.web_host
        port = args.port or config.web_port
        console.print(f"[bold green]启动本地 Web 界面:[/bold green] http://{host}:{port}")
        uvicorn.run(web_app, host=host, port=port, reload=False)
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
