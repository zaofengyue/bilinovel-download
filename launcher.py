from __future__ import annotations

import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

if __package__ in (None, "") and not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.config import AppConfig, BASE_DIR, RESOURCE_DIR


def _ensure_safe_stdio() -> None:
    """In PyInstaller --noconsole mode, sys.stdout/stderr are None; redirect to app.log safely."""
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    log_path = BASE_DIR / "app.log"
    if sys.stdout is None:
        sys.stdout = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
    if sys.stderr is None:
        sys.stderr = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(path))
    else:
        webbrowser.open(path.as_uri())


def _open_browser_later(url: str, delay: float = 1.2) -> None:
    def _worker() -> None:
        time.sleep(delay)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _run_smoke_test() -> int:
    """Verify all bundled modules and assets load properly (used by CI build check)."""
    import pystray  # noqa: F401
    import uvicorn  # noqa: F401
    from opencc import OpenCC
    from core.text_cleaner import RUBBISH_SECRET_MAP
    from web import app as _app  # noqa: F401

    assert (RESOURCE_DIR / "static" / "index.html").exists(), "Missing static/index.html"
    assert (RESOURCE_DIR / "static" / "logo.png").exists(), "Missing static/logo.png"
    assert len(RUBBISH_SECRET_MAP) > 100, "Missing rubbish_secret_map"
    assert OpenCC("t2s").convert("繁體測試") == "繁体测试", "OpenCC dictionary bundle broken"
    return 0


def _is_port_in_use(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError:
        return False


def _run_web_with_tray() -> int:
    import uvicorn
    from PIL import Image
    from web import app as web_app

    cfg = AppConfig.load()
    cfg.ensure_dirs()
    url = f"http://{cfg.web_host}:{cfg.web_port}"

    # Single-instance guard: if already running, just open the existing Web UI and exit cleanly
    if _is_port_in_use(cfg.web_host, cfg.web_port):
        webbrowser.open(url)
        return 0

    uv_config = uvicorn.Config(
        web_app,
        host=cfg.web_host,
        port=cfg.web_port,
        reload=False,
        log_config=None,
    )
    server = uvicorn.Server(uv_config)
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()
    _open_browser_later(url)

    try:
        import pystray

        logo_path = RESOURCE_DIR / "static" / "logo.png"
        icon_img = Image.open(logo_path) if logo_path.exists() else Image.new("RGB", (64, 64), (249, 115, 22))

        def on_open_web(icon, item) -> None:
            webbrowser.open(url)

        def on_open_downloads(icon, item) -> None:
            cur_cfg = AppConfig.load()
            _open_folder(Path(cur_cfg.out_dir))

        def on_open_data(icon, item) -> None:
            _open_folder(BASE_DIR)

        def on_quit(icon, item) -> None:
            try:
                from web import manager as task_manager

                task_manager.cancel()
            except Exception:
                pass
            server.should_exit = True
            icon.stop()

        menu = pystray.Menu(
            pystray.MenuItem("打开网页界面", on_open_web, default=True),
            pystray.MenuItem("打开下载目录", on_open_downloads),
            pystray.MenuItem("打开数据/缓存目录", on_open_data),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出程序", on_quit),
        )
        tray = pystray.Icon("bilinovel-downloader", icon_img, "哔哩轻小说 EPUB 下载器", menu)
        try:
            from web import manager as task_manager

            def _tray_notify(title: str, message: str) -> None:
                try:
                    tray.notify(message, title)
                except Exception:
                    pass

            task_manager.set_notify_callback(_tray_notify)
        except Exception:
            pass
        tray.run()
    except Exception:
        # Fallback if system tray is unavailable
        server_thread.join()

    server.should_exit = True
    server_thread.join(timeout=3.0)
    return 0


def main() -> int:
    _ensure_safe_stdio()

    if len(sys.argv) == 2 and sys.argv[1] == "--smoke-test":
        return _run_smoke_test()

    if len(sys.argv) > 1:
        import cli

        return cli.main()

    return _run_web_with_tray()


if __name__ == "__main__":
    raise SystemExit(main())
