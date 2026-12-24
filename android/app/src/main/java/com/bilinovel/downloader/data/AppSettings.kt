package com.bilinovel.downloader.data

import android.content.Context
import com.bilinovel.downloader.model.ExportFormat
import com.bilinovel.downloader.model.NovelSource
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

data class SettingsData(
    val activeSource: NovelSource = NovelSource.LINOVELIB,
    val biliOrigin: String = "https://www.linovelib.com",
    val wenku8Origin: String = "https://www.wenku8.net",
    val exportFormat: ExportFormat = ExportFormat.EPUB,
    val minIntervalMs: Long = 1000L,
    val maxIntervalMs: Long = 2000L,
    val maxRetries: Int = 4,
    val imageConcurrency: Int = 2
) {
    fun originFor(source: NovelSource): String =
        if (source == NovelSource.WENKU8) wenku8Origin.trimEnd('/') else biliOrigin.trimEnd('/')
}

class AppSettings(context: Context) {
    private val prefs = context.getSharedPreferences("novel_downloader_prefs", Context.MODE_PRIVATE)

    private val _state = MutableStateFlow(load())
    val state: StateFlow<SettingsData> = _state.asStateFlow()

    val current: SettingsData get() = _state.value

    private fun load(): SettingsData {
        val minMs = prefs.getLong("min_interval_ms", 1000L).coerceIn(0L, 15000L)
        val maxMs = prefs.getLong("max_interval_ms", 2000L).coerceIn(minMs, 20000L)
        return SettingsData(
            activeSource = NovelSource.fromId(prefs.getString("active_source", NovelSource.LINOVELIB.id)),
            biliOrigin = prefs.getString("bili_origin", "https://www.linovelib.com") ?: "https://www.linovelib.com",
            wenku8Origin = prefs.getString("wenku8_origin", "https://www.wenku8.net") ?: "https://www.wenku8.net",
            exportFormat = ExportFormat.fromId(prefs.getString("export_format", ExportFormat.EPUB.id)),
            minIntervalMs = minMs,
            maxIntervalMs = maxMs,
            maxRetries = prefs.getInt("max_retries", 4).coerceIn(1, 10),
            imageConcurrency = prefs.getInt("image_concurrency", 2).coerceIn(1, 4)
        )
    }

    fun update(transform: (SettingsData) -> SettingsData) {
        val raw = transform(_state.value)
        val minMs = raw.minIntervalMs.coerceIn(0L, 15000L)
        val maxMs = raw.maxIntervalMs.coerceIn(minMs, 20000L)
        val clean = raw.copy(
            minIntervalMs = minMs,
            maxIntervalMs = maxMs,
            maxRetries = raw.maxRetries.coerceIn(1, 10),
            imageConcurrency = raw.imageConcurrency.coerceIn(1, 4)
        )
        prefs.edit()
            .putString("active_source", clean.activeSource.id)
            .putString("bili_origin", clean.biliOrigin)
            .putString("wenku8_origin", clean.wenku8Origin)
            .putString("export_format", clean.exportFormat.id)
            .putLong("min_interval_ms", clean.minIntervalMs)
            .putLong("max_interval_ms", clean.maxIntervalMs)
            .putInt("max_retries", clean.maxRetries)
            .putInt("image_concurrency", clean.imageConcurrency)
            .apply()
        _state.value = clean
    }

    companion object {
        val BILI_ORIGINS = listOf(
            "https://www.linovelib.com",
            "https://www.bilinovel.com",
            "https://www.bilinovel.net",
            "https://tw.linovelib.com"
        )
        val WENKU8_ORIGINS = listOf(
            "https://www.wenku8.net",
            "https://www.wenku8.com"
        )
    }
}
