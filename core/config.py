from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SOURCE_LINOVELIB = "linovelib"
SOURCE_WENKU8 = "wenku8"
VALID_SOURCES = (SOURCE_LINOVELIB, SOURCE_WENKU8)
VALID_EXPORT_FORMATS = ("epub", "txt", "both")
_BOOK_KEY_RE = re.compile(r"^(?:w_)?\d+$")


def normalize_source(source: str | None) -> str:
    s = (source or SOURCE_LINOVELIB).strip().lower()
    if s in VALID_SOURCES:
        return s
    return SOURCE_LINOVELIB


def is_valid_book_key(book_key: str | None) -> bool:
    return bool(_BOOK_KEY_RE.match(str(book_key or "").strip()))


def make_book_key(source: str | None, raw_id: str) -> str:
    """Build internal unique book key: linovelib stays numeric ('2704'), wenku8 uses 'w_2704'."""
    rid = str(raw_id or "").strip()
    if rid.startswith("w_") and rid[2:].isdigit():
        return rid
    if not rid.isdigit():
        raise ValueError(f"书号必须为纯数字，收到: {raw_id!r}")
    if normalize_source(source) == SOURCE_WENKU8:
        return f"w_{rid}"
    return rid


def split_book_key(book_key: str) -> tuple[str, str]:
    """Split internal book key into (source, raw_numeric_id)."""
    key = str(book_key or "").strip()
    if not is_valid_book_key(key):
        raise ValueError(f"无效的书号: {book_key!r}")
    if key.startswith("w_"):
        return SOURCE_WENKU8, key[2:]
    return SOURCE_LINOVELIB, key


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
    # Target Wenku8 domain (supports www.wenku8.net / www.wenku8.com / custom)
    wenku8_origin: str = "https://www.wenku8.net"
    # Default export format: "epub" | "txt" | "both"
    export_format: str = "epub"
    # Novel text OpenCC conversion during EPUB/TXT build: "none" | "t2s" | "tw2sp" | "s2t"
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

    def normalized_wenku8_origin(self) -> str:
        origin = (self.wenku8_origin or "https://www.wenku8.net").strip().rstrip("/")
        if not origin.startswith(("http://", "https://")):
            origin = "https://" + origin
        return origin

    def normalized_export_format(self) -> str:
        fmt = (self.export_format or "epub").strip().lower()
        return fmt if fmt in VALID_EXPORT_FORMATS else "epub"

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
            if not isinstance(raw, dict):
                raise ValueError("配置文件应为 JSON 对象")
        except (ValueError, UnicodeError):
            backup = cfg_path.with_name(f"{cfg_path.name}.{time.time_ns()}.bak")
            cfg_path.rename(backup)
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
            if max_volume is not None and end > max_volume:
                raise ValueError(f"卷号超出本书总卷数 ({max_volume}): {end}")
            if end - start >= 10000:
                raise ValueError("单次卷号范围不能超过 10000 卷")
            result.update(range(start, end + 1))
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
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", cleaned.split(".")[0].rstrip()):
        cleaned = "_" + cleaned
    return cleaned or "untitled"


def export_path(out_dir: Path, title: str, volume: str, book_key: str, index: int, extension: str) -> Path:
    """Preserve existing book folders and disambiguate files across sources and volumes."""
    if not is_valid_book_key(book_key):
        raise ValueError("无效的书号")
    folder = out_dir / sanitize_filename(title[:80])
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"[{book_key}-{index:03d}] {sanitize_filename((title + '-' + volume)[:110])}"
    return folder / f"{filename}.{extension}"
