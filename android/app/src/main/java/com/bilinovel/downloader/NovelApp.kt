package com.bilinovel.downloader

import android.app.Application
import com.bilinovel.downloader.service.DownloadManager

class NovelApp : Application() {
    lateinit var downloadManager: DownloadManager
        private set

    override fun onCreate() {
        super.onCreate()
        downloadManager = DownloadManager(this)
    }
}
