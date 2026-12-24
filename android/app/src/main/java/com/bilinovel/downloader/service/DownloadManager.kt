package com.bilinovel.downloader.service

import android.content.Context
import com.bilinovel.downloader.data.AppSettings
import com.bilinovel.downloader.data.AtomicFiles
import com.bilinovel.downloader.data.BookshelfStore
import com.bilinovel.downloader.data.StateStore
import com.bilinovel.downloader.export.EpubBuilder
import com.bilinovel.downloader.export.TxtExporter
import com.bilinovel.downloader.model.BookCatalog
import com.bilinovel.downloader.model.BookKey
import com.bilinovel.downloader.model.BookshelfBook
import com.bilinovel.downloader.model.CachedVolumeSummary
import com.bilinovel.downloader.model.DownloadJob
import com.bilinovel.downloader.model.DownloadProgress
import com.bilinovel.downloader.model.ExportFormat
import com.bilinovel.downloader.model.LogEntry
import com.bilinovel.downloader.model.NovelSource
import com.bilinovel.downloader.model.WebOverlayState
import com.bilinovel.downloader.network.CopyrightRemovedException
import com.bilinovel.downloader.network.HttpHelper
import com.bilinovel.downloader.network.LoginRequiredException
import com.bilinovel.downloader.network.PermanentImageNotFoundException
import com.bilinovel.downloader.network.WebViewEngine
import com.bilinovel.downloader.parser.BiliNovelParser
import com.bilinovel.downloader.parser.TextCleaner
import com.bilinovel.downloader.parser.Wenku8Parser
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import java.io.File
import java.net.URI
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import kotlin.random.Random

class DownloadManager(private val context: Context) {
    val settings = AppSettings(context)
    val store = StateStore(context)
    val bookshelf = BookshelfStore(context)
    val cleaner = TextCleaner(context)
    val webEngine = WebViewEngine(context, onLog = ::log)

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val scraperMutex = Mutex()
    private val timeFmt = SimpleDateFormat("HH:mm:ss", Locale.getDefault())

    private val _progress = MutableStateFlow(DownloadProgress())
    val progress: StateFlow<DownloadProgress> = _progress.asStateFlow()

    private val _logs = MutableStateFlow<List<LogEntry>>(emptyList())
    val logs: StateFlow<List<LogEntry>> = _logs.asStateFlow()

    private val _catalog = MutableStateFlow<BookCatalog?>(null)
    val catalog: StateFlow<BookCatalog?> = _catalog.asStateFlow()

    private val _querying = MutableStateFlow(false)
    val querying: StateFlow<Boolean> = _querying.asStateFlow()

    private val _cachedVolumes = MutableStateFlow<List<CachedVolumeSummary>>(emptyList())
    val cachedVolumes: StateFlow<List<CachedVolumeSummary>> = _cachedVolumes.asStateFlow()

    private val _queue = MutableStateFlow<List<DownloadJob>>(emptyList())
    val queue: StateFlow<List<DownloadJob>> = _queue.asStateFlow()

    private val _reports = MutableStateFlow<List<String>>(emptyList())
    val reports: StateFlow<List<String>> = _reports.asStateFlow()

    val overlayState: StateFlow<WebOverlayState> = webEngine.overlayState

    @Volatile
    private var paused = false
    @Volatile
    private var cancelled = false
    @Volatile
    private var activeVolume: Pair<String, Int>? = null
    @Volatile
    private var remainingVolsInCurrentJob: MutableSet<Pair<String, Int>>? = null
    @Volatile
    private var runnerJob: Job? = null
    @Volatile
    private var lastWenkuDispatchMs = 0L

    private val wenkuDispatchMutex = Mutex()
    private val catalogCache = ConcurrentHashMap<Triple<NovelSource, String, String>, Pair<Long, BookCatalog>>()
    private val catalogTtlMs = 5 * 60 * 1000L

    init {
        refreshCacheList()
    }

    fun log(level: String, message: String) {
        val ts = synchronized(timeFmt) { timeFmt.format(Date()) }
        val entry = LogEntry(ts, level, message)
        val cur = _logs.value
        _logs.value = if (cur.size >= 300) cur.drop(cur.size - 299) + entry else cur + entry
    }

