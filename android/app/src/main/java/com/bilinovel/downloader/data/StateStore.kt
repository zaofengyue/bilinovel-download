package com.bilinovel.downloader.data

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import com.bilinovel.downloader.model.BookKey
import com.bilinovel.downloader.model.BookRecord
import com.bilinovel.downloader.model.CachedVolumeSummary
import com.bilinovel.downloader.model.ChapterRecord
import com.bilinovel.downloader.model.ImageRecord
import com.bilinovel.downloader.model.NovelSource
import com.bilinovel.downloader.model.VolumeRecord
import org.json.JSONArray
import java.io.File
import java.io.FileOutputStream
import java.util.UUID

object AtomicFiles {
    fun writeText(target: File, content: String) {
        writeBytes(target, content.toByteArray(Charsets.UTF_8))
    }

    fun writeBytes(target: File, bytes: ByteArray) {
        target.parentFile?.mkdirs()
        val tmp = File(target.parentFile, ".${target.name}.${UUID.randomUUID().toString().take(8)}.tmp")
        FileOutputStream(tmp).use { out ->
            out.write(bytes)
            out.flush()
            out.fd.sync()
        }
        if (target.exists()) target.delete()
        if (!tmp.renameTo(target)) {
            tmp.copyTo(target, overwrite = true)
            tmp.delete()
        }
    }
}

