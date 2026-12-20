from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from .config import is_valid_book_key, split_book_key
from .storage import atomic_write_bytes, atomic_write_text


def _validate_book_id(book_id: str) -> str:
    bid = str(book_id or "").strip()
    if not is_valid_book_key(bid):
        raise ValueError(f"无效的书号: {book_id!r}")
    return bid


class BookshelfStore:
    """
    Independent persistent bookshelf & update tracker stored in `data/bookshelf.json` + `data/covers/`.
    Completely decoupled from `data/cache/`: clearing cache never affects bookshelf entries or
    downloaded-volume tracking!
    """

    def __init__(self, base_dir: str | Path) -> None:
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.file_path = self.base_dir / "bookshelf.json"
        self.covers_dir = self.base_dir / "covers"
        self.covers_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _load_raw(self) -> dict[str, dict[str, Any]]:
        if not self.file_path.exists():
            return {}
        try:
            data = json.loads(self.file_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {}

    def _save_raw(self, data: dict[str, dict[str, Any]]) -> None:
        atomic_write_text(self.file_path, json.dumps(data, ensure_ascii=False, indent=2))

    def cover_path(self, book_id: str) -> Path:
        bid = _validate_book_id(book_id)
        return self.covers_dir / f"{bid}.jpg"

    def save_cover(self, book_id: str, img_bytes: bytes) -> Path:
        p = self.cover_path(book_id)
        atomic_write_bytes(p, img_bytes)
        return p

    def upsert_book(
        self,
        book_id: str,
        title: str,
        author: str,
        publisher: str,
        latest_volume_count: int,
        cover_url: str | None = None,
        initial_downloaded: list[int] | None = None,
    ) -> dict[str, Any]:
        book_id = _validate_book_id(book_id)
        with self._lock:
            data = self._load_raw()
            existing = data.get(book_id, {})
            prev_downloaded = set(int(v) for v in existing.get("downloaded_volumes", []))
            if initial_downloaded:
                prev_downloaded.update(int(v) for v in initial_downloaded)
            now = time.time()
            entry = {
                "book_id": book_id,
                "title": title,
                "author": author,
                "publisher": publisher,
                "cover_url": cover_url or existing.get("cover_url"),
                "latest_volume_count": max(int(latest_volume_count), 0),
                "downloaded_volumes": sorted(prev_downloaded),
                "added_at": existing.get("added_at", now),
                "checked_at": now,
            }
            data[book_id] = entry
            self._save_raw(data)
            return self._decorate(entry)

    def mark_volume_downloaded(self, book_id: str, volume_index: int) -> None:
        """Record a completed volume on the bookshelf if the book is tracked."""
        book_id = _validate_book_id(book_id)
        with self._lock:
            data = self._load_raw()
            if book_id not in data:
                return
            entry = data[book_id]
            vols = set(int(v) for v in entry.get("downloaded_volumes", []))
            vols.add(int(volume_index))
            entry["downloaded_volumes"] = sorted(vols)
            if int(volume_index) > int(entry.get("latest_volume_count", 0)):
                entry["latest_volume_count"] = int(volume_index)
            self._save_raw(data)

    def remove_book(self, book_id: str) -> bool:
        book_id = _validate_book_id(book_id)
        with self._lock:
            data = self._load_raw()
            if book_id not in data:
                return False
            del data[book_id]
            self._save_raw(data)
            cp = self.cover_path(book_id)
            if cp.exists():
                try:
                    cp.unlink()
                except OSError:
                    pass
            return True

    def list_books(self) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load_raw()
            items = [self._decorate(v) for v in data.values()]
            # Sort books with new updates first, then by added_at descending
            items.sort(key=lambda x: (x["new_count"] > 0, x.get("added_at", 0)), reverse=True)
            return items

    def get_book(self, book_id: str) -> dict[str, Any] | None:
        book_id = _validate_book_id(book_id)
        with self._lock:
            data = self._load_raw()
            if book_id not in data:
                return None
            return self._decorate(data[book_id])

    def _decorate(self, entry: dict[str, Any]) -> dict[str, Any]:
        book_id = entry["book_id"]
        total = int(entry.get("latest_volume_count", 0))
        done_set = {int(v) for v in entry.get("downloaded_volumes", []) if int(v) > 0}
        missing = [v for v in range(1, total + 1) if v not in done_set]
        done_in_range = sum(1 for v in range(1, total + 1) if v in done_set)
        source, raw_book_id = split_book_key(book_id)
        return {
            **entry,
            "source": source,
            "raw_book_id": raw_book_id,
            "has_cover": self.cover_path(book_id).exists(),
            "downloaded_count": done_in_range,
            "missing_volumes": missing,
            "new_count": len(missing),
        }