    fun clearLogs() {
        _logs.value = emptyList()
    }

    fun refreshCacheList() {
        _cachedVolumes.value = store.listCachedVolumes(settings.current.activeSource)
    }

    fun switchSource(source: NovelSource) {
        if (settings.current.activeSource == source) return
        settings.update { it.copy(activeSource = source) }
        _catalog.value = null
        refreshCacheList()
    }

    fun queryCatalog(rawBookId: String, source: NovelSource = settings.current.activeSource) {
        if (_progress.value.running) {
            log("warning", "当前有下载任务正在运行，请等待完成或取消后再查询目录")
            return
        }
        val cleanId = rawBookId.trim()
        if (cleanId.isEmpty() || !cleanId.all { it.isDigit() }) {
            log("error", "请输入纯数字书号")
            return
        }
        scope.launch {
            _querying.value = true
            try {
                val bookKey = BookKey.make(source, cleanId)
                val cat = scraperMutex.withLock { fetchCatalogInternal(bookKey) }
                _catalog.value = cat
                if (cat.copyrightRemoved) {
                    log("warning", "《${cat.title}》在源站因版权问题已下架")
                } else {
                    log("info", "查询完成：《${cat.title}》，共 ${cat.volumes.size} 卷")
                }
            } catch (e: Exception) {
                log("error", "查询目录失败: ${e.message}")
            } finally {
                _querying.value = false
            }
        }
    }

    fun addCurrentCatalogToBookshelf() {
        val cat = _catalog.value ?: return
        bookshelf.upsert(
            bookKey = cat.bookKey,
            title = cat.title,
            author = cat.author,
            publisher = cat.publisher,
            coverUrl = cat.coverUrl,
            latestVolumeCount = cat.volumes.size
        )
        log("info", "已加入书架：《${cat.title}》")
    }

    fun removeFromBookshelf(bookKey: String) {
        bookshelf.remove(bookKey)
        log("info", "已从书架移除记录（本地已导出文件保留）")
    }

    fun checkBookshelfUpdates(source: NovelSource = settings.current.activeSource) {
        if (_progress.value.running) {
            log("warning", "下载运行中，请先等待任务完成")
            return
        }
        scope.launch {
            val books = bookshelf.listForSource(source)
            if (books.isEmpty()) {
                log("info", "当前站点书架为空")
                return@launch
            }
            log("info", "开始检查 ${books.size} 本书架书籍更新...")
            for (b in books) {
                try {
                    val cat = scraperMutex.withLock { fetchCatalogInternal(b.bookKey) }
                    bookshelf.upsert(
                        bookKey = b.bookKey,
                        title = cat.title,
                        author = cat.author,
                        publisher = cat.publisher,
                        coverUrl = cat.coverUrl,
                        latestVolumeCount = cat.volumes.size
                    )
                    log("info", "《${cat.title}》最新共 ${cat.volumes.size} 卷")
                } catch (e: Exception) {
                    log("warning", "检查《${b.title}》失败: ${e.message}")
                }
            }
            log("info", "书架更新检查完成")
        }
    }

    fun openWenku8Login() {
        val origin = settings.current.originFor(NovelSource.WENKU8)
        scope.launch {
            log("info", "正在打开轻小说文库登录窗口...")
            webEngine.openLoginOverlay(
                url = "$origin/login.php",
                title = "登录轻小说文库",
                message = "请在下方页面登录账号（建议勾选记住登录），完成后点击「完成并继续」。"
            )
            log("info", "已保存当前 WebView 登录 Cookie")
        }
    }

    fun resumeWebOverlay() {
        webEngine.resumeFromOverlay()
    }

    fun enqueueDownload(bookKey: String, volumesSpec: String) {
        if (!BookKey.isValid(bookKey)) {
            log("error", "无效书号: $bookKey")
            return
        }
        val source = BookKey.sourceOf(bookKey)
        val job = DownloadJob(
            id = UUID.randomUUID().toString().take(8),
            bookKey = bookKey,
            source = source,
            volumesSpec = volumesSpec.trim()
        )
        _queue.value = _queue.value + job
        log("info", "已加入队列: ${source.label} #$bookKey (卷: ${job.volumesSpec})")
        if (!_progress.value.running) {
            startRunner()
        }
    }

