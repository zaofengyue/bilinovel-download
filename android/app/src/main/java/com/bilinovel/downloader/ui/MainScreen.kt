package com.bilinovel.downloader.ui

import android.view.ViewGroup
import android.widget.FrameLayout
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Book
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.Download
import androidx.compose.material.icons.filled.FolderZip
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.Checkbox
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.ExposedDropdownMenuBox
import androidx.compose.material3.ExposedDropdownMenuDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import com.bilinovel.downloader.data.AppSettings
import com.bilinovel.downloader.model.AppTab
import com.bilinovel.downloader.model.ExportFormat
import com.bilinovel.downloader.model.NovelSource
import com.bilinovel.downloader.service.DownloadManager

@Composable
fun MainScreen(manager: DownloadManager) {
    val settings by manager.settings.state.collectAsState()
    val overlay by manager.overlayState.collectAsState()
    val webViewVersion by manager.webEngine.webViewVersion.collectAsState()
    var activeTab by remember { mutableStateOf(AppTab.DOWNLOAD) }
    var bookIdInput by remember { mutableStateOf("") }

    Box(modifier = Modifier.fillMaxSize()) {
        Scaffold(
            topBar = {
                SourceHeader(
                    activeSource = settings.activeSource,
                    onSelectSource = { manager.switchSource(it) }
                )
            },
            bottomBar = {
                NavigationBar {
                    AppTab.values().forEach { tab ->
                        val icon = when (tab) {
                            AppTab.DOWNLOAD -> Icons.Default.Download
                            AppTab.BOOKSHELF -> Icons.Default.Book
                            AppTab.CACHE -> Icons.Default.FolderZip
                            AppTab.SETTINGS -> Icons.Default.Settings
                        }
                        NavigationBarItem(
                            selected = activeTab == tab,
                            onClick = {
                                activeTab = tab
                                if (tab == AppTab.CACHE) manager.refreshCacheList()
                            },
                            icon = { Icon(icon, contentDescription = tab.label) },
                            label = { Text(tab.label) }
                        )
                    }
                }
            }
        ) { innerPadding ->
            Box(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(innerPadding)
                    .background(MaterialTheme.colorScheme.background)
            ) {
                when (activeTab) {
                    AppTab.DOWNLOAD -> DownloadTab(
                        manager = manager,
                        bookIdInput = bookIdInput,
                        onBookIdChange = { bookIdInput = it }
                    )
                    AppTab.BOOKSHELF -> BookshelfTab(
                        manager = manager,
                        activeSource = settings.activeSource,
                        onJumpToDownload = { rawId ->
                            bookIdInput = rawId
                            activeTab = AppTab.DOWNLOAD
                            manager.queryCatalog(rawId, settings.activeSource)
                        }
                    )
                    AppTab.CACHE -> CacheTab(manager = manager, activeSource = settings.activeSource)
                    AppTab.SETTINGS -> SettingsTab(manager = manager)
                }
            }
        }

        // Single shared WebView overlay: hidden 1dp container when scraping, full modal when login/challenge
        if (overlay.visible) {
            Surface(
                modifier = Modifier.fillMaxSize(),
                color = MaterialTheme.colorScheme.background
            ) {
                Column(modifier = Modifier.fillMaxSize()) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .background(MaterialTheme.colorScheme.surface)
                            .padding(horizontal = 12.dp, vertical = 10.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Text(overlay.title, fontWeight = FontWeight.Bold, fontSize = 16.sp)
                            Text(
                                overlay.message,
                                fontSize = 12.sp,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                maxLines = 2,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                        Spacer(Modifier.width(8.dp))
                        Button(onClick = { manager.resumeWebOverlay() }) {
                            Text(if (overlay.isLogin) "完成并继续" else "我已完成")
                        }
                    }
                    HorizontalDivider()
                    AndroidView(
                        modifier = Modifier
                            .weight(1f)
                            .fillMaxWidth(),
                        factory = { ctx -> FrameLayout(ctx) },
                        update = { container ->
                            val wv = manager.webEngine.webView
                            if (wv != null && wv.parent !== container) {
                                (wv.parent as? ViewGroup)?.removeView(wv)
                                container.removeAllViews()
                                container.addView(
                                    wv,
                                    FrameLayout.LayoutParams(
                                        ViewGroup.LayoutParams.MATCH_PARENT,
                                        ViewGroup.LayoutParams.MATCH_PARENT
                                    )
                                )
                            }
                        }
                    )
                }
            }
        } else {
            // Keep WebView attached at 1dp invisibly so background JS/CF loading runs reliably
            Box(modifier = Modifier.size(1.dp)) {
                AndroidView(
                    factory = { ctx -> FrameLayout(ctx) },
                    update = { container ->
                        val _v = webViewVersion
                        val wv = manager.webEngine.webView
                        if (_v >= 0 && wv != null && wv.parent !== container) {
                            (wv.parent as? ViewGroup)?.removeView(wv)
                            container.removeAllViews()
                            container.addView(
                                wv,
                                FrameLayout.LayoutParams(
                                    ViewGroup.LayoutParams.MATCH_PARENT,
                                    ViewGroup.LayoutParams.MATCH_PARENT
                                )
                            )
                        }
                    }
                )
            }
        }
    }
}

