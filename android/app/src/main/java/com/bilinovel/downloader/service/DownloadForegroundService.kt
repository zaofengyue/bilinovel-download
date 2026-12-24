package com.bilinovel.downloader.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import com.bilinovel.downloader.MainActivity

class DownloadForegroundService : Service() {

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        ensureChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_UPDATE -> {
                val title = intent.getStringExtra(EXTRA_TITLE) ?: "正在下载轻小说"
                val text = intent.getStringExtra(EXTRA_TEXT) ?: "准备中..."
                val current = intent.getIntExtra(EXTRA_CURRENT, 0)
                val total = intent.getIntExtra(EXTRA_TOTAL, 0)
                val notification = buildNotification(title, text, current, total)
                val nm = getSystemService(NotificationManager::class.java)
                nm?.notify(NOTIF_ID, notification)
            }
            else -> {
                val notification = buildNotification("轻小说下载器", "后台下载服务运行中...", 0, 0)
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    startForeground(NOTIF_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
                } else {
                    startForeground(NOTIF_ID, notification)
                }
            }
        }
        return START_NOT_STICKY
    }

    private fun ensureChannel() {
        val mgr = getSystemService(NotificationManager::class.java) ?: return
        if (mgr.getNotificationChannel(CHANNEL_ID) == null) {
            val ch = NotificationChannel(CHANNEL_ID, "下载进度", NotificationManager.IMPORTANCE_LOW).apply {
                description = "显示后台小说下载进度"
            }
            mgr.createNotificationChannel(ch)
        }
    }

    private fun buildNotification(title: String, text: String, current: Int, total: Int): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pi = PendingIntent.getActivity(
            this, 0, openIntent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_sys_download)
            .setContentTitle(title)
            .setContentText(text)
            .setOngoing(true)
            .setContentIntent(pi)
            .setProgress(total.coerceAtLeast(0), current.coerceAtLeast(0), total <= 0)
            .build()
    }

    companion object {
        private const val CHANNEL_ID = "novel_download_channel"
        private const val NOTIF_ID = 1001
        private const val ACTION_START = "com.bilinovel.downloader.START"
        private const val ACTION_UPDATE = "com.bilinovel.downloader.UPDATE"
        private const val ACTION_STOP = "com.bilinovel.downloader.STOP"
        private const val EXTRA_TITLE = "title"
        private const val EXTRA_TEXT = "text"
        private const val EXTRA_CURRENT = "current"
        private const val EXTRA_TOTAL = "total"

        fun start(context: Context) {
            runCatching {
                val i = Intent(context, DownloadForegroundService::class.java).setAction(ACTION_START)
                context.startForegroundService(i)
            }
        }

        fun update(context: Context, title: String, text: String, current: Int, total: Int) {
            runCatching {
                val i = Intent(context, DownloadForegroundService::class.java).apply {
                    action = ACTION_UPDATE
                    putExtra(EXTRA_TITLE, title)
                    putExtra(EXTRA_TEXT, text)
                    putExtra(EXTRA_CURRENT, current)
                    putExtra(EXTRA_TOTAL, total)
                }
                context.startService(i)
            }
        }

        fun stop(context: Context) {
            runCatching {
                val i = Intent(context, DownloadForegroundService::class.java).setAction(ACTION_STOP)
                context.startService(i)
            }
        }
    }
}
