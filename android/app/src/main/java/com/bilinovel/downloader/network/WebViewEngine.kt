package com.bilinovel.downloader.network

import android.annotation.SuppressLint
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.webkit.CookieManager
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import com.bilinovel.downloader.model.WebOverlayState
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONArray
import org.json.JSONObject
import org.json.JSONTokener
import java.io.ByteArrayInputStream
import java.net.URI
import kotlin.random.Random

data class ChapterPageSnapshot(
    val url: String,
    val textContentHtml: String,
    val hasWoff2: Boolean,
    val prevHref: String?,
    val nextHref: String?,
    val pageLinks: List<String>
)

@SuppressLint("SetJavaScriptEnabled")
class WebViewEngine(
    private val context: Context,
    private val onLog: (level: String, message: String) -> Unit
) {
    private val mainHandler = Handler(Looper.getMainLooper())
    private val mutex = Mutex()

    private val _overlayState = MutableStateFlow(WebOverlayState())
    val overlayState: StateFlow<WebOverlayState> = _overlayState.asStateFlow()

    private val _webViewVersion = MutableStateFlow(0)
    val webViewVersion: StateFlow<Int> = _webViewVersion.asStateFlow()

    @Volatile
    var webView: WebView? = null
        private set

    @Volatile
    private var allowFullResources: Boolean = false

    @Volatile
    private var lastHttpStatus: Int? = null

    @Volatile
    private var lastTargetHost: String = ""

    @Volatile
    private var pageLoadDeferred: CompletableDeferred<Unit>? = null

    @Volatile
    private var humanResumeDeferred: CompletableDeferred<Unit>? = null

    @Volatile
    var userAgentString: String = HttpHelper.DEFAULT_UA
        private set

    suspend fun ensureInitialized(): WebView = withContext(Dispatchers.Main) {
        webView?.let { return@withContext it }
        val wv = WebView(context.applicationContext).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.loadsImagesAutomatically = true
            settings.blockNetworkImage = false
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            settings.cacheMode = WebSettings.LOAD_DEFAULT
            this@WebViewEngine.userAgentString = settings.userAgentString

            val cm = CookieManager.getInstance()
            cm.setAcceptCookie(true)
            cm.setAcceptThirdPartyCookies(this, true)

            webViewClient = object : WebViewClient() {
                override fun shouldInterceptRequest(
                    view: WebView?,
                    request: WebResourceRequest?
                ): WebResourceResponse? {
                    val req = request ?: return null
                    val urlStr = req.url.toString().lowercase()
                    if (BLOCKED_URL_PATTERNS.any { urlStr.contains(it) }) {
                        return WebResourceResponse("text/plain", "utf-8", ByteArrayInputStream(ByteArray(0)))
                    }
                    if (!allowFullResources && !req.isForMainFrame) {
                        val isImage = IMAGE_EXTS.any { urlStr.substringBefore('?').endsWith(it) }
                        val isFont = FONT_EXTS.any { urlStr.substringBefore('?').endsWith(it) }
                        if (isImage || isFont) {
                            return WebResourceResponse("text/plain", "utf-8", ByteArrayInputStream(ByteArray(0)))
                        }
                    }
                    return super.shouldInterceptRequest(view, request)
                }

                override fun onReceivedHttpError(
                    view: WebView?,
                    request: WebResourceRequest?,
                    errorResponse: WebResourceResponse?
                ) {
                    if (request?.isForMainFrame == true && errorResponse != null) {
                        lastHttpStatus = errorResponse.statusCode
                    }
                    super.onReceivedHttpError(view, request, errorResponse)
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    CookieManager.getInstance().flush()
                    pageLoadDeferred?.complete(Unit)
                }
            }
        }
        webView = wv
        _webViewVersion.value += 1
        wv
    }

    fun setNightCookie(origin: String) {
        val host = runCatching { URI(origin).host }.getOrNull() ?: return
        val cm = CookieManager.getInstance()
        cm.setCookie(origin, "night=1; domain=$host; path=/")
        cm.flush()
    }

    suspend fun openLoginOverlay(url: String, title: String, message: String) {
        mutex.withLock {
            val wv = ensureInitialized()
            allowFullResources = true
            val resume = CompletableDeferred<Unit>()
            humanResumeDeferred = resume
            _overlayState.value = WebOverlayState(
                visible = true,
                title = title,
                message = message,
                url = url,
                isLogin = true
            )
            withContext(Dispatchers.Main) {
                wv.loadUrl(url)
            }
            resume.await()
            allowFullResources = false
            _overlayState.value = WebOverlayState()
            withContext(Dispatchers.Main) {
                CookieManager.getInstance().flush()
            }
        }
    }

    fun resumeFromOverlay() {
        humanResumeDeferred?.complete(Unit)
        humanResumeDeferred = null
    }

    suspend fun fetchHtml(
        url: String,
        allowHumanPrompt: Boolean,
        minIntervalMs: Long,
        maxIntervalMs: Long,
        maxRetries: Int,
        timeoutMs: Long = 30_000L
    ): String = mutex.withLock {
        val wv = ensureInitialized()
        var attempt = 0
        var autoRlAttempts = 0
        val maxAutoRl = 5
        var humanAttempts = 0
        val maxHuman = 3
        var lastErr: Exception? = null

        while (true) {
            try {
                loadUrlAndWait(wv, url, timeoutMs)
                // Let JS settle briefly (helpful for CF/DOM hydration)
                delay(450L)
                val status = lastHttpStatus
                val title = evalJsString(wv, "document.title")
                val html = evalJsString(wv, "document.documentElement ? document.documentElement.outerHTML : ''")

                if (isPureRateLimit(html, title, status)) {
                    val is1015 = isCf1015(html, title, status)
                    if (autoRlAttempts < maxAutoRl) {
                        autoRlAttempts++
                        val delayMs = cooldownMs(autoRlAttempts, is1015)
                        val label = if (is1015) "Cloudflare Error 1015" else "HTTP ${status ?: 429}"
                        onLog("warning", "站点返回 $label 限流，自动冷却 ${delayMs / 1000.0}s 后重试（第 $autoRlAttempts/$maxAutoRl 次）...")
                        delay(delayMs)
                        continue
                    }
                    val label = if (is1015) "Cloudflare Error 1015" else if (status != null) "HTTP $status" else "限流页"
                    throw RateLimitExhaustedException("站点持续限流 ($label)，已自动冷却重试 $maxAutoRl 次仍未恢复，请稍后续传")
                }

                if (isBlockedOrChallenge(html, title, status)) {
                    if (humanAttempts >= maxHuman) {
                        throw HumanCheckExhaustedException("连续 $maxHuman 次人工验证后仍被拦截 (status=$status, title='$title')")
                    }
                    humanAttempts++
                    handleHumanCheck(wv, url, status, title, allowHumanPrompt)
                    continue
                }

                sleepRandom(minIntervalMs, maxIntervalMs)
                return@withLock html
            } catch (e: RateLimitExhaustedException) {
                throw e
            } catch (e: HumanCheckExhaustedException) {
                throw e
            } catch (e: Exception) {
                lastErr = e
                attempt++
                if (attempt >= maxRetries.coerceAtLeast(1)) break
                val backoff = minOf(15_000L, (1L shl (attempt - 1)) * 1000L + Random.nextLong(500L, 1500L))
                onLog("warning", "页面加载失败 (第 $attempt/$maxRetries 次): $url -> ${e.message}，${backoff / 1000.0}s 后重试")
                delay(backoff)
            }
        }
        throw RuntimeException("多次重试后仍无法加载页面 $url: ${lastErr?.message}")
    }

    suspend fun fetchChapterSnapshot(
        url: String,
        allowHumanPrompt: Boolean,
        minIntervalMs: Long,
        maxIntervalMs: Long,
        maxRetries: Int,
        timeoutMs: Long = 30_000L
    ): ChapterPageSnapshot = mutex.withLock {
        val wv = ensureInitialized()
        var attempt = 0
        var autoRlAttempts = 0
        val maxAutoRl = 5
        var humanAttempts = 0
        val maxHuman = 3
        var lastErr: Exception? = null

        while (true) {
            try {
                loadUrlAndWait(wv, url, timeoutMs)
                // Wait up to 8s for #TextContent to appear
                var snap = JSONObject()
                val deadline = System.currentTimeMillis() + 8000L
                while (System.currentTimeMillis() < deadline) {
                    val raw = evalJsString(wv, EXTRACT_CHAPTER_JS)
                    if (raw.isNotBlank()) {
                        runCatching { JSONObject(raw) }.getOrNull()?.let { snap = it }
                    }
                    if (snap.optBoolean("found", false)) break
                    delay(400L)
                }

                if (!snap.optBoolean("found", false)) {
                    val status = lastHttpStatus
                    val title = snap.optString("title", evalJsString(wv, "document.title"))
                    val fullHtml = snap.optString("fullHtml", evalJsString(wv, "document.documentElement ? document.documentElement.outerHTML : ''"))
                    if (isPureRateLimit(fullHtml, title, status)) {
                        val is1015 = isCf1015(fullHtml, title, status)
                        if (autoRlAttempts < maxAutoRl) {
                            autoRlAttempts++
                            val delayMs = cooldownMs(autoRlAttempts, is1015)
                            val label = if (is1015) "Cloudflare Error 1015" else "HTTP ${status ?: 429}"
                            onLog("warning", "站点返回 $label 限流，自动冷却 ${delayMs / 1000.0}s 后重试（第 $autoRlAttempts/$maxAutoRl 次）...")
                            delay(delayMs)
                            continue
                        }
                        val label = if (is1015) "Cloudflare Error 1015" else if (status != null) "HTTP $status" else "限流页"
                        throw RateLimitExhaustedException("站点持续限流 ($label)，已自动冷却重试 $maxAutoRl 次仍未恢复，请稍后续传")
                    }
                    if (isBlockedOrChallenge(fullHtml, title, status)) {
                        if (humanAttempts >= maxHuman) {
                            throw HumanCheckExhaustedException("连续 $maxHuman 次人工验证后仍被拦截 (status=$status, title='$title')")
                        }
                        humanAttempts++
                        handleHumanCheck(wv, url, status, title, allowHumanPrompt)
                        continue
                    }
                    throw RuntimeException("未找到正文容器 (#TextContent), title='$title'")
                }

                val links = mutableListOf<String>()
                val arr: JSONArray? = snap.optJSONArray("pageLinks")
                if (arr != null) {
                    for (i in 0 until arr.length()) {
                        val v = arr.optString(i)
                        if (v.isNotBlank()) links.add(v)
                    }
                }
                sleepRandom(minIntervalMs, maxIntervalMs)
                return@withLock ChapterPageSnapshot(
                    url = url,
                    textContentHtml = snap.optString("textContentHtml", ""),
                    hasWoff2 = snap.optBoolean("hasWoff2", false),
                    prevHref = snap.optString("prevHref").takeIf { it.isNotBlank() && it != "null" },
                    nextHref = snap.optString("nextHref").takeIf { it.isNotBlank() && it != "null" },
                    pageLinks = links
                )
            } catch (e: RateLimitExhaustedException) {
                throw e
            } catch (e: HumanCheckExhaustedException) {
                throw e
            } catch (e: Exception) {
                lastErr = e
                attempt++
                if (attempt >= maxRetries.coerceAtLeast(1)) break
                val backoff = minOf(15_000L, (1L shl (attempt - 1)) * 1000L + Random.nextLong(500L, 1500L))
                onLog("warning", "正文页抓取失败 (第 $attempt/$maxRetries 次): $url -> ${e.message}，${backoff / 1000.0}s 后重试")
                delay(backoff)
            }
        }
        throw RuntimeException("多次重试后仍无法加载正文页 $url: ${lastErr?.message}")
    }

    private suspend fun handleHumanCheck(
        wv: WebView,
        url: String,
        status: Int?,
        title: String,
        allowHumanPrompt: Boolean
    ) {
        val diag = if (status != null || title.isNotBlank()) " (status=$status, title='$title')" else ""
        if (!allowHumanPrompt) {
            val msg = "访问 $url 时遇到站点校验或访问受限页面$diag。当前模式未启用人工验证弹窗，已停止本次请求，请稍后重试或通过登录窗口刷新会话。"
            onLog("warning", msg)
            throw HumanCheckExhaustedException(msg)
        }
        val msg = "访问 $url 时遇到站点校验或限流页面$diag。请在弹出的页面中完成验证后点击「继续」。"
        onLog("warning", msg)
        allowFullResources = true
        val resume = CompletableDeferred<Unit>()
        humanResumeDeferred = resume
        _overlayState.value = WebOverlayState(
            visible = true,
            title = "需要手动完成验证",
            message = msg,
            url = url,
            isLogin = false
        )
        withContext(Dispatchers.Main) {
            wv.reload()
        }
        try {
            resume.await()
        } finally {
            allowFullResources = false
            _overlayState.value = WebOverlayState()
            withContext(Dispatchers.Main) {
                CookieManager.getInstance().flush()
            }
        }
    }

    private suspend fun loadUrlAndWait(wv: WebView, url: String, timeoutMs: Long) {
        val def = CompletableDeferred<Unit>()
        lastHttpStatus = null
        lastTargetHost = runCatching { URI(url).host }.getOrNull() ?: ""
        pageLoadDeferred = def
        withContext(Dispatchers.Main) {
            wv.loadUrl(url)
        }
        withTimeoutOrNull(timeoutMs) {
            def.await()
        }
        pageLoadDeferred = null
    }

    private suspend fun evalJsString(wv: WebView, script: String): String = withContext(Dispatchers.Main) {
        val def = CompletableDeferred<String>()
        wv.evaluateJavascript(script) { value ->
            val decoded = if (value == null || value == "null") {
                ""
            } else {
                runCatching {
                    val parsed = JSONTokener(value).nextValue()
                    when (parsed) {
                        is String -> parsed
                        null -> ""
                        else -> value
                    }
                }.getOrDefault(value)
            }
            def.complete(decoded)
        }
        withTimeoutOrNull(10_000L) { def.await() } ?: ""
    }

    private suspend fun sleepRandom(minMs: Long, maxMs: Long) {
        val lo = minMs.coerceAtLeast(0L)
        val hi = maxMs.coerceAtLeast(lo)
        if (hi > 0L) {
            val ms = if (hi == lo) lo else Random.nextLong(lo, hi + 1L)
            delay(ms)
        }
    }

    private fun cooldownMs(attempt: Int, isCf1015: Boolean): Long {
        val schedule = if (isCf1015) {
            longArrayOf(10_000L, 18_000L, 26_000L, 35_000L, 40_000L)
        } else {
            longArrayOf(5_000L, 10_000L, 15_000L, 20_000L, 25_000L)
        }
        val base = schedule[(attempt - 1).coerceIn(0, schedule.lastIndex)]
        val jitter = if (isCf1015) Random.nextLong(500L, 2000L) else Random.nextLong(500L, 1500L)
        return base + jitter
    }

    fun isCf1015(html: String, title: String, status: Int?): Boolean {
        val sample = if (status == 429 || status == 503) html else html.take(16_000)
        val combined = "$title\n$sample"
        return combined.contains("Error 1015") || combined.contains("You are being rate limited")
    }

    fun isPureRateLimit(html: String, title: String, status: Int?): Boolean {
        val sample = if (status == 429 || status == 503) html else html.take(16_000)
        val combined = "$title\n$sample"
        if (RATE_LIMIT_MARKERS.any { combined.contains(it) }) return true
        if (hasChallengeMarker(html, title)) return false
        return status == 429 || status == 503
    }

    private fun hasChallengeMarker(html: String, title: String): Boolean {
        val combined = "$title\n${html.take(16_000)}"
        return CHALLENGE_MARKERS.any { combined.contains(it) }
    }

    private fun isBlockedOrChallenge(html: String, title: String, status: Int?): Boolean {
        if (status in BLOCK_STATUSES) return true
        val combined = "$title\n${html.take(16_000)}"
        return VERIFICATION_MARKERS.any { combined.contains(it) }
    }

    fun destroy() {
        mainHandler.post {
            runCatching { webView?.destroy() }
            webView = null
        }
    }

    companion object {
        private val BLOCK_STATUSES = setOf(403, 429, 503, 520, 521, 522, 525)
        private val BLOCKED_URL_PATTERNS = listOf(
            "googlesyndication", "doubleclick", "google-analytics", "googletagmanager",
            "hm.baidu.com", "cnzz.com", "umeng.com", "pagead2."
        )
        private val IMAGE_EXTS = listOf(".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp", ".svg")
        private val FONT_EXTS = listOf(".woff", ".woff2", ".ttf", ".otf")

        private val CHALLENGE_MARKERS = listOf(
            "Access denied",
            "Just a moment...",
            "Attention Required! | Cloudflare",
            "challenge-platform",
            "Checking if the site connection is secure",
            "请完成安全验证"
        )
        private val RATE_LIMIT_MARKERS = listOf(
            "429 Too Many Requests",
            "Error 1015",
            "You are being rate limited"
        )
        private val VERIFICATION_MARKERS = CHALLENGE_MARKERS + RATE_LIMIT_MARKERS + listOf(
            "Cloudflare Ray ID",
            "Error 521"
        )

        private val EXTRACT_CHAPTER_JS = """
            (function() {
                const content = document.querySelector('#TextContent');
                if (!content) {
                    return JSON.stringify({
                        found: false,
                        title: document.title || '',
                        fullHtml: document.documentElement ? document.documentElement.outerHTML : ''
                    });
                }
                const clone = content.cloneNode(true);
                const livePs = content.querySelectorAll('p');
                const clonePs = clone.querySelectorAll('p');
                const removeIdx = [];
                for (let i = 0; i < livePs.length && i < clonePs.length; i++) {
                    const st = window.getComputedStyle(livePs[i]);
                    if (!st) continue;
                    if (st.position === 'absolute') {
                        removeIdx.push(i);
                        continue;
                    }
                    const ff = (st.fontFamily || '').toLowerCase();
                    if (ff.includes('read')) {
                        clonePs[i].setAttribute('data-woff2', '1');
                    }
                }
                for (let j = removeIdx.length - 1; j >= 0; j--) {
                    clonePs[removeIdx[j]].remove();
                }
                let prevHref = null;
                let nextHref = null;
                if (typeof window.ReadParams === 'object' && window.ReadParams) {
                    if (window.ReadParams.url_previous && !String(window.ReadParams.url_previous).includes('javascript')) {
                        prevHref = String(window.ReadParams.url_previous);
                    }
                    if (window.ReadParams.url_next && !String(window.ReadParams.url_next).includes('javascript')) {
                        nextHref = String(window.ReadParams.url_next);
                    }
                }
                const scan = (nodes, exact) => {
                    const pe = ['上一页', '上一頁', '上一章'];
                    const ne = ['下一页', '下一頁', '下一章'];
                    for (const a of nodes) {
                        const txt = (a.textContent || '').trim();
                        const href = a.getAttribute('href');
                        if (!href || href.includes('javascript')) continue;
                        const mp = exact ? pe.includes(txt) : pe.some(k => txt.includes(k));
                        const mn = exact ? ne.includes(txt) : ne.some(k => txt.includes(k));
                        if (!prevHref && mp) prevHref = href;
                        if (!nextHref && mn) nextHref = href;
                    }
                };
                scan(document.querySelectorAll('.mlfy_page a, #footlink a, .read-page a'), false);
                if (!prevHref || !nextHref) scan(document.querySelectorAll('a[href]'), true);
                const fullHtml = document.documentElement ? document.documentElement.outerHTML : '';
                return JSON.stringify({
                    found: true,
                    title: document.title || '',
                    textContentHtml: clone.outerHTML,
                    hasWoff2: fullHtml.includes('woff2'),
                    prevHref: prevHref,
                    nextHref: nextHref,
                    pageLinks: Array.from(document.querySelectorAll('a[href]')).map(a => a.getAttribute('href') || '')
                });
            })();
        """.trimIndent()
    }
}
