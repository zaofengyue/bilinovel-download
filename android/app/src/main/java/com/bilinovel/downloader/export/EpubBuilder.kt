package com.bilinovel.downloader.export

import android.content.Context
import com.bilinovel.downloader.data.StateStore
import com.bilinovel.downloader.model.FormatUtils
import com.bilinovel.downloader.model.ImageRecord
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.UUID
import java.util.zip.CRC32
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

data class EpubBuildResult(
    val displayPath: String,
    val chapterCount: Int,
    val imageCount: Int
)

object EpubBuilder {
    private val IMG_PLACEHOLDER_RE = Regex("""\{\{IMG:([A-Za-z0-9_-]+)\}\}""")
    private val DEAD_ILLUS_RE = Regex("""<div class="illus">\s*<img[^>]*\{\{IMG:([^}]+)\}\}[^>]*/?>\s*</div>""", RegexOption.IGNORE_CASE)
    private val DEAD_IMG_RE = Regex("""<img[^>]*\{\{IMG:([^}]+)\}\}[^>]*/?>""", RegexOption.IGNORE_CASE)

    private const val DEFAULT_CSS = """@charset "utf-8";
body {
  font-family: "Noto Serif SC", "Source Han Serif SC", serif;
  line-height: 1.8;
  margin: 1em;
}
h1 {
  font-size: 1.35em;
  margin: 0.8em 0 1em 0;
  text-align: center;
}
p {
  text-indent: 2em;
  margin: 0.45em 0;
}
.illus {
  display: block;
  text-align: center;
  margin: 0.8em 0;
  text-indent: 0;
  page-break-inside: avoid;
  break-inside: avoid;
}
.illus img {
  max-width: 100%;
  max-height: 92vh;
  height: auto;
  object-fit: contain;
}
"""

