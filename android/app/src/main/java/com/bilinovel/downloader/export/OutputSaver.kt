package com.bilinovel.downloader.export

import android.content.ContentValues
import android.content.Context
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import com.bilinovel.downloader.model.FormatUtils
import java.io.File
import java.io.FileOutputStream

object OutputSaver {
    fun save(
        context: Context,
        bookTitle: String,
        fileName: String,
        mimeType: String,
        bytes: ByteArray
    ): String {
        val safeBook = FormatUtils.sanitizeFilename(bookTitle)
        val safeFile = fileName
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val relPath = "${Environment.DIRECTORY_DOWNLOADS}/NovelDownloader/$safeBook"
            val resolver = context.contentResolver
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, safeFile)
                put(MediaStore.Downloads.MIME_TYPE, mimeType)
                put(MediaStore.Downloads.RELATIVE_PATH, relPath)
                put(MediaStore.Downloads.IS_PENDING, 1)
            }
            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                ?: throw IllegalStateException("无法创建下载文件: $safeFile")
            try {
                resolver.openOutputStream(uri)?.use { out ->
                    out.write(bytes)
                    out.flush()
                } ?: throw IllegalStateException("无法写入下载文件: $safeFile")
                val doneValues = ContentValues().apply {
                    put(MediaStore.Downloads.IS_PENDING, 0)
                }
                resolver.update(uri, doneValues, null, null)
                "Download/NovelDownloader/$safeBook/$safeFile"
            } catch (e: Exception) {
                resolver.delete(uri, null, null)
                throw e
            }
        } else {
            val base = context.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS) ?: context.filesDir
            val dir = File(base, "NovelDownloader/$safeBook").apply { mkdirs() }
            val outFile = File(dir, safeFile)
            FileOutputStream(outFile).use { it.write(bytes) }
            outFile.absolutePath
        }
    }
}
