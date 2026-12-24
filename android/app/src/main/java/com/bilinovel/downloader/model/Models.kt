package com.bilinovel.downloader.model

enum class NovelSource(val id: String, val label: String) {
    LINOVELIB("linovelib", "哔哩轻小说"),
    WENKU8("wenku8", "轻小说文库");

    companion object {
        fun fromId(raw: String?): NovelSource =
            if (raw?.trim()?.lowercase() == WENKU8.id) WENKU8 else LINOVELIB
    }
}

enum class ExportFormat(val id: String, val label: String) {
    EPUB("epub", "EPUB"),
    TXT("txt", "仅 TXT"),
    BOTH("both", "EPUB + TXT");

    companion object {
        fun fromId(raw: String?): ExportFormat =
            values().firstOrNull { it.id == raw?.trim()?.lowercase() } ?: EPUB
    }
}

object BookKey {
    fun make(source: NovelSource, rawId: String): String {
        val cleaned = rawId.trim().removePrefix("w_")
        require(cleaned.isNotEmpty() && cleaned.all { it.isDigit() }) { "无效的书号: $rawId" }
        return if (source == NovelSource.WENKU8) "w_$cleaned" else cleaned
    }

    fun split(bookKey: String): Pair<NovelSource, String> {
        val k = bookKey.trim()
        return if (k.startsWith("w_")) {
            val raw = k.removePrefix("w_")
            require(raw.isNotEmpty() && raw.all { it.isDigit() }) { "无效的书号: $bookKey" }
            NovelSource.WENKU8 to raw
        } else {
            require(k.isNotEmpty() && k.all { it.isDigit() }) { "无效的书号: $bookKey" }
            NovelSource.LINOVELIB to k
        }
    }

    fun sourceOf(bookKey: String): NovelSource = split(bookKey).first
    fun rawIdOf(bookKey: String): String = split(bookKey).second
    fun isValid(bookKey: String): Boolean = runCatching { split(bookKey) }.isSuccess
}

data class ChapterEntry(
    val title: String,
    val url: String
)

data class VolumeSummary(
    val volumeIndex: Int,
    val volumeName: String,
    val chapters: List<ChapterEntry>
) {
    val chapterCount: Int get() = chapters.size
}

data class BookCatalog(
    val bookKey: String,
    val source: NovelSource,
    val title: String,
    val author: String,
    val publisher: String,
    val brief: String,
    val tags: List<String>,
    val coverUrl: String?,
    val copyrightRemoved: Boolean = false,
    val volumes: List<VolumeSummary>
) {
    val rawBookId: String get() = BookKey.rawIdOf(bookKey)
}

data class BookRecord(
    val bookKey: String,
    val title: String,
    val author: String,
    val publisher: String,
    val brief: String,
    val tags: List<String>,
    val coverUrl: String?
)

data class VolumeRecord(
    val bookKey: String,
    val volumeIndex: Int,
    val volumeName: String,
    val colorChapterTitle: String,
    val status: String,
    val txtOnly: Boolean,
    val lastError: String?
)

data class ChapterRecord(
    val bookKey: String,
    val volumeIndex: Int,
    val chapterIndex: Int,
    val title: String,
    val url: String,
    val status: String,
    val contentPath: String?,
    val pageCount: Int,
    val warnings: List<String>,
    val error: String?
)

data class ImageRecord(
    val bookKey: String,
    val volumeIndex: Int,
    val imageKey: String,
    val url: String,
    val status: String,
    val localPath: String?,
    val mimeType: String?,
    val width: Int,
    val height: Int,
    val error: String?
)

data class CachedVolumeSummary(
    val bookKey: String,
    val source: NovelSource,
    val rawBookId: String,
    val bookTitle: String,
    val volumeIndex: Int,
    val volumeName: String,
    val status: String,
    val txtOnly: Boolean,
    val doneChapters: Int,
    val totalChapters: Int,
    val doneImages: Int,
    val totalImages: Int,
    val lastError: String?
)

data class BookshelfBook(
    val bookKey: String,
    val source: NovelSource,
    val rawBookId: String,
    val title: String,
    val author: String,
    val publisher: String,
    val coverUrl: String?,
    val latestVolumeCount: Int,
    val downloadedVolumes: List<Int>,
    val updatedAtMs: Long
)

data class DownloadJob(
    val id: String,
    val bookKey: String,
    val source: NovelSource,
    val volumesSpec: String
)

data class LogEntry(
    val time: String,
    val level: String,
    val message: String
)

data class DownloadProgress(
    val running: Boolean = false,
    val paused: Boolean = false,
    val stage: String = "idle",
    val current: Int = 0,
    val total: Int = 0,
    val message: String = "",
    val activeBookTitle: String = "",
    val activeVolumeName: String = ""
)

data class WebOverlayState(
    val visible: Boolean = false,
    val title: String = "",
    val message: String = "",
    val url: String = "",
    val isLogin: Boolean = false
)

enum class AppTab(val label: String) {
    DOWNLOAD("下载"),
    BOOKSHELF("书架"),
    CACHE("缓存"),
    SETTINGS("设置")
}

object FormatUtils {
    private val ILLEGAL_FILE_CHARS = Regex("""[\\/:*?"<>|\x00-\x1f]""")
    private val ILLEGAL_XML_CHARS = Regex("""[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]""")

    fun sanitizeFilename(name: String, maxLen: Int = 100): String {
        val cleaned = ILLEGAL_FILE_CHARS.replace(name, "_")
            .replace(Regex("""\s+"""), " ")
            .trim()
            .trimEnd('.', ' ')
        if (cleaned.isEmpty()) return "untitled"
        return if (cleaned.length > maxLen) cleaned.take(maxLen).trimEnd('.', ' ') else cleaned
    }

    fun stripIllegalXmlChars(text: String): String = ILLEGAL_XML_CHARS.replace(text, "")

    fun escapeXml(text: String): String = stripIllegalXmlChars(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\"", "&quot;")
        .replace("'", "&apos;")

    fun parseVolumeSpec(spec: String, maxVolume: Int? = null): List<Int> {
        val raw = spec.trim()
        if (raw.isEmpty()) return emptyList()
        if (raw.equals("all", ignoreCase = true)) {
            return if (maxVolume != null && maxVolume > 0) (1..maxVolume).toList() else emptyList()
        }
        val result = linkedSetOf<Int>()
        for (part in raw.split(',', '，', ';', '；', ' ')) {
            val token = part.trim()
            if (token.isEmpty()) continue
            if (token.contains('-')) {
                val bounds = token.split('-', limit = 2)
                val start = bounds[0].trim().toIntOrNull()
                val end = bounds.getOrNull(1)?.trim()?.toIntOrNull()
                if (start != null && end != null && start >= 1 && end >= start) {
                    val hi = if (maxVolume != null) minOf(end, maxVolume) else end
                    for (v in start..hi) result.add(v)
                }
            } else {
                val v = token.toIntOrNull()
                if (v != null && v >= 1 && (maxVolume == null || v <= maxVolume)) {
                    result.add(v)
                }
            }
        }
        return result.toList().sorted()
    }
}
