package com.bilinovel.downloader.parser

import com.bilinovel.downloader.model.BookCatalog
import com.bilinovel.downloader.model.BookKey
import com.bilinovel.downloader.model.ChapterEntry
import com.bilinovel.downloader.model.FormatUtils
import com.bilinovel.downloader.model.NovelSource
import com.bilinovel.downloader.model.VolumeSummary
import com.bilinovel.downloader.network.CopyrightRemovedException
import com.bilinovel.downloader.network.LoginRequiredException
import org.jsoup.Jsoup

object Wenku8Parser {
    private val COPYRIGHT_MARKERS = listOf(
        "因版权问题，文库不再提供该小说的阅读",
        "因版权问题，文库不再提供",
        "不再提供该小说的阅读",
        "该小说已下架",
        "因版權問題，文庫不再提供該小說的閱讀",
        "因版權問題，文庫不再提供",
        "不再提供該小說的閱讀"
    )

    private val LOGIN_MARKERS = listOf(
        "您还没有登录", "您還沒有登錄",
        "请先登录", "請先登錄",
        "必须登录后", "必須登錄後",
        "登录后才能", "登錄後才能",
        "尚未登录", "尚未登錄"
    )

    private val VERIFICATION_MARKERS = listOf(
        "Just a moment", "Checking your browser", "cf-browser-verification",
        "Attention Required!", "Verify you are human", "人机身份验证", "安全验证"
    )

    fun hasVerificationMarker(html: String): Boolean =
        VERIFICATION_MARKERS.any { html.take(4000).contains(it) }

    fun isCopyrightRemoved(html: String, requireShort: Boolean = false): Boolean {
        if (html.isBlank()) return false
        if (requireShort) {
            val doc = Jsoup.parse(html)
            val target = (doc.selectFirst("div#content") ?: doc.body()).text().trim()
            if (target.length > 600) return false
            return COPYRIGHT_MARKERS.any { target.contains(it) }
        }
        return COPYRIGHT_MARKERS.any { html.contains(it) }
    }

    fun isLoginRequired(html: String, url: String = ""): Boolean {
        if (url.lowercase().contains("/login.php")) return true
        if (html.isBlank()) return false

        // Never misclassify valid book detail / catalog pages as login walls
        if (html.contains("og:novel:book_name") || html.contains("小说作者：") || html.contains("小说作者:")) return false
        if (html.contains("vcss") && html.contains("ccss") && html.contains("<a ")) return false

        val doc = Jsoup.parse(html)
        val contentDiv = doc.selectFirst("div#content")
        if (contentDiv != null) {
            val hasFormInContent = contentDiv.selectFirst("input[name=password]") != null &&
                contentDiv.selectFirst("form[action*=login.php]") != null
            if (!hasFormInContent && contentDiv.text().trim().length > 80) return false
        }

        for (form in doc.select("form")) {
            if (form.attr("action").lowercase().contains("login.php") &&
                form.selectFirst("input[name=password]") != null
            ) {
                return true
            }
        }
        val bodyText = doc.body().text().trim()
        return bodyText.length < 2000 && LOGIN_MARKERS.any { bodyText.contains(it) }
    }

    data class BookMeta(
        val title: String,
        val author: String,
        val publisher: String,
        val brief: String,
        val tags: List<String>,
        val coverUrl: String?,
        val copyrightRemoved: Boolean
    )

    fun parseBookMeta(mainHtml: String, origin: String): BookMeta {
        val doc = Jsoup.parse(mainHtml, origin)
        val copyrightRemoved = isCopyrightRemoved(mainHtml)

        var title = doc.selectFirst("meta[property=og:novel:book_name]")?.attr("content")?.trim() ?: ""
        if (title.isEmpty()) {
            title = doc.selectFirst("div#content b")?.text()?.trim() ?: ""
        }
        if (title.isEmpty()) {
            title = doc.title().split('-', '_', '｜', '|').firstOrNull()?.trim() ?: ""
        }
        if (title.isEmpty()) {
            throw IllegalArgumentException("无法解析轻小说文库书名，请检查书号是否正确或是否需要登录")
        }

        val fullText = doc.body().text()
        val author = Regex("""小说作者[:：]\s*([^\s]+)""").find(fullText)?.groupValues?.get(1)?.trim() ?: "未知作者"
        val publisher = Regex("""文库分类[:：]\s*([^\s]+)""").find(fullText)?.groupValues?.get(1)?.trim() ?: ""
        val tags = Regex("""作品Tags[:：]\s*([^\n]+)""").find(doc.text())?.groupValues?.get(1)
            ?.split(Regex("""[\s,，/]+"""))?.map { it.trim() }?.filter { it.isNotEmpty() } ?: emptyList()

        var brief = ""
        for (span in doc.select("span")) {
            if (span.text().trim().startsWith("内容简介")) {
                val raw = span.parent()?.text()?.replace(Regex("""^内容简介[:：]?\s*"""), "")?.trim() ?: ""
                if (raw.isNotEmpty()) {
                    brief = raw
                    break
                }
            }
        }

        var coverUrl: String? = null
        for (img in doc.select("img")) {
            val src = img.attr("src").trim()
            if (src.contains("/image/") || src.contains("/cover/")) {
                val norm = TextCleaner.normalizeImageUrl(src, origin)
                if (norm.isNotBlank()) {
                    coverUrl = norm
                    break
                }
            }
        }

        return BookMeta(title, author, publisher, brief, tags, coverUrl, copyrightRemoved)
    }