    fun removeQueuedJob(jobId: String) {
        _queue.value = _queue.value.filterNot { it.id == jobId }
    }

    fun togglePause() {
        if (!_progress.value.running) return
        paused = !paused
        _progress.value = _progress.value.copy(paused = paused, message = if (paused) "已暂停" else "继续下载中...")
        log("info", if (paused) "下载已暂停" else "下载已恢复")
    }

    fun cancelDownload() {
        cancelled = true
        paused = false
        webEngine.resumeFromOverlay()
        log("warning", "正在取消当前下载任务...")
    }

    fun deleteCachedVolume(bookKey: String, volumeIndex: Int) {
        val target = bookKey to volumeIndex
        if (isProtected(target)) {
            log("warning", "该分卷正在下载或排队中，暂不可删除")
            return
        }
        scope.launch {
            store.deleteVolume(bookKey, volumeIndex)
            refreshCacheList()
            log("info", "已删除缓存: $bookKey 第 $volumeIndex 卷")
        }
    }

    fun deleteCompletedCache(source: NovelSource = settings.current.activeSource) {
        scope.launch {
            val n = store.deleteCompleted(source, getProtectedVolumes())
            refreshCacheList()
            log("info", "已清理 $n 个已完成分卷缓存")
        }
    }

    fun clearAllCache(source: NovelSource = settings.current.activeSource) {
        scope.launch {
            val n = store.clearAll(source, getProtectedVolumes())
            refreshCacheList()
            log("info", "已清理 $n 个分卷缓存")
        }
    }

    fun repackCachedVolume(bookKey: String, volumeIndex: Int) {
        if (activeVolume == (bookKey to volumeIndex)) {
            log("warning", "该分卷正在下载中，请稍候重打包")
            return
        }
        scope.launch {
            try {
                val res = EpubBuilder.buildVolume(context, store, bookKey, volumeIndex, allowIncomplete = false)
                store.setVolumeStatus(bookKey, volumeIndex, "done", null)
                bookshelf.markVolumeDownloaded(bookKey, volumeIndex)
                refreshCacheList()
                val msg = "EPUB 重打包成功: ${res.displayPath} (${res.chapterCount} 章, ${res.imageCount} 图)"
                _reports.value = (listOf(msg) + _reports.value).take(20)
                log("info", msg)
            } catch (e: Exception) {
                log("error", "EPUB 重打包失败: ${e.message}")
            }
        }
    }

    fun exportTxtFromCache(bookKey: String, volumeIndex: Int) {
        if (activeVolume == (bookKey to volumeIndex)) {
            log("warning", "该分卷正在下载中，请稍候导出 TXT")
            return
        }
        scope.launch {
            try {
                val res = TxtExporter.buildVolume(context, store, bookKey, volumeIndex, allowIncomplete = true)
                val msg = "TXT 导出成功: ${res.displayPath} (${res.chapterCount} 章, ${res.charCount} 字)"
                _reports.value = (listOf(msg) + _reports.value).take(20)
                log("info", msg)
            } catch (e: Exception) {
                log("error", "TXT 导出失败: ${e.message}")
            }
        }
    }

    private fun getProtectedVolumes(): Set<Pair<String, Int>> {
        if (!_progress.value.running) return emptySet()
        val set = mutableSetOf<Pair<String, Int>>()
        activeVolume?.let { set.add(it) }
        remainingVolsInCurrentJob?.let { set.addAll(it) }
        for (j in _queue.value) {
            for (v in com.bilinovel.downloader.model.FormatUtils.parseVolumeSpec(j.volumesSpec)) {
                set.add(j.bookKey to v)
            }
        }
        return set
    }

    private fun isProtected(target: Pair<String, Int>): Boolean = target in getProtectedVolumes()