@Composable
private fun SourceHeader(activeSource: NovelSource, onSelectSource: (NovelSource) -> Unit) {
    Surface(
        shadowElevation = 2.dp,
        color = MaterialTheme.colorScheme.surface
    ) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(horizontal = 16.dp, vertical = 10.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Text(
                text = "轻小说下载器",
                fontWeight = FontWeight.Bold,
                fontSize = 18.sp
            )
            Row(
                modifier = Modifier
                    .clip(RoundedCornerShape(10.dp))
                    .background(MaterialTheme.colorScheme.surfaceVariant)
                    .padding(3.dp)
            ) {
                NovelSource.values().forEach { src ->
                    val selected = activeSource == src
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(8.dp))
                            .background(if (selected) MaterialTheme.colorScheme.primary else Color.Transparent)
                            .clickable { onSelectSource(src) }
                            .padding(horizontal = 12.dp, vertical = 6.dp)
                    ) {
                        Text(
                            text = src.label,
                            fontSize = 13.sp,
                            fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Normal,
                            color = if (selected) Color.White else MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun DownloadTab(
    manager: DownloadManager,
    bookIdInput: String,
    onBookIdChange: (String) -> Unit
) {
    val settings by manager.settings.state.collectAsState()
    val catalog by manager.catalog.collectAsState()
    val querying by manager.querying.collectAsState()
    val progress by manager.progress.collectAsState()
    val logs by manager.logs.collectAsState()
    val queue by manager.queue.collectAsState()
    val reports by manager.reports.collectAsState()

    var selectedVols by remember(catalog?.bookKey) { mutableStateOf(setOf<Int>()) }

    LazyColumn(
        modifier = Modifier
            .fillMaxSize()
            .padding(horizontal = 12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)
    ) {
        item { Spacer(Modifier.height(4.dp)) }

        item {
            Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface)) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        OutlinedTextField(
                            value = bookIdInput,
                            onValueChange = { onBookIdChange(it.filter { ch -> ch.isDigit() }) },
                            modifier = Modifier.weight(1f),
                            singleLine = true,
                            label = { Text("${settings.activeSource.label}书号") },
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number)
                        )
                        Spacer(Modifier.width(8.dp))
                        Button(
                            onClick = { manager.queryCatalog(bookIdInput, settings.activeSource) },
                            enabled = !querying && !progress.running
                        ) {
                            if (querying) {
                                CircularProgressIndicator(modifier = Modifier.size(16.dp), strokeWidth = 2.dp, color = Color.White)
                            } else {
                                Text("查询目录")
                            }
                        }
                    }

                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        ExportFormat.values().forEach { fmt ->
                            FilterChip(
                                selected = settings.exportFormat == fmt,
                                onClick = { manager.settings.update { it.copy(exportFormat = fmt) } },
                                label = { Text(fmt.label) }
                            )
                        }
                    }
                }
            }
        }

        catalog?.let { cat ->
            item {
                Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface)) {
                    Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text(cat.title, fontWeight = FontWeight.Bold, fontSize = 16.sp)
                                Text(
                                    "${cat.author}${if (cat.publisher.isNotBlank()) " · ${cat.publisher}" else ""}",
                                    fontSize = 12.sp,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                            }
                            TextButton(onClick = { manager.addCurrentCatalogToBookshelf() }) {
                                Text("+ 书架")
                            }
                        }

                        if (cat.copyrightRemoved) {
                            Text("该书在轻小说文库因版权问题已下架，无法下载", color = Color(0xFFDC2626), fontSize = 13.sp)
                        } else {
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Row {
                                    TextButton(onClick = {
                                        selectedVols = cat.volumes.map { it.volumeIndex }.toSet()
                                    }) { Text("全选") }
                                    TextButton(onClick = { selectedVols = emptySet() }) { Text("清空") }
                                }
                                Button(
                                    enabled = selectedVols.isNotEmpty(),
                                    onClick = {
                                        val spec = selectedVols.sorted().joinToString(",")
                                        manager.enqueueDownload(cat.bookKey, spec)
                                    }
                                ) {
                                    Text("下载 (${selectedVols.size})")
                                }
                            }
                            cat.volumes.forEach { vol ->
                                val checked = vol.volumeIndex in selectedVols
                                Row(
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .clickable {
                                            selectedVols = if (checked) selectedVols - vol.volumeIndex else selectedVols + vol.volumeIndex
                                        }
                                        .padding(vertical = 2.dp),
                                    verticalAlignment = Alignment.CenterVertically
                                ) {
                                    Checkbox(
                                        checked = checked,
                                        onCheckedChange = { c ->
                                            selectedVols = if (c) selectedVols + vol.volumeIndex else selectedVols - vol.volumeIndex
                                        }
                                    )
                                    Text(
                                        "${vol.volumeIndex}. ${vol.volumeName} (${vol.chapterCount} 章)",
                                        fontSize = 13.sp,
                                        maxLines = 1,
                                        overflow = TextOverflow.Ellipsis
                                    )
                                }
                            }
                        }
                    }
                }
            }
        }

        if (progress.running || queue.isNotEmpty()) {
            item {
                Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface)) {
                    Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        Text(
                            text = if (progress.activeBookTitle.isNotBlank()) {
                                "${progress.activeBookTitle} · ${progress.activeVolumeName}"
                            } else "任务运行中",
                            fontWeight = FontWeight.SemiBold,
                            fontSize = 14.sp
                        )
                        if (progress.total > 0) {
                            LinearProgressIndicator(
                                progress = { progress.current.toFloat() / progress.total.toFloat() },
                                modifier = Modifier.fillMaxWidth()
                            )
                        } else {
                            LinearProgressIndicator(modifier = Modifier.fillMaxWidth())
                        }
                        Text(progress.message, fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            OutlinedButton(onClick = { manager.togglePause() }) {
                                Text(if (progress.paused) "继续" else "暂停")
                            }
                            OutlinedButton(
                                onClick = { manager.cancelDownload() },
                                colors = ButtonDefaults.outlinedButtonColors(contentColor = Color(0xFFDC2626))
                            ) {
                                Text("取消")
                            }
                        }
                        if (queue.isNotEmpty()) {
                            HorizontalDivider()
                            Text("等待队列 (${queue.size})", fontSize = 12.sp, fontWeight = FontWeight.SemiBold)
                            queue.forEach { q ->
                                Row(
                                    modifier = Modifier.fillMaxWidth(),
                                    verticalAlignment = Alignment.CenterVertically,
                                    horizontalArrangement = Arrangement.SpaceBetween
                                ) {
                                    Text("${q.source.label} #${q.bookKey} 卷 ${q.volumesSpec}", fontSize = 12.sp)
                                    TextButton(onClick = { manager.removeQueuedJob(q.id) }) { Text("移除") }
                                }
                            }
                        }
                    }
                }
            }
        }

        if (reports.isNotEmpty()) {
            item {
                Card(colors = CardDefaults.cardColors(containerColor = Color(0xFFECFDF5))) {
                    Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                        Text("最近导出", fontWeight = FontWeight.SemiBold, fontSize = 13.sp, color = Color(0xFF065F46))
                        reports.take(5).forEach { r ->
                            Text(r, fontSize = 11.sp, color = Color(0xFF047857))
                        }
                    }
                }
            }
        }

        item {
            Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface)) {
                Column(modifier = Modifier.padding(12.dp)) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween
                    ) {
                        Text("运行日志", fontWeight = FontWeight.SemiBold, fontSize = 14.sp)
                        TextButton(onClick = { manager.clearLogs() }) { Text("清空日志") }
                    }
                    if (logs.isEmpty()) {
                        Text("暂无日志", fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    } else {
                        logs.takeLast(60).reversed().forEach { entry ->
                            val color = when (entry.level) {
                                "error" -> Color(0xFFDC2626)
                                "warning" -> Color(0xFFD97706)
                                else -> MaterialTheme.colorScheme.onSurface
                            }
                            Text(
                                "[${entry.time}] ${entry.message}",
                                fontSize = 11.sp,
                                lineHeight = 15.sp,
                                fontFamily = FontFamily.Monospace,
                                color = color
                            )
                        }
                    }
                }
            }
        }

        item { Spacer(Modifier.height(12.dp)) }
    }
}