    fun buildVolume(
        context: Context,
        store: StateStore,
        bookKey: String,
        volumeIndex: Int,
        allowIncomplete: Boolean = false
    ): EpubBuildResult {
        val book = store.getBook(bookKey)
            ?: throw IllegalStateException("未在缓存中找到书籍 $bookKey 的元数据")
        val vol = store.getVolume(bookKey, volumeIndex)
            ?: throw IllegalStateException("未在缓存中找到书籍 $bookKey 第 $volumeIndex 卷的元数据")
        if (vol.txtOnly) {
            throw IllegalStateException("该卷缓存为仅 TXT 模式（未抓取插图与封面），请切换为 EPUB 模式续传后再重打包")
        }

        val chapters = store.getChapters(bookKey, volumeIndex)
        val images = store.getImages(bookKey, volumeIndex)

        val incompleteChaps = chapters.filter {
            val p = it.contentPath
            it.status != "done" || p.isNullOrBlank() || !File(p).exists()
        }
        if (incompleteChaps.isNotEmpty() && !allowIncomplete) {
            throw IllegalStateException("本卷尚有 ${incompleteChaps.size} 章未完成，拒绝打包残缺 EPUB")
        }
        val incompleteImgs = images.filter {
            val p = it.localPath
            it.status != "done" || p.isNullOrBlank() || !File(p).exists()
        }
        if (incompleteImgs.isNotEmpty() && !allowIncomplete) {
            throw IllegalStateException("本卷尚有 ${incompleteImgs.size} 张插图未完成，拒绝打包残缺 EPUB")
        }

        val readyImages = images.filter {
            val p = it.localPath
            it.status == "done" && !p.isNullOrBlank() && File(p).exists()
        }
        val imgByKey = readyImages.associateBy { it.imageKey }
        val coverRec: ImageRecord? =
            imgByKey["000"] ?: imgByKey["cover_fallback"] ?: readyImages.firstOrNull()

        val uid = "urn:uuid:${UUID.nameUUIDFromBytes("$bookKey-$volumeIndex".toByteArray())}"
        val fullTitle = "${book.title} ${vol.volumeName}".trim()
        val imgHrefByKey = readyImages.associate { rec ->
            val ext = File(rec.localPath!!).extension.lowercase().ifEmpty { "jpg" }
            rec.imageKey to "Images/${rec.imageKey}.$ext"
        }

        val baos = ByteArrayOutputStream(256 * 1024)
        val manifestItems = mutableListOf<String>()
        val spineItems = mutableListOf<String>()
        val navItems = mutableListOf<Pair<String, String>>()

        ZipOutputStream(baos).use { zip ->
            // 1. mimetype MUST be first and STORED uncompressed per EPUB spec
            val mimeBytes = "application/epub+zip".toByteArray(Charsets.US_ASCII)
            val crc = CRC32().apply { update(mimeBytes) }
            val mimeEntry = ZipEntry("mimetype").apply {
                method = ZipEntry.STORED
                size = mimeBytes.size.toLong()
                compressedSize = mimeBytes.size.toLong()
                this.crc = crc.value
            }
            zip.putNextEntry(mimeEntry)
            zip.write(mimeBytes)
            zip.closeEntry()

            // 2. META-INF/container.xml
            writeTextEntry(zip, "META-INF/container.xml", CONTAINER_XML)

            // 3. CSS
            writeTextEntry(zip, "OEBPS/Styles/style.css", DEFAULT_CSS)
            manifestItems.add("""<item id="style" href="Styles/style.css" media-type="text/css"/>""")

            // 4. Images
            for (rec in readyImages) {
                val href = imgHrefByKey[rec.imageKey] ?: continue
                val f = File(rec.localPath!!)
                val mime = rec.mimeType ?: "image/jpeg"
                zip.putNextEntry(ZipEntry("OEBPS/$href"))
                zip.write(f.readBytes())
                zip.closeEntry()
                manifestItems.add("""<item id="img_${rec.imageKey}" href="$href" media-type="$mime"/>""")
            }

            // 5. Cover XHTML
            if (coverRec != null) {
                val href = "../${imgHrefByKey[coverRec.imageKey]}"
                val w = if (coverRec.width > 0) coverRec.width else 800
                val h = if (coverRec.height > 0) coverRec.height else 1200
                writeTextEntry(zip, "OEBPS/Text/cover.xhtml", coverXhtml(href, w, h))
                manifestItems.add("""<item id="cover" href="Text/cover.xhtml" media-type="application/xhtml+xml"/>""")
                spineItems.add("""<itemref idref="cover"/>""")
                navItems.add("封面" to "Text/cover.xhtml")
            }

            // 6. Chapters
            var chapOutCount = 0
            for (ch in chapters) {
                if (ch.status != "done" || ch.contentPath.isNullOrBlank()) continue
                val f = File(ch.contentPath)
                if (!f.exists()) continue
                val resolved = resolvePlaceholders(f.readText(Charsets.UTF_8), imgHrefByKey)
                if (resolved.isBlank()) continue
                val fileName = "chap_${ch.chapterIndex.toString().padStart(3, '0')}.xhtml"
                writeTextEntry(zip, "OEBPS/Text/$fileName", wrapXhtml(ch.title, resolved))
                val itemId = "chap_${ch.chapterIndex.toString().padStart(3, '0')}"
                manifestItems.add("""<item id="$itemId" href="Text/$fileName" media-type="application/xhtml+xml"/>""")
                spineItems.add("""<itemref idref="$itemId"/>""")
                navItems.add(ch.title to "Text/$fileName")
                chapOutCount++
            }

            if (chapOutCount == 0) {
                throw IllegalStateException("本卷没有可打包的正文章节")
            }

            // 7. toc.ncx
            writeTextEntry(zip, "OEBPS/toc.ncx", buildTocNcx(uid, fullTitle, navItems))
            manifestItems.add("""<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>""")

            // 8. content.opf
            val coverMeta = if (coverRec != null) {
                """<meta name="cover" content="img_${coverRec.imageKey}"/>"""
            } else ""
            val opf = buildString {
                appendLine("""<?xml version="1.0" encoding="utf-8"?>""")
                appendLine("""<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="BookId">""")
                appendLine("""  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/opf">""")
                appendLine("""    <dc:identifier id="BookId">$uid</dc:identifier>""")
                appendLine("""    <dc:title>${FormatUtils.escapeXml(fullTitle)}</dc:title>""")
                appendLine("""    <dc:language>zh-CN</dc:language>""")
                appendLine("""    <dc:creator opf:role="aut">${FormatUtils.escapeXml(book.author.ifBlank { "未知作者" })}</dc:creator>""")
                if (book.publisher.isNotBlank()) {
                    appendLine("""    <dc:publisher>${FormatUtils.escapeXml(book.publisher)}</dc:publisher>""")
                }
                if (book.brief.isNotBlank()) {
                    appendLine("""    <dc:description>${FormatUtils.escapeXml(book.brief)}</dc:description>""")
                }
                if (coverMeta.isNotEmpty()) appendLine("    $coverMeta")
                appendLine("""  </metadata>""")
                appendLine("""  <manifest>""")
                manifestItems.forEach { appendLine("    $it") }
                appendLine("""  </manifest>""")
                appendLine("""  <spine toc="ncx">""")
                spineItems.forEach { appendLine("    $it") }
                appendLine("""  </spine>""")
                appendLine("""</package>""")
            }
            writeTextEntry(zip, "OEBPS/content.opf", opf)

            val outName = FormatUtils.sanitizeFilename("${book.title}-${vol.volumeName}") + ".epub"
            zip.finish()
            val savedPath = OutputSaver.save(context, book.title, outName, "application/epub+zip", baos.toByteArray())
            return EpubBuildResult(savedPath, chapOutCount, readyImages.size)
        }
    }