    private fun startRunner() {
        cancelled = false
        paused = false
        _progress.value = DownloadProgress(running = true, stage = "init", message = "正在启动...")
        DownloadForegroundService.start(context)

        runnerJob = scope.launch {
            try {
                while (!cancelled) {
                    val job = _queue.value.firstOrNull() ?: break
                    _queue.value = _queue.value.drop(1)
                    try {
                        scraperMutex.withLock {
                            processJob(job)
                        }
                    } catch (e: CancellationException) {
                        throw e
                    } catch (e: Exception) {
                        log("error", "任务失败 (${job.bookKey} 卷 ${job.volumesSpec}): ${e.message}")
                    }
                }
            } finally {
                activeVolume = null
                remainingVolsInCurrentJob = null
                _progress.value = DownloadProgress(
                    running = false,
                    paused = false,
                    stage = if (cancelled) "cancelled" else "done",
                    message = if (cancelled) "任务已取消" else "队列已处理完成"
                )
                refreshCacheList()
                DownloadForegroundService.stop(context)
            }
        }
    }

    private suspend fun processJob(job: DownloadJob) {
        val cat = fetchCatalogInternal(job.bookKey)
        if (cat.copyrightRemoved) {
            throw CopyrightRemovedException("《${cat.title}》在源站因版权问题已下架，无法下载")
        }
        if (bookshelf.get(job.bookKey) != null) {
            bookshelf.upsert(cat.bookKey, cat.title, cat.author, cat.publisher, cat.coverUrl, cat.volumes.size)
        }
        val vols = com.bilinovel.downloader.model.FormatUtils.parseVolumeSpec(job.volumesSpec, cat.volumes.size)
        if (vols.isEmpty()) throw IllegalArgumentException("无有效卷号: ${job.volumesSpec}")

        val remSet = ConcurrentHashMap.newKeySet<Pair<String, Int>>()
        vols.forEach { remSet.add(job.bookKey to it) }
        remainingVolsInCurrentJob = remSet

        for (volIdx in vols) {
            if (cancelled) break
            activeVolume = job.bookKey to volIdx
            try {
                downloadVolume(cat, volIdx)
            } finally {
                activeVolume = null
                remSet.remove(job.bookKey to volIdx)
                refreshCacheList()
            }
        }
    }

    private suspend fun fetchCatalogInternal(bookKey: String): BookCatalog {
        val (source, rawId) = BookKey.split(bookKey)
        val origin = settings.current.originFor(source)
        val cacheKey = Triple(source, origin, bookKey)
        catalogCache[cacheKey]?.let { (ts, cat) ->
            if (System.currentTimeMillis() - ts <= catalogTtlMs) {
                log("info", "命中目录缓存: 《${cat.title}》")
                return cat
            }
        }
        val cat = if (source == NovelSource.WENKU8) {
            fetchWenku8Catalog(rawId, origin)
        } else {
            fetchBiliCatalog(rawId, origin)
        }
        store.upsertBook(cat.bookKey, cat.title, cat.author, cat.publisher, cat.brief, cat.tags, cat.coverUrl)
        catalogCache[cacheKey] = System.currentTimeMillis() to cat
        return cat
    }

    private suspend fun fetchBiliCatalog(rawId: String, origin: String): BookCatalog {
        webEngine.setNightCookie(origin)
        val s = settings.current
        val mainUrl = "$origin/novel/$rawId.html"
        val cataUrl = "$origin/novel/$rawId/catalog"
        log("info", "[哔哩] 获取书籍信息: $mainUrl")
        val mainHtml = webEngine.fetchHtml(mainUrl, allowHumanPrompt = true, s.minIntervalMs, s.maxIntervalMs, s.maxRetries)
        log("info", "[哔哩] 获取目录: $cataUrl")
        val cataHtml = webEngine.fetchHtml(cataUrl, allowHumanPrompt = true, s.minIntervalMs, s.maxIntervalMs, s.maxRetries)
        return BiliNovelParser.buildCatalog(rawId, origin, mainHtml, cataHtml)
    }