@Composable
private fun BookshelfTab(
    manager: DownloadManager,
    activeSource: NovelSource,
    onJumpToDownload: (String) -> Unit
) {
    val allBooks by manager.bookshelf.books.collectAsState()
    val books = allBooks.filter { it.source == activeSource }

    Column(modifier = Modifier.fillMaxSize().padding(12.dp)) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Text("${activeSource.label}书架 (${books.size})", fontWeight = FontWeight.Bold, fontSize = 16.sp)
            OutlinedButton(onClick = { manager.checkBookshelfUpdates(activeSource) }) {
                Text("检查更新")
            }
        }
        Spacer(Modifier.height(8.dp))
        if (books.isEmpty()) {
            Text("书架为空，请在「下载」页查询书籍后点击「+ 书架」。", fontSize = 13.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
        } else {
            LazyColumn(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                items(books, key = { it.bookKey }) { b ->
                    Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface)) {
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clickable { onJumpToDownload(b.rawBookId) }
                                .padding(12.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text(b.title, fontWeight = FontWeight.SemiBold, fontSize = 15.sp)
                                Text(
                                    "${b.author} · 已下 ${b.downloadedVolumes.size} / ${b.latestVolumeCount} 卷",
                                    fontSize = 12.sp,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                            }
                            IconButton(onClick = { manager.removeFromBookshelf(b.bookKey) }) {
                                Icon(Icons.Default.Delete, contentDescription = "移除", tint = Color(0xFF94A3B8))
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun CacheTab(manager: DownloadManager, activeSource: NovelSource) {
    val volumes by manager.cachedVolumes.collectAsState()

    Column(modifier = Modifier.fillMaxSize().padding(12.dp)) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Text("${activeSource.label}缓存 (${volumes.size})", fontWeight = FontWeight.Bold, fontSize = 16.sp)
            Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                OutlinedButton(onClick = { manager.deleteCompletedCache(activeSource) }) {
                    Text("删已完成", fontSize = 12.sp)
                }
                OutlinedButton(
                    onClick = { manager.clearAllCache(activeSource) },
                    colors = ButtonDefaults.outlinedButtonColors(contentColor = Color(0xFFDC2626))
                ) {
                    Text("清空", fontSize = 12.sp)
                }
            }
        }
        Spacer(Modifier.height(8.dp))
        if (volumes.isEmpty()) {
            Text("当前站点暂无本地缓存。", fontSize = 13.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
        } else {
            LazyColumn(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                items(volumes, key = { "${it.bookKey}_${it.volumeIndex}" }) { v ->
                    Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface)) {
                        Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                            Text("${v.bookTitle} · ${v.volumeName}", fontWeight = FontWeight.SemiBold, fontSize = 14.sp)
                            val modeTag = if (v.txtOnly) " · 仅TXT" else ""
                            Text(
                                "状态: ${v.status}$modeTag | 章节 ${v.doneChapters}/${v.totalChapters} | 图片 ${v.doneImages}/${v.totalImages}",
                                fontSize = 12.sp,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                                OutlinedButton(onClick = { manager.enqueueDownload(v.bookKey, v.volumeIndex.toString()) }) {
                                    Text("续传", fontSize = 12.sp)
                                }
                                OutlinedButton(onClick = { manager.repackCachedVolume(v.bookKey, v.volumeIndex) }) {
                                    Text("重打包", fontSize = 12.sp)
                                }
                                OutlinedButton(onClick = { manager.exportTxtFromCache(v.bookKey, v.volumeIndex) }) {
                                    Text("导TXT", fontSize = 12.sp)
                                }
                                IconButton(onClick = { manager.deleteCachedVolume(v.bookKey, v.volumeIndex) }) {
                                    Icon(Icons.Default.Delete, contentDescription = "删除缓存", tint = Color(0xFFDC2626))
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun SettingsTab(manager: DownloadManager) {
    val s by manager.settings.state.collectAsState()
    var biliExpanded by remember { mutableStateOf(false) }
    var wenkuExpanded by remember { mutableStateOf(false) }
    var minIntText by remember { mutableStateOf((s.minIntervalMs / 1000.0).toString()) }
    var maxIntText by remember { mutableStateOf((s.maxIntervalMs / 1000.0).toString()) }
    var retriesText by remember { mutableStateOf(s.maxRetries.toString()) }
    var imgConcText by remember { mutableStateOf(s.imageConcurrency.toString()) }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)
    ) {
        Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface)) {
            Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text("站点域名", fontWeight = FontWeight.Bold, fontSize = 15.sp)

                ExposedDropdownMenuBox(expanded = biliExpanded, onExpandedChange = { biliExpanded = !biliExpanded }) {
                    OutlinedTextField(
                        value = s.biliOrigin,
                        onValueChange = {},
                        readOnly = true,
                        label = { Text("哔哩轻小说域名") },
                        trailingIcon = { ExposedDropdownMenuDefaults.TrailingIcon(biliExpanded) },
                        modifier = Modifier.menuAnchor().fillMaxWidth()
                    )
                    ExposedDropdownMenu(expanded = biliExpanded, onDismissRequest = { biliExpanded = false }) {
                        AppSettings.BILI_ORIGINS.forEach { origin ->
                            DropdownMenuItem(
                                text = { Text(origin) },
                                onClick = {
                                    manager.settings.update { it.copy(biliOrigin = origin) }
                                    biliExpanded = false
                                }
                            )
                        }
                    }
                }

                ExposedDropdownMenuBox(expanded = wenkuExpanded, onExpandedChange = { wenkuExpanded = !wenkuExpanded }) {
                    OutlinedTextField(
                        value = s.wenku8Origin,
                        onValueChange = {},
                        readOnly = true,
                        label = { Text("轻小说文库域名") },
                        trailingIcon = { ExposedDropdownMenuDefaults.TrailingIcon(wenkuExpanded) },
                        modifier = Modifier.menuAnchor().fillMaxWidth()
                    )
                    ExposedDropdownMenu(expanded = wenkuExpanded, onDismissRequest = { wenkuExpanded = false }) {
                        AppSettings.WENKU8_ORIGINS.forEach { origin ->
                            DropdownMenuItem(
                                text = { Text(origin) },
                                onClick = {
                                    manager.settings.update { it.copy(wenku8Origin = origin) }
                                    wenkuExpanded = false
                                }
                            )
                        }
                    }
                }

                Button(
                    onClick = { manager.openWenku8Login() },
                    modifier = Modifier.fillMaxWidth()
                ) {
                    Text("打开内嵌窗口登录轻小说文库")
                }
            }
        }

        Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface)) {
            Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text("请求与重试", fontWeight = FontWeight.Bold, fontSize = 15.sp)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedTextField(
                        value = minIntText,
                        onValueChange = { v ->
                            minIntText = v
                            v.toDoubleOrNull()?.let { d ->
                                manager.settings.update { it.copy(minIntervalMs = (d * 1000).toLong()) }
                            }
                        },
                        label = { Text("最小间隔(秒)") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal),
                        modifier = Modifier.weight(1f),
                        singleLine = true
                    )
                    OutlinedTextField(
                        value = maxIntText,
                        onValueChange = { v ->
                            maxIntText = v
                            v.toDoubleOrNull()?.let { d ->
                                manager.settings.update { it.copy(maxIntervalMs = (d * 1000).toLong()) }
                            }
                        },
                        label = { Text("最大间隔(秒)") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal),
                        modifier = Modifier.weight(1f),
                        singleLine = true
                    )
                }
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedTextField(
                        value = retriesText,
                        onValueChange = { v ->
                            retriesText = v
                            v.toIntOrNull()?.let { n -> manager.settings.update { it.copy(maxRetries = n) } }
                        },
                        label = { Text("最大重试次数") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                        modifier = Modifier.weight(1f),
                        singleLine = true
                    )
                    OutlinedTextField(
                        value = imgConcText,
                        onValueChange = { v ->
                            imgConcText = v
                            v.toIntOrNull()?.let { n -> manager.settings.update { it.copy(imageConcurrency = n) } }
                        },
                        label = { Text("插图并发(1-4)") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                        modifier = Modifier.weight(1f),
                        singleLine = true
                    )
                }
            }
        }

        Text(
            "导出目录：手机内部存储 / Download / NovelDownloader\n版本：0.1.0-beta（双站架构 · 内嵌 WebView）",
            fontSize = 12.sp,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
            modifier = Modifier.padding(horizontal = 4.dp)
        )
    }
}
