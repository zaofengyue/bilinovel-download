from __future__ import annotations

import sys
import threading
import time
import webbrowser
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

if __package__ in (None, "") and not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import cli
from core.config import AppConfig


def _open_browser_later(url: str, delay: float = 1.2) -> None:
    def _worker() -> None:
        time.sleep(delay)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def main() -> int:
    # If CLI arguments are supplied (e.g. `bilinovel-downloader.exe download 2704 1`), run CLI mode.
    if len(sys.argv) > 1:
        return cli.main()

    # Double-click default mode: start local Web UI and open browser automatically.
    import uvicorn
    from web import app as web_app

    cfg = AppConfig.load()
    cfg.ensure_dirs()
    url = f"http://{cfg.web_host}:{cfg.web_port}"
    print("==============================================")
    print("  哔哩轻小说高可靠 EPUB 下载器")
    print(f"  本地界面地址: {url}")
    print("  关闭此窗口即可退出程序")
    print("==============================================")
    _open_browser_later(url)
    uvicorn.run(web_app, host=cfg.web_host, port=cfg.web_port, reload=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
