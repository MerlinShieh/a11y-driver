package com.mobileappauto.engine

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Environment
import android.provider.MediaStore
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * 日志导出：把 `log/` 下的文件合成一份，写到系统「下载」目录并返回可分享的 URI。
 *
 * 为什么不用 FileProvider：那要额外引 androidx.core，还得改 manifest 与 paths。
 * 从 Android 10 起，应用往 MediaStore.Downloads 插入自己的文件不需要任何权限，
 * 而且返回的就是 `content://` URI，可以直接丢给系统分享面板。
 */
object LogExport {

    data class Result(
        val ok: Boolean,
        val uri: Uri? = null,
        val displayName: String = "",
        val path: String = "",
        val fileCount: Int = 0,
        val bytes: Long = 0,
        val error: String = ""
    )

    fun export(context: Context): Result {
        return try {
            val dir = Logx.logDir(context)
            val files = dir.listFiles()?.filter { it.isFile }?.sortedBy { it.name } ?: emptyList()
            if (files.isEmpty()) {
                return Result(false, error = "没有日志文件可导出")
            }

            val content = buildContent(files.map { it.name to it.readText() })
            val stamp = SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US).format(Date())
            val name = "a11y-driver-logs-$stamp.txt"

            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, name)
                put(MediaStore.Downloads.MIME_TYPE, "text/plain")
                put(MediaStore.Downloads.RELATIVE_PATH,
                    Environment.DIRECTORY_DOWNLOADS + "/A11yDriver")
            }
            val resolver = context.contentResolver
            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                ?: return Result(false, error = "无法在下载目录创建文件")

            resolver.openOutputStream(uri)?.use { it.write(content.toByteArray()) }
                ?: return Result(false, error = "写入导出文件失败")

            Logx.i("Log", "已导出日志：$name（${files.size} 个文件）")
            Result(
                ok = true,
                uri = uri,
                displayName = name,
                path = "下载/A11yDriver/$name",
                fileCount = files.size,
                bytes = content.toByteArray().size.toLong()
            )
        } catch (t: Throwable) {
            Logx.e("Log", "导出日志失败", t)
            Result(false, error = t.message ?: t.toString())
        }
    }

    /** 合并多个日志文件为一份，带分隔头，便于人读。纯函数，可单测。 */
    fun buildContent(entries: List<Pair<String, String>>): String = buildString {
        appendLine("# A11y Driver 日志导出")
        appendLine("# 生成时间 ${SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).format(Date())}")
        appendLine("# 文件数 ${entries.size}")
        entries.forEach { (name, text) ->
            appendLine()
            appendLine("===== $name =====")
            append(text)
            if (!text.endsWith("\n")) appendLine()
        }
    }

    fun shareIntent(result: Result): Intent? {
        val uri = result.uri ?: return null
        return Intent(Intent.ACTION_SEND).apply {
            type = "text/plain"
            putExtra(Intent.EXTRA_STREAM, uri)
            putExtra(Intent.EXTRA_SUBJECT, "A11y Driver 日志")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
    }

    private fun StringBuilder.appendLine(text: String = "") {
        append(text).append('\n')
    }
}
