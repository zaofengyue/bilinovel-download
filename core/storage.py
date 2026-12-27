from __future__ import annotations

import html as html_lib
import json
import os
import re
import shutil
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write bytes atomically via temporary file + os.replace to prevent partial/corrupted files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    atomic_write_bytes(path, text.encode(encoding))


@dataclass
class ChapterRecord:
    book_id: str
    volume_index: int
    chapter_index: int
    title: str
    url: str
    status: str  # pending | done | failed
    content_path: str | None
    page_count: int
    warnings: list[str]
    error: str | None

    def usable(self, color_title: str | None) -> bool:
        if self.status != "done" or not self.content_path:
            return False
        try:
            html = Path(self.content_path).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return False
        if self.title != color_title and any("正文与图片均为空" in warning for warning in self.warnings):
            return False
        # A cover-only page can be empty after the cover has been extracted.
        if color_title and self.title == color_title:
            return True
        text = html_lib.unescape(re.sub(r"<[^>]+>", "", html)).strip()
        return bool(text or "{{IMG:" in html)


@dataclass
class ImageRecord:
    book_id: str
    volume_index: int
    image_key: str  # e.g. '00', '01'
    url: str
    status: str  # pending | done | failed
    local_path: str | None
    mime_type: str | None
    width: int | None
    height: int | None
    error: str | None

    def usable(self) -> bool:
        if self.status != "done" or not self.local_path:
            return False
        try:
            stat = Path(self.local_path).stat()
            return stat.st_size > 0 and _check_image(self.local_path, stat.st_size, stat.st_mtime_ns)
        except (OSError, ValueError):
            return False


@lru_cache(maxsize=512)
def _check_image(path: str, size: int, modified: int) -> bool:
    # Key the cache on file metadata so a resume followed by packaging decodes only once.
    from PIL import Image
    try:
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            image.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False
    return True


