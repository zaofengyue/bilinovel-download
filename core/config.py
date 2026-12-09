from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


def _app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


APP_ROOT = _app_root()

if getattr(sys, "frozen", False):
    # Portable data directory inside the extracted app folder
    BASE_DIR = APP_ROOT / "data"
    # Read-only bundled resource directory (_internal/ in PyInstaller --onedir)
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_ROOT))
else:
    BASE_DIR = APP_ROOT
    RESOURCE_DIR = APP_ROOT

DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"


def _resolve_portable_path(raw: str, default_rel: str) -> str:
    val = (raw or "").strip() or default_rel
    p = Path(val)
    if p.is_absolute():
        return str(p)
    return str((APP_ROOT / p).resolve())


@dataclass
class AppConfig:
    # Target BiliNovel domain (supports linovelib.com / bilinovel.com / bilinovel.net / tw.linovelib.com)
    site_origin: str = "https://www.linovelib.com"
    # Novel text OpenCC conversion during EPUB build: "none" | "t2s" | "tw2sp" | "s2t"
    text_convert: str = "none"
    out_dir: str = "download"
    cache_dir: str = "data/cache" if getattr(sys, "frozen", False) else "cache"
    user_data_dir: str = "data/browser_profile" if getattr(sys, "frozen", False) else "browser_profile"
    # Interval between chapter page loads (seconds)
    min_interval_sec: float = 1.0
    max_interval_sec: float = 2.0
    # Concurrent browser tabs for chapter scraping (recommended 2-3; too high may trigger CF 429)
    chapter_concurrency: int = 2
    # Image download concurrency (2 is safest for readpai.com to avoid HTTP 429)
    image_concurrency: int = 2
    # Network timeouts & retries
    page_timeout_ms: int = 30000
    image_timeout_sec: float = 20.0
    max_retries: int = 4
    # Browser channel: "msedge", "chrome", or "chromium" (bundled)
    browser_channel: str = "msedge"
    # Visible browser is strongly recommended so user can handle any human check
    headless: bool = False
    # Web server host/port
    web_host: str = "127.0.0.1"
    web_port: int = 8765

    def __post_init__(self) -> None:
        self.out_dir = _resolve_portable_path(self.out_dir, "download")
        self.cache_dir = _resolve_portable_path(
            self.cache_dir, "data/cache" if getattr(sys, "frozen", False) else "cache"
        )
        self.user_data_dir = _resolve_portable_path(
            self.user_data_dir, "data/browser_profile" if getattr(sys, "frozen", False) else "browser_profile"
        )

    def normalized_origin(self) -> str:
        origin = (self.site_origin or "https://www.linovelib.com").strip().rstrip("/")
        if not origin.startswith(("http://", "https://")):
            origin = "https://" + origin
        return origin

    def ensure_dirs(self) -> None:
        Path(self.out_dir).mkdir(parents=True, exist_ok=True)
        Path(self.cache_dir).mkdir(parents=True, exist_ok=True)
        Path(self.user_data_dir).mkdir(parents=True, exist_ok=True)

    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        cfg_path = path or DEFAULT_CONFIG_PATH
        if not cfg_path.exists():
            cfg = cls()
            cfg.save(cfg_path)
            return cfg
        try:
            raw: dict[str, Any] = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            cfg = cls()
            cfg.save(cfg_path)
            return cfg
        valid_fields = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in raw.items() if k in valid_fields}
        cfg = cls(**filtered)
        return cfg

    def save(self, path: Path | None = None) -> None:
        cfg_path = path or DEFAULT_CONFIG_PATH
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(self)
        # Keep default paths under APP_ROOT relative so the folder stays portable if moved
        for key in ("out_dir", "cache_dir", "user_data_dir"):
            try:
                rel = Path(payload[key]).resolve().relative_to(APP_ROOT.resolve())
                payload[key] = rel.as_posix()
            except ValueError:
                pass
        tmp = cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cfg_path)


def parse_volume_spec(spec: str, max_volume: int | None = None) -> list[int]:
    """Parse volume specification like '1', '1-3', '1,3,5', or '1-2,4' into sorted unique 1-based indices."""
    spec = spec.strip()
    if not spec:
        return []

    result: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            pieces = part.split("-")
            if len(pieces) != 2 or not pieces[0].strip().isdigit() or not pieces[1].strip().isdigit():
                raise ValueError(f"无效的卷号范围: {part}")
            start, end = int(pieces[0].strip()), int(pieces[1].strip())
            if start <= 0 or end < start:
                raise ValueError(f"卷号范围必须递增且大于 0: {part}")
            for v in range(start, end + 1):
                result.add(v)
        else:
            if not part.isdigit():
                raise ValueError(f"无效的卷号: {part}")
            v = int(part)
            if v <= 0:
                raise ValueError(f"卷号必须大于 0: {part}")
            result.add(v)

    ordered = sorted(result)
    if max_volume is not None:
        invalid = [v for v in ordered if v > max_volume]
        if invalid:
            raise ValueError(f"卷号超出本书总卷数 ({max_volume}): {invalid}")
    return ordered


def sanitize_filename(name: str) -> str:
    """Replace Windows-illegal filename characters safely."""
    illegal = r'<>:"/\|?*'
    cleaned = "".join("_" if ch in illegal or ord(ch) < 32 else ch for ch in name).strip(" .")
    return cleaned or "untitled"
