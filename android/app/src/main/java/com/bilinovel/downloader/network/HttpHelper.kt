package com.bilinovel.downloader.network

import android.graphics.BitmapFactory
import android.webkit.CookieManager
import okhttp3.OkHttpClient
import okhttp3.Request
import java.nio.ByteBuffer
import java.nio.charset.CharacterCodingException
import java.nio.charset.Charset
import java.nio.charset.CodingErrorAction
import java.util.concurrent.TimeUnit

data class HttpTextResponse(
    val code: Int,
    val finalUrl: String,
    val body: String
)

data class NormalizedImage(
    val bytes: ByteArray,
    val ext: String,
    val mimeType: String,
    val width: Int,
    val height: Int
)

object HttpHelper {
    const val DEFAULT_UA =
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"

    val client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .writeTimeout(15, TimeUnit.SECONDS)
        .followRedirects(true)
        .followSslRedirects(true)
        .build()

    fun cookiesFor(url: String): String? =
        runCatching { CookieManager.getInstance().getCookie(url) }.getOrNull()?.takeIf { it.isNotBlank() }

    fun getText(url: String, referer: String, userAgent: String = DEFAULT_UA): HttpTextResponse {
        val reqBuilder = Request.Builder()
            .url(url)
            .header("User-Agent", userAgent)
            .header("Referer", referer)
            .header("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")
            .header("Accept-Language", "zh-CN,zh;q=0.9")
        cookiesFor(url)?.let { reqBuilder.header("Cookie", it) }

        client.newCall(reqBuilder.build()).execute().use { resp ->
            val raw = resp.body?.bytes() ?: ByteArray(0)
            val ct = resp.header("Content-Type")
            val text = decodeBytesSmart(raw, ct)
            return HttpTextResponse(resp.code, resp.request.url.toString(), text)
        }
    }

    fun getImage(url: String, referer: String, userAgent: String = DEFAULT_UA): NormalizedImage {
        val reqBuilder = Request.Builder()
            .url(url)
            .header("User-Agent", userAgent)
            .header("Referer", referer)
            .header("Accept", "image/avif,image/webp,image/png,image/jpeg,*/*;q=0.8")
        cookiesFor(url)?.let { reqBuilder.header("Cookie", it) }

        client.newCall(reqBuilder.build()).execute().use { resp ->
            if (resp.code == 404 || resp.code == 410) {
                throw PermanentImageNotFoundException("源站图片不存在 (HTTP ${resp.code}): $url")
            }
            if (!resp.isSuccessful) {
                throw RuntimeException("HTTP ${resp.code}: $url")
            }
            val raw = resp.body?.bytes() ?: throw RuntimeException("空图片响应: $url")
            return validateImage(raw, url)
        }
    }

    fun isPermanentImageNotFound(errorMessage: String?): Boolean {
        val msg = errorMessage ?: return false
        if (msg.contains("源站图片不存在")) return true
        return Regex("""\bhttp\s+(?:404|410)\b""", RegexOption.IGNORE_CASE).containsMatchIn(msg)
    }

    fun validateImage(raw: ByteArray, url: String): NormalizedImage {
        if (raw.size < 32) throw RuntimeException("图片数据过小 (${raw.size}B): $url")
        val (ext, mime) = detectImageType(raw)
            ?: throw RuntimeException("非有效图片格式 (${raw.size}B): $url")
        val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(raw, 0, raw.size, opts)
        val w = if (opts.outWidth > 0) opts.outWidth else 800
        val h = if (opts.outHeight > 0) opts.outHeight else 1200
        return NormalizedImage(bytes = raw, ext = ext, mimeType = mime, width = w, height = h)
    }

    private fun detectImageType(b: ByteArray): Pair<String, String>? {
        if (b.size >= 3 && b[0] == 0xFF.toByte() && b[1] == 0xD8.toByte() && b[2] == 0xFF.toByte()) {
            return ".jpg" to "image/jpeg"
        }
        if (b.size >= 8 && b[0] == 0x89.toByte() && b[1] == 0x50.toByte() && b[2] == 0x4E.toByte() && b[3] == 0x47.toByte()) {
            return ".png" to "image/png"
        }
        if (b.size >= 6 && b[0] == 'G'.code.toByte() && b[1] == 'I'.code.toByte() && b[2] == 'F'.code.toByte()) {
            return ".gif" to "image/gif"
        }
        if (b.size >= 12 &&
            b[0] == 'R'.code.toByte() && b[1] == 'I'.code.toByte() && b[2] == 'F'.code.toByte() && b[3] == 'F'.code.toByte() &&
            b[8] == 'W'.code.toByte() && b[9] == 'E'.code.toByte() && b[10] == 'B'.code.toByte() && b[11] == 'P'.code.toByte()
        ) {
            return ".webp" to "image/webp"
        }
        return null
    }

    fun decodeBytesSmart(raw: ByteArray, contentType: String?): String {
        val ct = contentType?.lowercase() ?: ""
        val gb18030 = runCatching { Charset.forName("GB18030") }.getOrElse { Charset.forName("GBK") }
        if (ct.contains("utf-8") || ct.contains("utf8")) return String(raw, Charsets.UTF_8)
        if (ct.contains("gb")) return String(raw, gb18030)

        val headLen = minOf(raw.size, 2048)
        val head = String(raw, 0, headLen, Charsets.ISO_8859_1).lowercase()
        if (head.contains("charset=utf-8") || head.contains("charset=\"utf-8\"")) {
            return String(raw, Charsets.UTF_8)
        }
        if (head.contains("charset=gb")) {
            return String(raw, gb18030)
        }

        // No explicit charset: try strict UTF-8 first, then fall back to GB18030
        return try {
            val dec = Charsets.UTF_8.newDecoder()
                .onMalformedInput(CodingErrorAction.REPORT)
                .onUnmappableCharacter(CodingErrorAction.REPORT)
            dec.decode(ByteBuffer.wrap(raw)).toString()
        } catch (_: CharacterCodingException) {
            String(raw, gb18030)
        }
    }
}