class StateStore(context: Context) :
    SQLiteOpenHelper(context, File(context.filesDir, "cache/state.db").absolutePath, null, 1) {

    val cacheRoot: File = File(context.filesDir, "cache").apply { mkdirs() }

    init {
        writableDatabase // ensure tables created
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS books (
                book_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                author TEXT,
                publisher TEXT,
                brief TEXT,
                tags_json TEXT,
                cover_url TEXT,
                updated_at INTEGER
            )
            """.trimIndent()
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS volumes (
                book_id TEXT NOT NULL,
                volume_index INTEGER NOT NULL,
                volume_name TEXT NOT NULL,
                color_chapter_title TEXT,
                status TEXT NOT NULL,
                txt_only INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                updated_at INTEGER,
                PRIMARY KEY (book_id, volume_index)
            )
            """.trimIndent()
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS chapters (
                book_id TEXT NOT NULL,
                volume_index INTEGER NOT NULL,
                chapter_index INTEGER NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                status TEXT NOT NULL,
                content_path TEXT,
                page_count INTEGER DEFAULT 0,
                warnings_json TEXT,
                error TEXT,
                PRIMARY KEY (book_id, volume_index, chapter_index)
            )
            """.trimIndent()
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS images (
                book_id TEXT NOT NULL,
                volume_index INTEGER NOT NULL,
                image_key TEXT NOT NULL,
                url TEXT NOT NULL,
                status TEXT NOT NULL,
                local_path TEXT,
                mime_type TEXT,
                width INTEGER DEFAULT 0,
                height INTEGER DEFAULT 0,
                error TEXT,
                PRIMARY KEY (book_id, volume_index, image_key),
                UNIQUE (book_id, volume_index, url)
            )
            """.trimIndent()
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        // Initial v1 schema
    }

    fun volumeDir(bookKey: String, volumeIndex: Int): File =
        File(cacheRoot, "${bookKey}/vol_${volumeIndex.toString().padStart(3, '0')}").apply { mkdirs() }

    fun chaptersDir(bookKey: String, volumeIndex: Int): File =
        File(volumeDir(bookKey, volumeIndex), "chapters").apply { mkdirs() }

    fun imagesDir(bookKey: String, volumeIndex: Int): File =
        File(volumeDir(bookKey, volumeIndex), "images").apply { mkdirs() }

    @Synchronized
    fun upsertBook(
        bookKey: String,
        title: String,
        author: String,
        publisher: String,
        brief: String,
        tags: List<String>,
        coverUrl: String?
    ) {
        val cv = ContentValues().apply {
            put("book_id", bookKey)
            put("title", title)
            put("author", author)
            put("publisher", publisher)
            put("brief", brief)
            put("tags_json", JSONArray(tags).toString())
            put("cover_url", coverUrl)
            put("updated_at", System.currentTimeMillis())
        }
        writableDatabase.insertWithOnConflict("books", null, cv, SQLiteDatabase.CONFLICT_REPLACE)
    }

    @Synchronized
    fun getBook(bookKey: String): BookRecord? {
        readableDatabase.rawQuery(
            "SELECT book_id, title, author, publisher, brief, tags_json, cover_url FROM books WHERE book_id = ?",
            arrayOf(bookKey)
        ).use { c ->
            if (!c.moveToFirst()) return null
            val tags = mutableListOf<String>()
            runCatching {
                val arr = JSONArray(c.getString(5) ?: "[]")
                for (i in 0 until arr.length()) tags.add(arr.getString(i))
            }
            return BookRecord(
                bookKey = c.getString(0),
                title = c.getString(1),
                author = c.getString(2) ?: "",
                publisher = c.getString(3) ?: "",
                brief = c.getString(4) ?: "",
                tags = tags,
                coverUrl = c.getString(6)
            )
        }
    }

    @Synchronized
    fun upsertVolume(
        bookKey: String,
        volumeIndex: Int,
        volumeName: String,
        colorChapterTitle: String,
        status: String,
        lastError: String? = null
    ) {
        val existingTxtOnly = getVolume(bookKey, volumeIndex)?.txtOnly ?: false
        val cv = ContentValues().apply {
            put("book_id", bookKey)
            put("volume_index", volumeIndex)
            put("volume_name", volumeName)
            put("color_chapter_title", colorChapterTitle)
            put("status", status)
            put("txt_only", if (existingTxtOnly) 1 else 0)
            put("last_error", lastError)
            put("updated_at", System.currentTimeMillis())
        }
        writableDatabase.insertWithOnConflict("volumes", null, cv, SQLiteDatabase.CONFLICT_REPLACE)
    }

    @Synchronized
    fun setVolumeStatus(bookKey: String, volumeIndex: Int, status: String, lastError: String? = null) {
        val cv = ContentValues().apply {
            put("status", status)
            put("last_error", lastError)
            put("updated_at", System.currentTimeMillis())
        }
        writableDatabase.update(
            "volumes", cv, "book_id = ? AND volume_index = ?",
            arrayOf(bookKey, volumeIndex.toString())
        )
    }

    @Synchronized
    fun setVolumeTxtOnly(bookKey: String, volumeIndex: Int, txtOnly: Boolean) {
        val cv = ContentValues().apply {
            put("txt_only", if (txtOnly) 1 else 0)
            put("updated_at", System.currentTimeMillis())
        }
        writableDatabase.update(
            "volumes", cv, "book_id = ? AND volume_index = ?",
            arrayOf(bookKey, volumeIndex.toString())
        )
    }

    @Synchronized
    fun isVolumeTxtOnly(bookKey: String, volumeIndex: Int): Boolean =
        getVolume(bookKey, volumeIndex)?.txtOnly ?: false

    @Synchronized
    fun getVolume(bookKey: String, volumeIndex: Int): VolumeRecord? {
        readableDatabase.rawQuery(
            "SELECT book_id, volume_index, volume_name, color_chapter_title, status, txt_only, last_error FROM volumes WHERE book_id = ? AND volume_index = ?",
            arrayOf(bookKey, volumeIndex.toString())
        ).use { c ->
            if (!c.moveToFirst()) return null
            return VolumeRecord(
                bookKey = c.getString(0),
                volumeIndex = c.getInt(1),
                volumeName = c.getString(2),
                colorChapterTitle = c.getString(3) ?: "",
                status = c.getString(4),
                txtOnly = c.getInt(5) != 0,
                lastError = c.getString(6)
            )
        }
    }

    @Synchronized
    fun ensureChapter(bookKey: String, volumeIndex: Int, chapterIndex: Int, title: String, url: String) {
        val cv = ContentValues().apply {
            put("book_id", bookKey)
            put("volume_index", volumeIndex)
            put("chapter_index", chapterIndex)
            put("title", title)
            put("url", url)
            put("status", "pending")
        }
        writableDatabase.insertWithOnConflict("chapters", null, cv, SQLiteDatabase.CONFLICT_IGNORE)
    }

    @Synchronized
    fun updateChapterUrl(bookKey: String, volumeIndex: Int, chapterIndex: Int, newUrl: String) {
        val cv = ContentValues().apply { put("url", newUrl) }
        writableDatabase.update(
            "chapters", cv, "book_id = ? AND volume_index = ? AND chapter_index = ?",
            arrayOf(bookKey, volumeIndex.toString(), chapterIndex.toString())
        )
    }

    @Synchronized
    fun markChapterDone(
        bookKey: String,
        volumeIndex: Int,
        chapterIndex: Int,
        contentPath: String,
        pageCount: Int,
        warnings: List<String> = emptyList()
    ) {
        val cv = ContentValues().apply {
            put("status", "done")
            put("content_path", contentPath)
            put("page_count", pageCount)
            put("warnings_json", JSONArray(warnings).toString())
            putNull("error")
        }
        writableDatabase.update(
            "chapters", cv, "book_id = ? AND volume_index = ? AND chapter_index = ?",
            arrayOf(bookKey, volumeIndex.toString(), chapterIndex.toString())
        )
    }

    @Synchronized
    fun markChapterFailed(bookKey: String, volumeIndex: Int, chapterIndex: Int, error: String) {
        val cv = ContentValues().apply {
            put("status", "failed")
            put("error", error)
        }
        writableDatabase.update(
            "chapters", cv, "book_id = ? AND volume_index = ? AND chapter_index = ?",
            arrayOf(bookKey, volumeIndex.toString(), chapterIndex.toString())
        )
    }

    @Synchronized
    fun resetVolumeChapters(bookKey: String, volumeIndex: Int) {
        chaptersDir(bookKey, volumeIndex).listFiles()?.forEach { it.delete() }
        val cv = ContentValues().apply {
            put("status", "pending")
            putNull("content_path")
            put("page_count", 0)
            putNull("error")
        }
        writableDatabase.update(
            "chapters", cv, "book_id = ? AND volume_index = ?",
            arrayOf(bookKey, volumeIndex.toString())
        )
        setVolumeTxtOnly(bookKey, volumeIndex, false)
    }

    @Synchronized
    fun getChapters(bookKey: String, volumeIndex: Int): List<ChapterRecord> {
        val out = mutableListOf<ChapterRecord>()
        readableDatabase.rawQuery(
            """
            SELECT book_id, volume_index, chapter_index, title, url, status, content_path, page_count, warnings_json, error
            FROM chapters WHERE book_id = ? AND volume_index = ? ORDER BY chapter_index ASC
            """.trimIndent(),
            arrayOf(bookKey, volumeIndex.toString())
        ).use { c ->
            while (c.moveToNext()) {
                val warns = mutableListOf<String>()
                runCatching {
                    val arr = JSONArray(c.getString(8) ?: "[]")
                    for (i in 0 until arr.length()) warns.add(arr.getString(i))
                }
                out.add(
                    ChapterRecord(
                        bookKey = c.getString(0),
                        volumeIndex = c.getInt(1),
                        chapterIndex = c.getInt(2),
                        title = c.getString(3),
                        url = c.getString(4),
                        status = c.getString(5),
                        contentPath = c.getString(6),
                        pageCount = c.getInt(7),
                        warnings = warns,
                        error = c.getString(9)
                    )
                )
            }
        }
        return out
    }

    @Synchronized
    fun registerImage(
        bookKey: String,
        volumeIndex: Int,
        url: String,
        preferredKey: String? = null
    ): String {
        readableDatabase.rawQuery(
            "SELECT image_key FROM images WHERE book_id = ? AND volume_index = ? AND url = ?",
            arrayOf(bookKey, volumeIndex.toString(), url)
        ).use { c ->
            if (c.moveToFirst()) return c.getString(0)
        }

        val existingKeys = mutableSetOf<String>()
        readableDatabase.rawQuery(
            "SELECT image_key FROM images WHERE book_id = ? AND volume_index = ?",
            arrayOf(bookKey, volumeIndex.toString())
        ).use { c ->
            while (c.moveToNext()) existingKeys.add(c.getString(0))
        }

        val key = if (!preferredKey.isNullOrBlank() && preferredKey !in existingKeys) {
            preferredKey
        } else {
            var n = 1
            while (n.toString().padStart(3, '0') in existingKeys) n++
            n.toString().padStart(3, '0')
        }

        val cv = ContentValues().apply {
            put("book_id", bookKey)
            put("volume_index", volumeIndex)
            put("image_key", key)
            put("url", url)
            put("status", "pending")
        }
        writableDatabase.insertWithOnConflict("images", null, cv, SQLiteDatabase.CONFLICT_IGNORE)
        return key
    }

    @Synchronized
    fun markImageDone(
        bookKey: String,
        volumeIndex: Int,
        imageKey: String,
        localPath: String,
        mimeType: String,
        width: Int,
        height: Int
    ) {
        val cv = ContentValues().apply {
            put("status", "done")
            put("local_path", localPath)
            put("mime_type", mimeType)
            put("width", width)
            put("height", height)
            putNull("error")
        }
        writableDatabase.update(
            "images", cv, "book_id = ? AND volume_index = ? AND image_key = ?",
            arrayOf(bookKey, volumeIndex.toString(), imageKey)
        )
    }

    @Synchronized
    fun markImageFailed(bookKey: String, volumeIndex: Int, imageKey: String, error: String) {
        val cv = ContentValues().apply {
            put("status", "failed")
            put("error", error)
        }
        writableDatabase.update(
            "images", cv, "book_id = ? AND volume_index = ? AND image_key = ?",
            arrayOf(bookKey, volumeIndex.toString(), imageKey)
        )
    }

    @Synchronized
    fun getImages(bookKey: String, volumeIndex: Int): List<ImageRecord> {
        val out = mutableListOf<ImageRecord>()
        readableDatabase.rawQuery(
            """
            SELECT book_id, volume_index, image_key, url, status, local_path, mime_type, width, height, error
            FROM images WHERE book_id = ? AND volume_index = ? ORDER BY image_key ASC
            """.trimIndent(),
            arrayOf(bookKey, volumeIndex.toString())
        ).use { c ->
            while (c.moveToNext()) {
                out.add(
                    ImageRecord(
                        bookKey = c.getString(0),
                        volumeIndex = c.getInt(1),
                        imageKey = c.getString(2),
                        url = c.getString(3),
                        status = c.getString(4),
                        localPath = c.getString(5),
                        mimeType = c.getString(6),
                        width = c.getInt(7),
                        height = c.getInt(8),
                        error = c.getString(9)
                    )
                )
            }
        }
        return out
    }

    @Synchronized
    fun listCachedVolumes(sourceFilter: NovelSource? = null): List<CachedVolumeSummary> {
        val out = mutableListOf<CachedVolumeSummary>()
        val sql = """
            SELECT v.book_id, b.title, v.volume_index, v.volume_name, v.status, v.txt_only, v.last_error,
                   (SELECT COUNT(*) FROM chapters c WHERE c.book_id = v.book_id AND c.volume_index = v.volume_index AND c.status = 'done'),
                   (SELECT COUNT(*) FROM chapters c WHERE c.book_id = v.book_id AND c.volume_index = v.volume_index),
                   (SELECT COUNT(*) FROM images i WHERE i.book_id = v.book_id AND i.volume_index = v.volume_index AND i.status = 'done'),
                   (SELECT COUNT(*) FROM images i WHERE i.book_id = v.book_id AND i.volume_index = v.volume_index)
            FROM volumes v
            LEFT JOIN books b ON b.book_id = v.book_id
            ORDER BY v.updated_at DESC
        """.trimIndent()
        readableDatabase.rawQuery(sql, null).use { c ->
            while (c.moveToNext()) {
                val bk = c.getString(0)
                if (!BookKey.isValid(bk)) continue
                val (src, rawId) = BookKey.split(bk)
                if (sourceFilter != null && src != sourceFilter) continue
                out.add(
                    CachedVolumeSummary(
                        bookKey = bk,
                        source = src,
                        rawBookId = rawId,
                        bookTitle = c.getString(1) ?: bk,
                        volumeIndex = c.getInt(2),
                        volumeName = c.getString(3),
                        status = c.getString(4),
                        txtOnly = c.getInt(5) != 0,
                        lastError = c.getString(6),
                        doneChapters = c.getInt(7),
                        totalChapters = c.getInt(8),
                        doneImages = c.getInt(9),
                        totalImages = c.getInt(10)
                    )
                )
            }
        }
        return out
    }

    @Synchronized
    fun deleteVolume(bookKey: String, volumeIndex: Int) {
        val db = writableDatabase
        db.delete("chapters", "book_id = ? AND volume_index = ?", arrayOf(bookKey, volumeIndex.toString()))
        db.delete("images", "book_id = ? AND volume_index = ?", arrayOf(bookKey, volumeIndex.toString()))
        db.delete("volumes", "book_id = ? AND volume_index = ?", arrayOf(bookKey, volumeIndex.toString()))
        db.rawQuery("SELECT COUNT(*) FROM volumes WHERE book_id = ?", arrayOf(bookKey)).use { c ->
            if (c.moveToFirst() && c.getInt(0) == 0) {
                db.delete("books", "book_id = ?", arrayOf(bookKey))
            }
        }
        volumeDir(bookKey, volumeIndex).deleteRecursively()
        val bookDir = File(cacheRoot, bookKey)
        if (bookDir.exists() && bookDir.listFiles().isNullOrEmpty()) bookDir.delete()
    }

    @Synchronized
    fun deleteCompleted(source: NovelSource, protected: Set<Pair<String, Int>>): Int {
        val toDelete = listCachedVolumes(source).filter {
            it.status == "done" && (it.bookKey to it.volumeIndex) !in protected
        }
        toDelete.forEach { deleteVolume(it.bookKey, it.volumeIndex) }
        return toDelete.size
    }

    @Synchronized
    fun clearAll(source: NovelSource, protected: Set<Pair<String, Int>>): Int {
        val toDelete = listCachedVolumes(source).filter { (it.bookKey to it.volumeIndex) !in protected }
        toDelete.forEach { deleteVolume(it.bookKey, it.volumeIndex) }
        return toDelete.size
    }
}
