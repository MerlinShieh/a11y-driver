package com.mobileappauto.engine

import android.content.Context
import android.util.Log
import java.io.File
import java.io.FileWriter
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * 统一日志入口（工程规范第 3 条）。
 *
 * 两条出口：
 *   1. logcat —— TAG 固定 `MAE/<模块>`，D 级默认不输出；
 *   2. 文件   —— 落在应用私有目录 `log/` 下，按天分文件、单文件 1MB 轮转、最多留 5 个。
 *
 * 级别策略（界面上的「详细日志」开关控制）：
 *   - 关（默认）：logcat 与文件都只记 I / W / E；
 *   - 开        ：额外记录 D，用于排查偶发问题。
 *
 * 为什么文件默认就开着：用户报问题时，若"默认状态下没有任何日志"，那就等于啥都查不到。
 * 所以文件常开（I 级及以上），开关只负责是否把 D 级也落进去。
 */
object Logx {

    private const val PREFIX = "MAE/"
    private const val PREFS = "mae_log"
    private const val KEY_VERBOSE = "verbose"

    const val LEVEL_DEBUG = 'D'
    const val LEVEL_INFO = 'I'
    const val LEVEL_WARN = 'W'
    const val LEVEL_ERROR = 'E'

    /** 单文件上限：超过就换下一个序号，避免一个文件涨到几十 MB */
    const val MAX_FILE_BYTES = 1024L * 1024
    /** 最多保留的文件数，超出按修改时间删最旧的 */
    const val KEEP_FILES = 5

    @Volatile
    var verbose: Boolean = false
        private set

    @Volatile
    private var appCtx: Context? = null

    private val writeLock = Any()
    private val tsFormat = SimpleDateFormat("yyyy-MM-dd HH:mm:ss.SSS", Locale.US)
    private val dayFormat = SimpleDateFormat("yyyyMMdd", Locale.US)

    // ---------------------------------------------------------------- 生命周期

    fun init(ctx: Context) {
        appCtx = ctx.applicationContext
        verbose = try {
            prefs(ctx).getBoolean(KEY_VERBOSE, false)
        } catch (t: Throwable) {
            false
        }
    }

    /** 界面上的开关调这个；同时持久化，重启后保持。 */
    fun setVerbose(ctx: Context, enabled: Boolean) {
        verbose = enabled
        try {
            prefs(ctx).edit().putBoolean(KEY_VERBOSE, enabled).apply()
        } catch (t: Throwable) {
            // 存不下来也不影响本次运行
        }
        i("Log", if (enabled) "详细日志已开启（含 DEBUG）" else "详细日志已关闭（INFO 及以上）")
    }

    private fun prefs(ctx: Context) = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    // ---------------------------------------------------------------- 写日志

    fun d(module: String, msg: String) {
        if (verbose) Log.d(PREFIX + module, msg)
        emit(LEVEL_DEBUG, module, msg, null)
    }

    fun i(module: String, msg: String) {
        Log.i(PREFIX + module, msg)
        emit(LEVEL_INFO, module, msg, null)
    }

    fun w(module: String, msg: String, tr: Throwable? = null) {
        if (tr == null) Log.w(PREFIX + module, msg) else Log.w(PREFIX + module, msg, tr)
        emit(LEVEL_WARN, module, msg, tr)
    }

    fun e(module: String, msg: String, tr: Throwable? = null) {
        if (tr == null) Log.e(PREFIX + module, msg) else Log.e(PREFIX + module, msg, tr)
        emit(LEVEL_ERROR, module, msg, tr)
    }

    private fun emit(level: Char, module: String, msg: String, tr: Throwable?) {
        if (!levelEnabled(level, verbose)) return
        val ctx = appCtx ?: return
        try {
            val line = formatLine(tsFormat.format(Date()), level, module, msg, tr)
            appendLine(ctx, line)
        } catch (t: Throwable) {
            // 写文件失败不能让业务跟着崩
            Log.w(PREFIX + "Log", "写日志文件失败：${t.message}")
        }
    }