    private suspend fun fetchWenku8Catalog(rawId: String, origin: String): BookCatalog {
        val bucket = rawId.toInt() / 1000
        val mainUrl = "$origin/book/$rawId.htm"
        val cataUrl = "$origin/novel/$bucket/$rawId/index.htm"
        log("info", "[文库] 获取书籍信息: $mainUrl")
        val mainHtml = fetchWenku8Html(mainUrl)
        if (Wenku8Parser.isLoginRequired(mainHtml, mainUrl)) {
            throw LoginRequiredException("轻小说文库要求登录，请先在「设置 → 登录轻小说文库」中登录")
        }
        val meta = Wenku8Parser.parseBookMeta(mainHtml, origin)
        var cataHtml: String? = null
        if (!meta.copyrightRemoved) {
            log("info", "[文库] 获取目录: $cataUrl")
            cataHtml = fetchWenku8Html(cataUrl)
            if (Wenku8Parser.isLoginRequired(cataHtml, cataUrl)) {
                throw LoginRequiredException("轻小说文库要求登录才能查看目录")
            }
        }
        return Wenku8Parser.buildCatalog(rawId, origin, mainHtml, cataHtml, cataUrl)
    }

    private suspend fun staggerWenku8() {
        wenkuDispatchMutex.withLock {
            val now = System.currentTimeMillis()
            val gap = Random.nextLong(900L, 1500L)
            val waitMs = (lastWenkuDispatchMs + gap) - now
            if (waitMs > 0) delay(waitMs)
            lastWenkuDispatchMs = System.currentTimeMillis()
        }
    }

    @Volatile
    private var wenkuPreferWebView = false

    private suspend fun fetchWenku8Html(url: String): String {
        staggerWenku8()
        val s = settings.current
        val origin = s.originFor(NovelSource.WENKU8)
        if (!wenkuPreferWebView) {
            try {
                val resp = HttpHelper.getText(url, referer = "$origin/", userAgent = webEngine.userAgentString)
                if (resp.code in setOf(403, 429, 503)) {
                    wenkuPreferWebView = true
                    throw RuntimeException("HTTP ${resp.code}")
                }
                if (resp.code !in 200..299) {
                    throw RuntimeException("HTTP ${resp.code}")
                }
                if (Wenku8Parser.hasVerificationMarker(resp.body)) {
                    wenkuPreferWebView = true
                    throw RuntimeException("遇到站点验证页面")
                }
                if (Wenku8Parser.isLoginRequired(resp.body, resp.finalUrl)) {
                    wenkuPreferWebView = true
                    throw RuntimeException("直连命中登录页，切换 WebView 复用 Cookie")
                }
                return resp.body
            } catch (e: Exception) {
                log("warning", "文库直连失败 (${e.message})，切换内嵌 WebView: $url")
            }
        }
        return webEngine.fetchHtml(
            url = url,
            allowHumanPrompt = false,
            minIntervalMs = s.minIntervalMs,
            maxIntervalMs = s.maxIntervalMs,
            maxRetries = s.maxRetries
        )
    }

