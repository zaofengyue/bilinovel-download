package com.bilinovel.downloader.parser

import android.content.Context
import com.bilinovel.downloader.model.FormatUtils
import com.bilinovel.downloader.network.TruncatedContentException
import org.json.JSONObject
import org.jsoup.Jsoup
import org.jsoup.nodes.Element
import java.net.URI

data class CleanedChapterPage(
    val html: String,
    val warnings: List<String>
)

class TextCleaner(context: Context) {
    private val secretMap: Map<Char, String>
    private val blankSet: Set<Char>

    init {
        val m = HashMap<Char, String>(4096)
        val b = HashSet<Char>(4096)
        runCatching {
            val raw = context.assets.open("rubbish_secret_map.json").bufferedReader(Charsets.UTF_8).use { it.readText() }
            val obj = JSONObject(raw)
            val mapObj = obj.optJSONObject("map")
            if (mapObj != null) {
                val keys = mapObj.keys()
                while (keys.hasNext()) {
                    val k = keys.next()
                    if (k.isNotEmpty()) m[k[0]] = mapObj.getString(k)
                }
            }
            val arr = obj.optJSONArray("blanks")
            if (arr != null) {
                for (i in 0 until arr.length()) {
                    val s = arr.optString(i)
                    if (s.isNotEmpty()) b.add(s[0])
                }
            }
        }
        secretMap = m
        blankSet = b
    }

    fun decodeWoff2Text(text: String): String {
        if (text.isEmpty() || secretMap.isEmpty()) return text
        val sb = StringBuilder(text.length)
        for (ch in text) {
            if (ch in blankSet) continue
            val mapped = secretMap[ch]
            if (mapped != null) sb.append(mapped) else sb.append(ch)
        }
        return sb.toString()
    }

    fun cleanBiliNovelPage(
        rawHtml: String,
        origin: String,
        pageUrl: String,
        hasWoff2: Boolean,
        registerImage: ((String) -> String)?
    ): CleanedChapterPage {
        val doc = Jsoup.parseBodyFragment(rawHtml, pageUrl)
        val root = doc.selectFirst("#TextContent") ?: doc.body()
        root.select("script, style, noscript, iframe, .ads, .ad, [id^=google]").remove()

        val warnings = mutableListOf<String>()
        val parts = mutableListOf<String>()

        fun emitImage(el: Element) {
            if (registerImage == null) return
            val src = (el.attr("data-src").ifBlank { el.attr("src") }).trim()
            val norm = normalizeImageUrl(src, origin)
            if (norm.isNotBlank()) {
                val key = registerImage(norm)
                parts.add("""<div class="illus"><img src="{{IMG:$key}}" alt="illustration" /></div>""")
            }
        }

        val blocks = root.children()
        val iter = if (blocks.isNotEmpty()) blocks else listOf(root)
        for (el in iter) {
            if (el.tagName().equals("img", ignoreCase = true)) {
                emitImage(el)
                continue
            }
            val imgs = el.select("img")
            if (imgs.isNotEmpty() && el.text().trim().isEmpty()) {
                imgs.forEach { emitImage(it) }
                continue
            }
            var text = el.text()
            if (hasWoff2 || el.hasAttr("data-woff2")) {
                text = decodeWoff2Text(text)
            }
            text = FormatUtils.stripIllegalXmlChars(text)
                .replace('\u00A0', ' ')
                .replace('\u3000', ' ')
                .trim()
            if (TRUNCATION_MARKERS.any { text.contains(it) }) {
                throw TruncatedContentException("检测到章节加载失败占位文本: $text")
            }
            if (NOTICE_MARKERS.any { text.contains(it) }) {
                val idx = NOTICE_MARKERS.mapNotNull { m -> text.indexOf(m).takeIf { it >= 0 } }.minOrNull()
                if (idx != null) text = text.substring(0, idx).trim()
            }
            if (text.isNotEmpty()) {
                parts.add("<p>${FormatUtils.escapeXml(text)}</p>")
            }
            imgs.forEach { emitImage(it) }
        }

        return CleanedChapterPage(parts.joinToString("\n"), warnings)
    }

    companion object {
        private val NOTICE_MARKERS = listOf("以下为告示，读者请无视", "以下為告示，讀者請無視")
        private val TRUNCATION_MARKERS = listOf("内容加载失败", "內容加載失敗", "请刷新或更换浏览器", "請刷新或更換瀏覽器")

        fun normalizeImageUrl(rawSrc: String, origin: String): String {
            val src = rawSrc.trim()
            if (src.isEmpty() || src.startsWith("data:")) return ""
            if (src.startsWith("//")) return "https:$src"
            if (src.startsWith("http://") || src.startsWith("https://")) return src
            return runCatching {
                val base = if (src.startsWith("/")) origin else "${origin.trimEnd('/')}/"
                URI(base).resolve(src).toString()
            }.getOrDefault("")
        }

        fun resolveUrl(base: String, href: String): String {
            val h = href.trim()
            if (h.isEmpty()) return ""
            if (h.startsWith("http://") || h.startsWith("https://")) return h
            return runCatching { URI(base).resolve(h).toString() }.getOrDefault(h)
        }

        fun isBrokenChapterUrl(url: String?): Boolean {
            val u = (url ?: "").trim().lowercase()
            return u.isEmpty() || u.contains("javascript") || u.contains("cid")
        }

        fun validateRepairedChapterUrl(
            rawHref: String?,
            origin: String,
            rawBookId: String,
            chapUrls: List<String>,
            targetIdx: Int
        ): String? {
            if (rawHref.isNullOrBlank() || isBrokenChapterUrl(rawHref)) return null
            val fixed = resolveUrl(origin, rawHref).replace(Regex("""_\d+(?=\.html$)"""), "")
            val path = runCatching { URI(fixed).path }.getOrNull() ?: return null
            if (!Regex("""^/novel/$rawBookId/\d+\.html$""").matches(path)) return null
            for (i in chapUrls.indices) {
                if (i == targetIdx) continue
                val other = chapUrls[i]
                if (!isBrokenChapterUrl(other) && other == fixed) return null
            }
            return fixed
        }
    }
}
