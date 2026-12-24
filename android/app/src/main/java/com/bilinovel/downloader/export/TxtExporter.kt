package com.bilinovel.downloader.export

import android.content.Context
import com.bilinovel.downloader.data.StateStore
import com.bilinovel.downloader.model.FormatUtils
import org.jsoup.Jsoup
import java.io.File

data class TxtBuildResult(
    val displayPath: String,
    val chapterCount: Int,
    val charCount: Int
)

object TxtExporter {
    fun htmlToPlainText(fragmentHtml: String): String {
        if (fragmentHtml.isBlank()) return ""
        val doc = Jsoup.parseBodyFragment(fragmentHtml)
        doc.select(".illus, img").remove()
        for (br in doc.select("br").toList()) {
            br.replaceWith(org.jsoup.nodes.TextNode("\n"))
        }
        val lines = mutableListOf<String>()
        val blocks = doc.select("p, div, h1, h2, h3, h4, li")
        if (blocks.isNotEmpty()) {
            for (blk in blocks) {
                if (blk.tagName() == "div" && blk.selectFirst("p, div, h1, h2, h3, h4") != null) continue
                val txt = FormatUtils.stripIllegalXmlChars(blk.wholeText())
                    .replace('\u00A0', ' ')
                    .replace('\u3000', ' ')
                    .trim()
                if (txt.isNotEmpty()) {
                    txt.lines().map { it.trim() }.filter { it.isNotEmpty() }.forEach { lines.add(it) }
                }
            }
        } else {
            val raw = FormatUtils.stripIllegalXmlChars(doc.body().wholeText())
                .replace('\u00A0', ' ')
                .replace('\u3000', ' ')
            raw.lines().map { it.trim() }.filter { it.isNotEmpty() }.forEach { lines.add(it) }
        }
        return lines.joinToString("\n\n").replace(Regex("""\n{3,}"""), "\n\n").trim()
    }

    fun buildVolume(
        context: Context,
        store: StateStore,
        bookKey: String,
        volumeIndex: Int,
        allowIncomplete: Boolean = false
    ): TxtBuildResult {
        val book = store.getBook(bookKey)
            ?: throw IllegalStateException("未在缓存中找到书籍 $bookKey 的元数据")
        val vol = store.getVolume(bookKey, volumeIndex)
            ?: throw IllegalStateException("未在缓存中找到书籍 $bookKey 第 $volumeIndex 卷的元数据")
        val chapters = store.getChapters(bookKey, volumeIndex)

        if (!allowIncomplete) {
            val missing = chapters.count {
                val p = it.contentPath
                it.status != "done" || p.isNullOrBlank() || !File(p).exists()
            }
            if (missing > 0) {
                throw IllegalStateException("本卷尚有 $missing 章未完成，拒绝导出残缺 TXT")
            }
        }

        val sections = mutableListOf<String>()
        val header = buildList {
            add("《${book.title}》")
            add(vol.volumeName)
            if (book.author.isNotBlank()) add("作者：${book.author}")
        }.joinToString("\n")
        sections.add(header)

        var exported = 0
        for (ch in chapters) {
            if (ch.status != "done" || ch.contentPath.isNullOrBlank()) continue
            val f = File(ch.contentPath)
            if (!f.exists()) continue
            val plain = htmlToPlainText(f.readText(Charsets.UTF_8))
            if (plain.isEmpty()) continue
            sections.add("【${ch.title}】\n\n$plain")
            exported++
        }

        if (exported == 0) throw IllegalStateException("本卷没有可导出的纯文本章节")
        val fullText = sections.joinToString("\n\n" + "=".repeat(40) + "\n\n") + "\n"
        val outName = FormatUtils.sanitizeFilename("${book.title}-${vol.volumeName}") + ".txt"
        val savedPath = OutputSaver.save(context, book.title, outName, "text/plain", fullText.toByteArray(Charsets.UTF_8))
        return TxtBuildResult(savedPath, exported, fullText.length)
    }
}