    private suspend fun downloadVolume(cat: BookCatalog, volumeIndex: Int) {
        val vol = cat.volumes[volumeIndex - 1]
        val s = settings.current
        val origin = s.originFor(cat.source)
        val wantEpub = s.exportFormat == ExportFormat.EPUB || s.exportFormat == ExportFormat.BOTH
        val wantTxt = s.exportFormat == ExportFormat.TXT || s.exportFormat == ExportFormat.BOTH
        val skipImages = !wantEpub

        val exactNames = setOf("插图", "插圖", "彩页", "彩頁")
        val colorTitle = vol.chapters.firstOrNull { it.title in exactNames }?.title
            ?: vol.chapters.firstOrNull { c -> exactNames.any { c.title.contains(it) } }?.title
            ?: ""

        // Always ensure book row exists (protects against cache clear while catalog cached in memory)
        store.upsertBook(cat.bookKey, cat.title, cat.author, cat.publisher, cat.brief, cat.tags, cat.coverUrl)
        store.upsertVolume(cat.bookKey, volumeIndex, vol.volumeName, colorTitle, "downloading")

        if (wantEpub && store.isVolumeTxtOnly(cat.bookKey, volumeIndex)) {
            log("info", "检测到本卷上次为仅 TXT 模式，重置章节以补全插图与封面...")
            store.resetVolumeChapters(cat.bookKey, volumeIndex)
        } else if (skipImages) {
            store.setVolumeTxtOnly(cat.bookKey, volumeIndex, true)
        }

        vol.chapters.forEachIndexed { idx, ch ->
            store.ensureChapter(cat.bookKey, volumeIndex, idx, ch.title, ch.url)
        }

        val chaptersDir = store.chaptersDir(cat.bookKey, volumeIndex)
        val records = store.getChapters(cat.bookKey, volumeIndex)
        val totalChaps = records.size
        var firstImageSeen = false

        val modeLabel = if (skipImages) "仅 TXT（跳过插图）" else if (wantTxt) "EPUB + TXT" else "EPUB"
        log("info", "开始下载《${cat.title} - ${vol.volumeName}》共 $totalChaps 章 [$modeLabel]")

        for ((idx, rec) in records.withIndex()) {
            waitIfPaused()
            if (cancelled) return

            updateProgress("chapters", idx, totalChaps, "正在抓取: ${rec.title}", cat.title, vol.volumeName)
            val recPath = rec.contentPath
            if (rec.status == "done" && !recPath.isNullOrBlank() && File(recPath).exists()) {
                log("info", "[跳过已缓存] (${idx + 1}/$totalChaps) ${rec.title}")
                continue
            }

            try {
                val isColor = colorTitle.isNotEmpty() && rec.title == colorTitle
                if (skipImages && isColor) {
                    val dest = File(chaptersDir, "${idx.toString().padStart(3, '0')}.html")
                    AtomicFiles.writeText(dest, "")
                    store.markChapterDone(cat.bookKey, volumeIndex, idx, dest.absolutePath, 1)
                    continue
                }

                val regImg: ((String) -> String)? = if (skipImages) null else { url ->
                    if (isColor && !firstImageSeen) {
                        firstImageSeen = true
                        store.registerImage(cat.bookKey, volumeIndex, url, preferredKey = "000")
                    } else {
                        store.registerImage(cat.bookKey, volumeIndex, url)
                    }
                }

                if (cat.source == NovelSource.WENKU8) {
                    log("info", "  [文库] 抓取 (${idx + 1}/$totalChaps) ${rec.title}")
                    val html = fetchWenku8Html(rec.url)
                    val cleaned = Wenku8Parser.cleanChapterHtml(html, rec.url, regImg)
                    val dest = File(chaptersDir, "${idx.toString().padStart(3, '0')}.html")
                    AtomicFiles.writeText(dest, cleaned)
                    store.markChapterDone(cat.bookKey, volumeIndex, idx, dest.absolutePath, 1)
                } else {
                    log("info", "  [哔哩] 抓取 (${idx + 1}/$totalChaps) ${rec.title}")
                    val (combinedHtml, pageCount) = fetchBiliChapterMultiPage(rec.url, origin, regImg)
                    val dest = File(chaptersDir, "${idx.toString().padStart(3, '0')}.html")
                    AtomicFiles.writeText(dest, combinedHtml)
                    store.markChapterDone(cat.bookKey, volumeIndex, idx, dest.absolutePath, pageCount)
                }
            } catch (e: Exception) {
                store.markChapterFailed(cat.bookKey, volumeIndex, idx, e.message ?: e.javaClass.simpleName)
                log("error", "章节失败 (${idx + 1}/$totalChaps) ${rec.title}: ${e.message}")
            }
        }

        if (cancelled) return

        // Register cover image if no color chapter exists
        if (!skipImages && colorTitle.isEmpty() && !cat.coverUrl.isNullOrBlank()) {
            store.registerImage(cat.bookKey, volumeIndex, cat.coverUrl, preferredKey = "000")
        }

        // Download images
        var hadOnly404Images = false
        if (!skipImages) {
            val allImgs = store.getImages(cat.bookKey, volumeIndex)
            val pendingImgs = allImgs.filter {
                val p = it.localPath
                it.status != "done" || p.isNullOrBlank() || !File(p).exists()
            }
            if (pendingImgs.isNotEmpty()) {
                log("info", "开始下载 ${pendingImgs.size} 张插图...")
                val imgDir = store.imagesDir(cat.bookKey, volumeIndex)
                val sem = Semaphore(s.imageConcurrency.coerceIn(1, 4))
                val doneCount = java.util.concurrent.atomic.AtomicInteger(0)

                coroutineScope {
                    pendingImgs.map { img ->
                        async {
                            sem.withPermit {
                                waitIfPaused()
                                if (cancelled) return@withPermit
                                downloadSingleImage(cat.bookKey, volumeIndex, img.imageKey, img.url, origin, imgDir)
                                val d = doneCount.incrementAndGet()
                                updateProgress("images", d, pendingImgs.size, "插图 $d/${pendingImgs.size}", cat.title, vol.volumeName)
                            }
                        }
                    }.awaitAll()
                }
            }

            // Cover 404 fallback
            val curImgs = store.getImages(cat.bookKey, volumeIndex)
            val cover000 = curImgs.firstOrNull { it.imageKey == "000" }
            if ((cover000 == null || cover000.status != "done") && !cat.coverUrl.isNullOrBlank()) {
                val alreadyDead = curImgs.any {
                    it.url == cat.coverUrl && it.status == "failed" && HttpHelper.isPermanentImageNotFound(it.error)
                }
                if (!alreadyDead) {
                    tryFetchFallbackCover(cat.bookKey, volumeIndex, cat.coverUrl, origin)
                }
            }

            val finalImgs = store.getImages(cat.bookKey, volumeIndex)
            val failedImgs = finalImgs.filter {
                val p = it.localPath
                it.status != "done" || p.isNullOrBlank() || !File(p).exists()
            }
            if (failedImgs.isNotEmpty() && failedImgs.all { HttpHelper.isPermanentImageNotFound(it.error) }) {
                hadOnly404Images = true
                log("warning", "本卷仅剩 ${failedImgs.size} 张源站 404/410 死图，将自动跳过并完成打包")
            }
        }

        if (cancelled) return

        // Export outputs
        val chapsNow = store.getChapters(cat.bookKey, volumeIndex)
        val allChapsDone = chapsNow.all {
            val p = it.contentPath
            it.status == "done" && !p.isNullOrBlank() && File(p).exists()
        }
        if (!allChapsDone) {
            store.setVolumeStatus(cat.bookKey, volumeIndex, "partial", "存在未完成章节")
            log("warning", "《${cat.title} - ${vol.volumeName}》尚有未完成章节，可在「缓存」页续传")
            return
        }

        var epubOk = !wantEpub
        var txtOk = !wantTxt
        if (wantEpub) {
            try {
                val res = EpubBuilder.buildVolume(context, store, cat.bookKey, volumeIndex, allowIncomplete = hadOnly404Images)
                epubOk = true
                val msg = "EPUB 生成完成: ${res.displayPath} (${res.chapterCount} 章, ${res.imageCount} 图)"
                _reports.value = (listOf(msg) + _reports.value).take(20)
                log("info", msg)
            } catch (e: Exception) {
                store.setVolumeStatus(cat.bookKey, volumeIndex, "partial", e.message)
                log("error", "EPUB 打包失败: ${e.message}")
            }
        }
        if (wantTxt) {
            try {
                val res = TxtExporter.buildVolume(context, store, cat.bookKey, volumeIndex, allowIncomplete = false)
                txtOk = true
                val msg = "TXT 生成完成: ${res.displayPath} (${res.chapterCount} 章, ${res.charCount} 字)"
                _reports.value = (listOf(msg) + _reports.value).take(20)
                log("info", msg)
            } catch (e: Exception) {
                log("error", "TXT 导出失败: ${e.message}")
            }
        }
        if (epubOk && txtOk) {
            store.setVolumeStatus(cat.bookKey, volumeIndex, "done", null)
            bookshelf.markVolumeDownloaded(cat.bookKey, volumeIndex)
        }
    }

