package com.bilinovel.downloader.data

import android.content.Context
import com.bilinovel.downloader.model.BookKey
import com.bilinovel.downloader.model.BookshelfBook
import com.bilinovel.downloader.model.NovelSource
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

class BookshelfStore(context: Context) {
    private val file = File(context.filesDir, "bookshelf.json")
    private val _books = MutableStateFlow(loadAll())
    val books: StateFlow<List<BookshelfBook>> = _books.asStateFlow()

    @Synchronized
    private fun loadAll(): List<BookshelfBook> {
        if (!file.exists()) return emptyList()
        return runCatching {
            val arr = JSONArray(file.readText(Charsets.UTF_8))
            buildList {
                for (i in 0 until arr.length()) {
                    val obj = arr.getJSONObject(i)
                    val key = obj.optString("book_id")
                    if (!BookKey.isValid(key)) continue
                    val (src, rawId) = BookKey.split(key)
                    val vols = mutableListOf<Int>()
                    val vArr = obj.optJSONArray("downloaded_volumes") ?: JSONArray()
                    for (j in 0 until vArr.length()) vols.add(vArr.getInt(j))
                    add(
                        BookshelfBook(
                            bookKey = key,
                            source = src,
                            rawBookId = rawId,
                            title = obj.optString("title", key),
                            author = obj.optString("author", ""),
                            publisher = obj.optString("publisher", ""),
                            coverUrl = obj.optString("cover_url").takeIf { it.isNotBlank() },
                            latestVolumeCount = obj.optInt("latest_volume_count", 0),
                            downloadedVolumes = vols.distinct().sorted(),
                            updatedAtMs = obj.optLong("updated_at_ms", 0L)
                        )
                    )
                }
            }
        }.getOrDefault(emptyList())
    }

    @Synchronized
    private fun saveAll(list: List<BookshelfBook>) {
        val arr = JSONArray()
        for (b in list) {
            arr.put(
                JSONObject().apply {
                    put("book_id", b.bookKey)
                    put("title", b.title)
                    put("author", b.author)
                    put("publisher", b.publisher)
                    put("cover_url", b.coverUrl ?: "")
                    put("latest_volume_count", b.latestVolumeCount)
                    put("downloaded_volumes", JSONArray(b.downloadedVolumes))
                    put("updated_at_ms", b.updatedAtMs)
                }
            )
        }
        AtomicFiles.writeText(file, arr.toString(2))
        _books.value = list
    }

    @Synchronized
    fun upsert(
        bookKey: String,
        title: String,
        author: String,
        publisher: String,
        coverUrl: String?,
        latestVolumeCount: Int
    ) {
        val (src, rawId) = BookKey.split(bookKey)
        val cur = _books.value.toMutableList()
        val idx = cur.indexOfFirst { it.bookKey == bookKey }
        val prev = if (idx >= 0) cur[idx] else null
        val item = BookshelfBook(
            bookKey = bookKey,
            source = src,
            rawBookId = rawId,
            title = title,
            author = author,
            publisher = publisher,
            coverUrl = coverUrl ?: prev?.coverUrl,
            latestVolumeCount = maxOf(latestVolumeCount, if (idx >= 0 && latestVolumeCount == 0) prev!!.latestVolumeCount else latestVolumeCount),
            downloadedVolumes = prev?.downloadedVolumes ?: emptyList(),
            updatedAtMs = System.currentTimeMillis()
        )
        if (idx >= 0) cur[idx] = item else cur.add(0, item)
        saveAll(cur.sortedByDescending { it.updatedAtMs })
    }

    @Synchronized
    fun markVolumeDownloaded(bookKey: String, volumeIndex: Int) {
        val cur = _books.value.toMutableList()
        val idx = cur.indexOfFirst { it.bookKey == bookKey }
        if (idx < 0) return
        val prev = cur[idx]
        val updated = (prev.downloadedVolumes + volumeIndex).distinct().sorted()
        cur[idx] = prev.copy(downloadedVolumes = updated, updatedAtMs = System.currentTimeMillis())
        saveAll(cur.sortedByDescending { it.updatedAtMs })
    }

    @Synchronized
    fun remove(bookKey: String) {
        saveAll(_books.value.filterNot { it.bookKey == bookKey })
    }

    fun get(bookKey: String): BookshelfBook? = _books.value.firstOrNull { it.bookKey == bookKey }

    fun listForSource(source: NovelSource): List<BookshelfBook> =
        _books.value.filter { it.source == source }
}