class StateStore:
    """SQLite-backed state machine and local cache directory manager for resumable downloads."""

    def __init__(self, cache_dir: str | Path) -> None:
        self.cache_dir = Path(cache_dir).resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.cache_dir / "state.db"
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS books (
                    book_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL,
                    publisher TEXT NOT NULL,
                    brief TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    cover_url TEXT,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS volumes (
                    book_id TEXT NOT NULL,
                    volume_index INTEGER NOT NULL,
                    volume_name TEXT NOT NULL,
                    color_chapter_title TEXT,
                    epub_path TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (book_id, volume_index)
                );

                CREATE TABLE IF NOT EXISTS chapters (
                    book_id TEXT NOT NULL,
                    volume_index INTEGER NOT NULL,
                    chapter_index INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    content_path TEXT,
                    page_count INTEGER NOT NULL DEFAULT 0,
                    warnings_json TEXT NOT NULL DEFAULT '[]',
                    error TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (book_id, volume_index, chapter_index)
                );

                CREATE TABLE IF NOT EXISTS images (
                    book_id TEXT NOT NULL,
                    volume_index INTEGER NOT NULL,
                    image_key TEXT NOT NULL,
                    url TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    local_path TEXT,
                    mime_type TEXT,
                    width INTEGER,
                    height INTEGER,
                    error TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (book_id, volume_index, image_key)
                );
                CREATE INDEX IF NOT EXISTS images_url ON images(book_id, volume_index, url);
                """
            )

    def _relative_path(self, value: str) -> str:
        path = Path(value).resolve()
        return path.relative_to(self.cache_dir).as_posix() if path.is_relative_to(self.cache_dir) else str(path)

    def _cache_path(self, row: sqlite3.Row, field: str, folder: str) -> str | None:
        value = row[field]
        if not value:
            return None
        path = Path(value)
        # Rebase old absolute paths only when they match this volume's layout.
        parent = Path(f"book_{row['book_id']}") / f"vol_{row['volume_index']:03d}" / folder
        if path.parent.parts[-3:] == parent.parts:
            return str(self.cache_dir / parent / path.name)
        return str(path) if path.is_absolute() else None

    def volume_dir(self, book_id: str, volume_index: int) -> Path:
        p = self.cache_dir / f"book_{book_id}" / f"vol_{volume_index:03d}"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def chapters_dir(self, book_id: str, volume_index: int) -> Path:
        p = self.volume_dir(book_id, volume_index) / "chapters"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def images_dir(self, book_id: str, volume_index: int) -> Path:
        p = self.volume_dir(book_id, volume_index) / "images"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def set_volume_txt_only(self, book_id: str, volume_index: int, is_txt_only: bool) -> None:
        marker = self.volume_dir(book_id, volume_index) / ".txt_only"
        if is_txt_only:
            marker.write_text("1", encoding="utf-8")
        elif marker.exists():
            try:
                marker.unlink()
            except OSError:
                pass

    def is_volume_txt_only(self, book_id: str, volume_index: int) -> bool:
        marker = self.cache_dir / f"book_{book_id}" / f"vol_{volume_index:03d}" / ".txt_only"
        return marker.exists()

    def reset_volume_chapters(self, book_id: str, volume_index: int) -> None:
        """Clear cached chapter HTMLs & DB rows (e.g. upgrading a TXT-only cache to EPUB with images)."""
        cdir = self.cache_dir / f"book_{book_id}" / f"vol_{volume_index:03d}" / "chapters"
        if cdir.exists():
            shutil.rmtree(cdir, ignore_errors=True)
        with self._connect() as conn:
            conn.execute("DELETE FROM chapters WHERE book_id=? AND volume_index=?", (book_id, volume_index))
        self.set_volume_txt_only(book_id, volume_index, False)

    # --- Book CRUD ---
    def upsert_book(
        self,
        book_id: str,
        title: str,
        author: str,
        publisher: str,
        brief: str,
        tags: list[str],
        cover_url: str | None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO books (book_id, title, author, publisher, brief, tags_json, cover_url, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(book_id) DO UPDATE SET
                    title=excluded.title,
                    author=excluded.author,
                    publisher=excluded.publisher,
                    brief=excluded.brief,
                    tags_json=excluded.tags_json,
                    cover_url=excluded.cover_url,
                    updated_at=excluded.updated_at
                """,
                (book_id, title, author, publisher, brief, json.dumps(tags, ensure_ascii=False), cover_url, time.time()),
            )

    def get_book(self, book_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM books WHERE book_id = ?", (book_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["tags"] = json.loads(d.pop("tags_json"))
            return d

    # --- Volume CRUD ---
    def upsert_volume(
        self,
        book_id: str,
        volume_index: int,
        volume_name: str,
        color_chapter_title: str | None = None,
        status: str | None = None,
        epub_path: str | None = None,
    ) -> None:
        now = time.time()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT status, color_chapter_title, epub_path FROM volumes WHERE book_id=? AND volume_index=?",
                (book_id, volume_index),
            ).fetchone()
            final_status = status if status is not None else (existing["status"] if existing else "pending")
            final_color = color_chapter_title if color_chapter_title is not None else (
                existing["color_chapter_title"] if existing else None
            )
            final_epub = epub_path if epub_path is not None else (existing["epub_path"] if existing else None)
            conn.execute(
                """
                INSERT INTO volumes (book_id, volume_index, volume_name, color_chapter_title, epub_path, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(book_id, volume_index) DO UPDATE SET
                    volume_name=excluded.volume_name,
                    color_chapter_title=excluded.color_chapter_title,
                    epub_path=excluded.epub_path,
                    status=excluded.status,
                    updated_at=excluded.updated_at
                """,
                (book_id, volume_index, volume_name, final_color, final_epub, final_status, now),
            )

    def get_volume(self, book_id: str, volume_index: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM volumes WHERE book_id=? AND volume_index=?",
                (book_id, volume_index),
            ).fetchone()
            return dict(row) if row else None

    def list_cached_volumes(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    v.book_id, v.volume_index, v.volume_name, v.status, v.epub_path, v.updated_at,
                    b.title AS book_title, b.author AS author,
                    (SELECT COUNT(*) FROM chapters c WHERE c.book_id=v.book_id AND c.volume_index=v.volume_index) AS total_chapters,
                    (SELECT COUNT(*) FROM chapters c WHERE c.book_id=v.book_id AND c.volume_index=v.volume_index AND c.status='done') AS done_chapters,
                    (SELECT COUNT(*) FROM chapters c WHERE c.book_id=v.book_id AND c.volume_index=v.volume_index AND c.status='failed') AS failed_chapters,
                    (SELECT COUNT(*) FROM images i WHERE i.book_id=v.book_id AND i.volume_index=v.volume_index) AS total_images,
                    (SELECT COUNT(*) FROM images i WHERE i.book_id=v.book_id AND i.volume_index=v.volume_index AND i.status='done') AS done_images,
                    (SELECT COUNT(*) FROM images i WHERE i.book_id=v.book_id AND i.volume_index=v.volume_index AND i.status='failed') AS failed_images
                FROM volumes v
                LEFT JOIN books b ON b.book_id = v.book_id
                ORDER BY v.updated_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Chapter CRUD ---
    _INSERT_CHAPTER = """
        INSERT INTO chapters (book_id, volume_index, chapter_index, title, url, status, updated_at)
        VALUES (?, ?, ?, ?, ?, 'pending', ?)
        ON CONFLICT(book_id, volume_index, chapter_index) DO UPDATE SET
            title=excluded.title, url=excluded.url, updated_at=excluded.updated_at,
            status='pending', content_path=NULL, page_count=0, warnings_json='[]', error=NULL
        WHERE chapters.url != excluded.url OR chapters.title != excluded.title
    """

    def ensure_chapter(self, book_id: str, volume_index: int, chapter_index: int, title: str, url: str) -> None:
        with self._connect() as conn:
            conn.execute(self._INSERT_CHAPTER, (book_id, volume_index, chapter_index, title, url, time.time()))

    def sync_chapters(
        self, book_id: str, volume_index: int, chapters: list[tuple[str, str]], color_title: str
    ) -> None:
        """Reconcile the snapshot atomically. Index-based filenames cannot be reused after a move."""
        if not chapters:
            raise ValueError("目录中本卷没有章节，请刷新目录后重试")
        key = (book_id, volume_index)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute(
                "SELECT * FROM chapters WHERE book_id=? AND volume_index=?", key
            ).fetchall()
            changed = any(
                r["chapter_index"] >= len(chapters)
                or chapters[r["chapter_index"]] != (r["title"], r["url"])
                for r in old
            )
            conn.execute(
                "DELETE FROM chapters WHERE book_id=? AND volume_index=? AND chapter_index>=?",
                (*key, len(chapters)),
            )
            now = time.time()
            conn.executemany(self._INSERT_CHAPTER, (
                (*key, i, title, url, now) for i, (title, url) in enumerate(chapters)
            ))
            if changed:
                # Homepage covers are independent of chapter HTML. A cover taken
                # from the color chapter is still invalidated with that chapter.
                keep = set()
                book = conn.execute("SELECT cover_url FROM books WHERE book_id=?", (book_id,)).fetchone()
                cover_url = book["cover_url"] if book else None
                homepage_keys = {"cover_fallback"} if color_title else {"000", "cover_fallback"}
                for row in conn.execute(
                    "SELECT * FROM chapters WHERE book_id=? AND volume_index=? AND status='done'", key
                ):
                    path = self._cache_path(row, "content_path", "chapters")
                    if path and Path(path).is_file():
                        html = Path(path).read_text(encoding="utf-8", errors="replace")
                        keep.update(re.findall(r"\{\{IMG:([A-Za-z0-9_-]+)\}\}", html))
                        if color_title and row["title"] == color_title:
                            keep.add("000")
                images = conn.execute("SELECT image_key, url FROM images WHERE book_id=? AND volume_index=?", key)
                obsolete = []
                for img in images:
                    image_key = img["image_key"]
                    if image_key in homepage_keys and (not cover_url or img["url"] == cover_url):
                        continue
                    if image_key not in keep:
                        obsolete.append((*key, image_key))
                conn.executemany("DELETE FROM images WHERE book_id=? AND volume_index=? AND image_key=?", obsolete)

    def mark_incomplete(self, book_id: str, volume_index: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE volumes SET status='incomplete', updated_at=? WHERE book_id=? AND volume_index=? AND status='downloading'",
                (time.time(), book_id, volume_index),
            )

    def mark_chapter_done(
        self,
        book_id: str,
        volume_index: int,
        chapter_index: int,
        content_path: str,
        page_count: int,
        warnings: list[str] | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE chapters
                SET status='done', content_path=?, page_count=?, warnings_json=?, error=NULL, updated_at=?
                WHERE book_id=? AND volume_index=? AND chapter_index=?
                """,
                (
                    self._relative_path(content_path),
                    page_count,
                    json.dumps(warnings or [], ensure_ascii=False),
                    time.time(),
                    book_id,
                    volume_index,
                    chapter_index,
                ),
            )

    def mark_chapter_failed(self, book_id: str, volume_index: int, chapter_index: int, error: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE chapters
                SET status='failed', error=?, updated_at=?
                WHERE book_id=? AND volume_index=? AND chapter_index=?
                """,
                (error, time.time(), book_id, volume_index, chapter_index),
            )

    def get_chapters(self, book_id: str, volume_index: int) -> list[ChapterRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM chapters
                WHERE book_id=? AND volume_index=?
                ORDER BY chapter_index ASC
                """,
                (book_id, volume_index),
            ).fetchall()
            return [
                ChapterRecord(
                    book_id=r["book_id"],
                    volume_index=r["volume_index"],
                    chapter_index=r["chapter_index"],
                    title=r["title"],
                    url=r["url"],
                    status=r["status"],
                    content_path=self._cache_path(r, "content_path", "chapters"),
                    page_count=r["page_count"],
                    warnings=json.loads(r["warnings_json"]),
                    error=r["error"],
                )
                for r in rows
            ]

    # --- Image CRUD ---
    def register_image(self, book_id: str, volume_index: int, url: str, preferred_key: str | None = None) -> str:
        """Idempotently register an image URL for a volume and return its stable key (e.g. '00', '01')."""
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT image_key FROM images WHERE book_id=? AND volume_index=? AND url=?",
                (book_id, volume_index, url),
            ).fetchone()
            if existing:
                return existing["image_key"]

            if preferred_key is not None:
                key = preferred_key
                conn.execute(
                    """
                    INSERT INTO images (book_id, volume_index, image_key, url, status, updated_at)
                    VALUES (?, ?, ?, ?, 'pending', ?)
                    ON CONFLICT(book_id, volume_index, image_key) DO UPDATE SET
                        url=excluded.url,
                        status='pending', local_path=NULL, mime_type=NULL, width=NULL, height=NULL, error=NULL,
                        updated_at=excluded.updated_at
                    """,
                    (book_id, volume_index, key, url, time.time()),
                )
                return key
            else:
                # Reserve '000' exclusively for the volume cover; auto-numbered body images start at '001'
                count_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM images WHERE book_id=? AND volume_index=?",
                    (book_id, volume_index),
                ).fetchone()
                idx = max(1, int(count_row["cnt"]))
                key = f"{idx:03d}"
                # Avoid collision if preferred_key was used earlier
                while conn.execute(
                    "SELECT 1 FROM images WHERE book_id=? AND volume_index=? AND image_key=?",
                    (book_id, volume_index, key),
                ).fetchone():
                    idx += 1
                    key = f"{idx:03d}"

                conn.execute(
                    """
                    INSERT INTO images (book_id, volume_index, image_key, url, status, updated_at)
                    VALUES (?, ?, ?, ?, 'pending', ?)
                    """,
                    (book_id, volume_index, key, url, time.time()),
                )
                return key

    def mark_image_done(
        self,
        book_id: str,
        volume_index: int,
        image_key: str,
        local_path: str,
        mime_type: str,
        width: int,
        height: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE images
                SET status='done', local_path=?, mime_type=?, width=?, height=?, error=NULL, updated_at=?
                WHERE book_id=? AND volume_index=? AND image_key=?
                """,
                (self._relative_path(local_path), mime_type, width, height, time.time(), book_id, volume_index, image_key),
            )

    def mark_image_failed(self, book_id: str, volume_index: int, image_key: str, error: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE images
                SET status='failed', error=?, updated_at=?
                WHERE book_id=? AND volume_index=? AND image_key=?
                """,
                (error, time.time(), book_id, volume_index, image_key),
            )

    def get_images(self, book_id: str, volume_index: int) -> list[ImageRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM images
                WHERE book_id=? AND volume_index=?
                ORDER BY image_key ASC
                """,
                (book_id, volume_index),
            ).fetchall()
            return [
                ImageRecord(
                    book_id=r["book_id"],
                    volume_index=r["volume_index"],
                    image_key=r["image_key"],
                    url=r["url"],
                    status=r["status"],
                    local_path=self._cache_path(r, "local_path", "images"),
                    mime_type=r["mime_type"],
                    width=r["width"],
                    height=r["height"],
                    error=r["error"],
                )
                for r in rows
            ]

    def delete_volume_cache(self, book_id: str, volume_index: int) -> bool:
        """Delete only the cached chapters/images and DB records for a volume (never touches generated EPUBs/TXTs)."""
        from .config import is_valid_book_key

        book_id = str(book_id or "").strip()
        if not is_valid_book_key(book_id):
            raise ValueError(f"无效的书号: {book_id!r}")
        vol_dir = self.cache_dir / f"book_{book_id}" / f"vol_{volume_index:03d}"
        if vol_dir.exists():
            shutil.rmtree(vol_dir, ignore_errors=True)
        book_dir = self.cache_dir / f"book_{book_id}"
        if book_dir.exists():
            try:
                if not any(book_dir.iterdir()):
                    book_dir.rmdir()
            except OSError:
                pass

        with self._connect() as conn:
            conn.execute("DELETE FROM chapters WHERE book_id=? AND volume_index=?", (book_id, volume_index))
            conn.execute("DELETE FROM images WHERE book_id=? AND volume_index=?", (book_id, volume_index))
            cur = conn.execute("DELETE FROM volumes WHERE book_id=? AND volume_index=?", (book_id, volume_index))
            remaining = conn.execute("SELECT COUNT(*) AS cnt FROM volumes WHERE book_id=?", (book_id,)).fetchone()
            if remaining and int(remaining["cnt"]) == 0:
                conn.execute("DELETE FROM books WHERE book_id=?", (book_id,))
            return cur.rowcount > 0

    def clear_all_cache(self) -> int:
        """Delete all cached book/volume directories and DB records (never touches generated EPUBs)."""
        for child in self.cache_dir.iterdir():
            if child.is_dir() and child.name.startswith("book_"):
                shutil.rmtree(child, ignore_errors=True)
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM volumes")
            deleted_vols = cur.rowcount
            conn.execute("DELETE FROM chapters")
            conn.execute("DELETE FROM images")
            conn.execute("DELETE FROM books")
            return deleted_vols