    private suspend fun fetchBiliChapterMultiPage(
        startUrl: String,
        origin: String,
        registerImage: ((String) -> String)?
    ): Pair<String, Int> {
        val s = settings.current
        if (TextCleaner.isBrokenChapterUrl(startUrl)) {
            throw IllegalStateException("章节链接异常: $startUrl")
        }
        val baseStem = startUrl.substringBeforeLast(".html")
        val visited = mutableSetOf<String>()
        val parts = mutableListOf<String>()
        var curUrl = startUrl
        var pageCount = 0

        while (pageCount < 30 && curUrl !in visited) {
            visited.add(curUrl)
            val snap = webEngine.fetchChapterSnapshot(
                url = curUrl,
                allowHumanPrompt = true,
                minIntervalMs = s.minIntervalMs,
                maxIntervalMs = s.maxIntervalMs,
                maxRetries = s.maxRetries
            )
            val cleaned = cleaner.cleanBiliNovelPage(snap.textContentHtml, origin, curUrl, snap.hasWoff2, registerImage)
            if (cleaned.html.isNotBlank()) parts.add(cleaned.html)
            pageCount++

            val nextRaw = snap.nextHref ?: break
            val nextUrl = TextCleaner.resolveUrl(origin, nextRaw)
            val nextPath = runCatching { URI(nextUrl).path }.getOrNull() ?: break
            val stemPath = runCatching { URI(baseStem).path }.getOrNull() ?: break
            if (!nextPath.startsWith("${stemPath}_") || !nextPath.endsWith(".html")) break
            curUrl = nextUrl
        }
        return parts.joinToString("\n") to pageCount.coerceAtLeast(1)
    }