    // ---------------------------------------------------------------- 文件管理

    fun logDir(ctx: Context): File {
        // 优先外部私有目录（/sdcard/Android/data/<包名>/files/log）：
        // 用户不接 adb 也能通过文件管理器取出，便于报问题
        val base = ctx.getExternalFilesDir(null) ?: ctx.filesDir
        return File(base, "log").apply { if (!exists()) mkdirs() }
    }

    /** 清空日志，返回删除的文件数。 */
    fun clearLogs(ctx: Context): Int {
        var removed = 0
        synchronized(writeLock) {
            val dir = logDir(ctx)
            dir.listFiles()?.forEach { file ->
                if (file.isFile && file.delete()) removed++
            }
        }
        i("Log", "已清空日志：删除 $removed 个文件")
        return removed
    }

    /** (文件数, 总字节) —— 界面用来显示当前占用。 */
    fun stats(ctx: Context): Pair<Int, Long> {
        val files = logDir(ctx).listFiles()?.filter { it.isFile } ?: emptyList()
        return files.size to files.sumOf { it.length() }
    }

    private fun appendLine(ctx: Context, line: String) {
        synchronized(writeLock) {
            val dir = logDir(ctx)
            val target = nextFile(dir)
            FileWriter(target, true).use { writer ->
                writer.append(line).append('\n')
            }
            trimOldFiles(dir)
        }
    }

    /** 选当前该写的文件：当天的、序号最小且**还有空间**的那个。 */
    private fun nextFile(dir: File): File {
        val day = dayFormat.format(Date())
        val sizes = ArrayList<Long>()
        while (true) {
            val candidate = File(dir, fileNameFor(day, sizes.size + 1))
            if (!candidate.exists()) break
            sizes.add(candidate.length())
        }
        return File(dir, fileNameFor(day, pickSequence(sizes)))
    }

    private fun trimOldFiles(dir: File) {
        val files = dir.listFiles()?.filter { it.isFile }?.sortedBy { it.lastModified() } ?: return
        if (files.size <= KEEP_FILES) return
        files.take(files.size - KEEP_FILES).forEach { it.delete() }
    }

    // ---------------------------------------------------------------- 纯逻辑（可单测）

    /** D 级需要开关，其余级别始终记录。 */
    fun levelEnabled(level: Char, verbose: Boolean): Boolean =
        if (level == LEVEL_DEBUG) verbose else true

    fun fileNameFor(day: String, sequence: Int): String = "mae-$day-$sequence.log"

    /** 当前文件加上这条记录后是否会超过上限。 */
    fun shouldRotate(currentBytes: Long, incomingBytes: Int): Boolean =
        currentBytes + incomingBytes > MAX_FILE_BYTES

    /**
     * 从"已存在文件的大小序列"里挑出该写的序号（1 基）。
     *
     * 语义：找到第一个**还没满**的文件继续追加；全满了才开新文件。
     * （曾经写成"只要文件存在就换下一个"，结果每次启动都新建一个空文件。）
     */
    fun pickSequence(existingSizes: List<Long>): Int {
        existingSizes.forEachIndexed { index, size ->
            if (!shouldRotate(size, 0)) return index + 1
        }
        return existingSizes.size + 1
    }

    fun formatLine(timestamp: String, level: Char, module: String, msg: String,
                   tr: Throwable? = null): String {
        val suffix = if (tr == null) "" else ": ${tr.javaClass.simpleName} ${tr.message ?: ""}"
        return "$timestamp $level $module $msg$suffix"
    }

    /**
     * 崩溃记录：第一行给结论，后面给完整栈。
     *
     * 返回逐行内容而不是一段字符串：调用方按行写日志，单行过长也能被文件轮转正常处理。
     */
    fun formatCrash(threadName: String, tr: Throwable): List<String> {
        val header = "未捕获异常 thread=$threadName type=${tr.javaClass.name} " +
            "msg=${tr.message ?: "(无)"}"
        return listOf(header) + tr.stackTraceToString().trimEnd().lines()
    }
}
