package com.bilinovel.downloader.parser

import com.bilinovel.downloader.model.BookCatalog
import com.bilinovel.downloader.model.BookKey
import com.bilinovel.downloader.model.ChapterEntry
import com.bilinovel.downloader.model.NovelSource
import com.bilinovel.downloader.model.VolumeSummary
import org.jsoup.Jsoup

object BiliNovelParser {
    data class BookMeta(
        val title: String,
        val author: String,
        val publisher: String,
        val brief: String,
        val tags: List<String>,
        val coverUrl: String?
    )

    fun parseMetadata(mainHtml: String, origin: String): BookMeta {
        val doc = Jsoup.parse(mainHtml, origin)
        val title = doc.selectFirst("meta[property=og:novel:book_name]")?.attr("content")?.trim()
            ?.takeIf { it.isNotEmpty() }
            ?: throw IllegalArgumentException("无法解析书名，请检查书号是否正确或页面是否正常加载")
        val author = doc.selectFirst("meta[property=og:novel:author]")?.attr("content")?.trim()
            ?.takeIf { it.isNotEmpty() } ?: "未知作者"

        val briefDiv = doc.selectFirst("div.book-dec")
        briefDiv?.select("div")?.remove()
        val brief = briefDiv?.selectFirst("p")?.text()?.trim() ?: briefDiv?.text()?.trim() ?: ""

        val bookLabel = doc.selectFirst("div.book-label")
        val publisher = bookLabel?.selectFirst("a.label")?.text()?.trim() ?: ""
        val tags = bookLabel?.select("span a")?.mapNotNull { it.text().trim().takeIf { t -> t.isNotEmpty() } }
            ?: emptyList()

        val rawCover = doc.selectFirst("div.book-img img")?.let { img ->
            img.attr("data-src").ifBlank { img.attr("src") }
        } ?: ""
        val coverUrl = TextCleaner.normalizeImageUrl(rawCover, origin).takeIf {
            it.isNotBlank() && !TextCleaner.isBrokenChapterUrl(it)
        }

        return BookMeta(title, author, publisher, brief, tags, coverUrl)
    }

    fun parseCatalog(cataHtml: String, origin: String, bookTitle: String): List<VolumeSummary> {
        val doc = Jsoup.parse(cataHtml, origin)
        val volDivs = doc.select("div.volume")
        return volDivs.mapIndexed { idx, volDiv ->
            val rawName = volDiv.selectFirst("h2.v-line")?.text()?.trim() ?: "第${idx + 1}卷"
            val volName = rawName.replace("$bookTitle ", "").trim().ifEmpty { rawName }
            val chapters = mutableListOf<ChapterEntry>()
            for (li in volDiv.select("li.col-4")) {
                val a = li.selectFirst("a") ?: continue
                val chapTitle = li.text().trim()
                val href = a.attr("href").trim()
                if (chapTitle.isEmpty()) continue
                val url = if (href.startsWith("javascript", ignoreCase = true)) href
                else TextCleaner.resolveUrl(origin, href)
                chapters.add(ChapterEntry(chapTitle, url))
            }
            VolumeSummary(
                volumeIndex = idx + 1,
                volumeName = volName,
                chapters = chapters
            )
        }
    }

    fun buildCatalog(rawBookId: String, origin: String, mainHtml: String, cataHtml: String): BookCatalog {
        val bookKey = BookKey.make(NovelSource.LINOVELIB, rawBookId)
        val meta = parseMetadata(mainHtml, origin)
        val vols = parseCatalog(cataHtml, origin, meta.title)
        return BookCatalog(
            bookKey = bookKey,
            source = NovelSource.LINOVELIB,
            title = meta.title,
            author = meta.author,
            publisher = meta.publisher,
            brief = meta.brief,
            tags = meta.tags,
            coverUrl = meta.coverUrl,
            copyrightRemoved = false,
            volumes = vols
        )
    }
}