    private fun resolvePlaceholders(html: String, imgHrefByKey: Map<String, String>): String {
        var out = DEAD_ILLUS_RE.replace(html) { m ->
            val key = m.groupValues[1]
            val href = imgHrefByKey[key]
            if (href != null) """<div class="illus"><img src="../$href" alt="illustration"/></div>""" else ""
        }
        out = DEAD_IMG_RE.replace(out) { m ->
            val key = m.groupValues[1]
            val href = imgHrefByKey[key]
            if (href != null) """<img src="../$href" alt="illustration"/>""" else ""
        }
        out = IMG_PLACEHOLDER_RE.replace(out) { m ->
            val href = imgHrefByKey[m.groupValues[1]]
            if (href != null) "../$href" else ""
        }
        out = out.replace(Regex("""<div class="illus">\s*</div>"""), "")
        return FormatUtils.stripIllegalXmlChars(out).trim()
    }

    private fun writeTextEntry(zip: ZipOutputStream, name: String, content: String) {
        zip.putNextEntry(ZipEntry(name))
        zip.write(content.toByteArray(Charsets.UTF_8))
        zip.closeEntry()
    }

    private fun wrapXhtml(title: String, bodyHtml: String): String {
        val safeTitle = FormatUtils.escapeXml(title)
        return """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN">
<head>
  <title>$safeTitle</title>
  <link rel="stylesheet" type="text/css" href="../Styles/style.css"/>
</head>
<body>
  <h1>$safeTitle</h1>
$bodyHtml
</body>
</html>
"""
    }

    private fun coverXhtml(href: String, w: Int, h: Int): String =
        """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN">
<head><title>Cover</title></head>
<body style="margin:0;padding:0;text-align:center;">
  <div style="text-align:center;padding:0;margin:0;">
    <svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" version="1.1" width="100%" height="100%" viewBox="0 0 $w $h" preserveAspectRatio="xMidYMid meet">
      <image width="$w" height="$h" xlink:href="${FormatUtils.escapeXml(href)}"/>
    </svg>
  </div>
</body>
</html>
"""

    private fun buildTocNcx(uid: String, fullTitle: String, navItems: List<Pair<String, String>>): String = buildString {
        appendLine("""<?xml version="1.0" encoding="utf-8"?>""")
        appendLine("""<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">""")
        appendLine("""  <head>""")
        appendLine("""    <meta name="dtb:uid" content="$uid"/>""")
        appendLine("""    <meta name="dtb:depth" content="1"/>""")
        appendLine("""    <meta name="dtb:totalPageCount" content="0"/>""")
        appendLine("""    <meta name="dtb:maxPageNumber" content="0"/>""")
        appendLine("""  </head>""")
        appendLine("""  <docTitle><text>${FormatUtils.escapeXml(fullTitle)}</text></docTitle>""")
        appendLine("""  <navMap>""")
        navItems.forEachIndexed { idx, (label, src) ->
            appendLine("""    <navPoint id="nav_${idx + 1}" playOrder="${idx + 1}">""")
            appendLine("""      <navLabel><text>${FormatUtils.escapeXml(label)}</text></navLabel>""")
            appendLine("""      <content src="$src"/>""")
            appendLine("""    </navPoint>""")
        }
        appendLine("""  </navMap>""")
        appendLine("""</ncx>""")
    }

    private const val CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""
}