    fun parseCatalog(cataHtml: String, cataUrl: String, bookTitle: String): List<VolumeSummary> {
        val doc = Jsoup.parse(cataHtml, cataUrl)
        val table = doc.selectFirst("table.css") ?: doc.body()
        val volumes = mutableListOf<VolumeSummary>()
        var curVolName: String? = null
        val curChapters = mutableListOf<ChapterEntry>()

        fun flush() {
            val name = curVolName
            if (name != null && curChapters.isNotEmpty()) {
                val cleaned = if (bookTitle.isNotBlank()) name.replace(bookTitle, "").trim().ifEmpty { name } else name
                volumes.add(VolumeSummary(volumes.size + 1, cleaned, curChapters.toList()))
            }
        }

        for (td in table.select("td")) {
            val classes = td.classNames()
            if ("vcss" in classes) {
                flush()
                curVolName = td.text().trim()
                curChapters.clear()
            } else if ("ccss" in classes) {
                val a = td.selectFirst("a") ?: continue
                val title = a.text().trim()
                val href = a.attr("href").trim()
                if (title.isEmpty() || href.isEmpty()) continue
                val url = TextCleaner.resolveUrl(cataUrl, href)
                if (curVolName == null) curVolName = "正文"
                curChapters.add(ChapterEntry(title, url))
            }
        }
        flush()
        return volumes
    }

    fun buildCatalog(rawBookId: String, origin: String, mainHtml: String, cataHtml: String?, cataUrl: String): BookCatalog {
        val bookKey = BookKey.make(NovelSource.WENKU8, rawBookId)
        val meta = parseBookMeta(mainHtml, origin)
        val removed = meta.copyrightRemoved || (cataHtml != null && isCopyrightRemoved(cataHtml, requireShort = true))
        val vols = if (!removed && cataHtml != null) parseCatalog(cataHtml, cataUrl, meta.title) else emptyList()
        return BookCatalog(
            bookKey = bookKey,
            source = NovelSource.WENKU8,
            title = meta.title,
            author = meta.author,
            publisher = meta.publisher,
            brief = meta.brief,
            tags = meta.tags,
            coverUrl = meta.coverUrl,
            copyrightRemoved = removed,
            volumes = vols
        )
    }

    fun cleanChapterHtml(
        pageHtml: String,
        pageUrl: String,
        registerImage: ((String) -> String)?
    ): String {
        if (isCopyrightRemoved(pageHtml, requireShort = true)) {
            throw CopyrightRemovedException("该章节在轻小说文库因版权问题已下架")
        }
        if (isLoginRequired(pageHtml, pageUrl)) {
            throw LoginRequiredException("轻小说文库提示需要登录，请先在「设置 → 登录轻小说文库」中完成登录")
        }

        val doc = Jsoup.parse(pageHtml, pageUrl)
        val content = doc.selectFirst("div#content") ?: throw IllegalStateException("未找到正文容器 (#content)")
        content.select("script, style, noscript, iframe, #contentdp, #contentdp2").remove()

        val imgTokens = linkedMapOf<String, String>()
        if (registerImage != null) {
            for (img in content.select("img").toList()) {
                val rawSrc = img.attr("data-src").ifBlank { img.attr("src") }.trim()
                if (rawSrc.isEmpty()) {
                    img.remove()
                    continue
                }
                val imgUrl = TextCleaner.resolveUrl(pageUrl, rawSrc)
                val key = registerImage(imgUrl)
                val token = "__WENKU8_IMG_TOKEN_${imgTokens.size}__"
                imgTokens[token] = """<div class="illus"><img src="{{IMG:$key}}" alt="illustration" /></div>"""
                val parent = img.parent()
                if (parent != null && (parent.tagName() == "div" || parent.tagName() == "a") && parent.hasClass("divimage")) {
                    parent.replaceWith(org.jsoup.nodes.TextNode(token))
                } else {
                    img.replaceWith(org.jsoup.nodes.TextNode(token))
                }
            }
        } else {
            content.select("div.divimage, img").remove()
        }

        for (br in content.select("br").toList()) {
            br.replaceWith(org.jsoup.nodes.TextNode("\n"))
        }

        val rawText = FormatUtils.stripIllegalXmlChars(content.wholeText())
        val out = mutableListOf<String>()
        for (line in rawText.lines()) {
            val cleaned = line.replace('\u00A0', ' ').replace('\u3000', ' ').trim()
            if (cleaned.isEmpty()) continue
            if (cleaned.startsWith("本文来自 轻小说文库") || cleaned.startsWith("最新最全的日本动漫轻小说")) continue
            val exactImg = imgTokens[cleaned]
            if (exactImg != null) {
                out.add(exactImg)
            } else if (imgTokens.keys.any { cleaned.contains(it) }) {
                val segments = cleaned.split(Regex("""(?<=__WENKU8_IMG_TOKEN_\d+__)|(?=__WENKU8_IMG_TOKEN_\d+__)"""))
                for (seg in segments) {
                    val s = seg.trim()
                    if (s.isEmpty()) continue
                    val mapped = imgTokens[s]
                    if (mapped != null) out.add(mapped) else out.add("<p>${FormatUtils.escapeXml(s)}</p>")
                }
            } else {
                out.add("<p>${FormatUtils.escapeXml(cleaned)}</p>")
            }
        }
        val combined = out.joinToString("\n").trim()
        if (combined.isEmpty()) throw IllegalStateException("章节清洗后正文为空（可能已下架或页面异常）")
        return combined
    }
}