    private suspend fun downloadSingleImage(
        bookKey: String,
        volumeIndex: Int,
        imageKey: String,
        url: String,
        origin: String,
        imgDir: File
    ) {
        val maxRetries = settings.current.maxRetries.coerceAtLeast(1)
        var lastErr = ""
        for (attempt in 1..maxRetries) {
            try {
                val img = HttpHelper.getImage(url, referer = "$origin/", userAgent = webEngine.userAgentString)
                val dest = File(imgDir, "$imageKey${img.ext}")
                AtomicFiles.writeBytes(dest, img.bytes)
                store.markImageDone(bookKey, volumeIndex, imageKey, dest.absolutePath, img.mimeType, img.width, img.height)
                return
            } catch (e: PermanentImageNotFoundException) {
                store.markImageFailed(bookKey, volumeIndex, imageKey, e.message ?: "源站图片不存在")
                log("warning", "插图 [$imageKey] 源站 404/410 跳过: $url")
                return
            } catch (e: Exception) {
                lastErr = e.message ?: e.javaClass.simpleName
                if (attempt < maxRetries) delay(attempt * 1200L)
            }
        }
        store.markImageFailed(bookKey, volumeIndex, imageKey, lastErr)
        log("warning", "插图 [$imageKey] 下载失败: $lastErr")
    }

    private fun tryFetchFallbackCover(bookKey: String, volumeIndex: Int, coverUrl: String, origin: String) {
        runCatching {
            val img = HttpHelper.getImage(coverUrl, referer = "$origin/", userAgent = webEngine.userAgentString)
            val actualKey = store.registerImage(bookKey, volumeIndex, coverUrl, preferredKey = "cover_fallback")
            val dest = File(store.imagesDir(bookKey, volumeIndex), "$actualKey${img.ext}")
            AtomicFiles.writeBytes(dest, img.bytes)
            store.markImageDone(bookKey, volumeIndex, actualKey, dest.absolutePath, img.mimeType, img.width, img.height)
            log("info", "已使用书籍主页封面作为兜底封面 [$actualKey]")
        }
    }

    private suspend fun waitIfPaused() {
        while (paused && !cancelled) delay(250L)
    }

    private fun updateProgress(stage: String, current: Int, total: Int, msg: String, book: String, vol: String) {
        _progress.value = DownloadProgress(
            running = true,
            paused = paused,
            stage = stage,
            current = current,
            total = total,
            message = msg,
            activeBookTitle = book,
            activeVolumeName = vol
        )
        DownloadForegroundService.update(context, "$book · $vol", msg, current, total)
    }
}
