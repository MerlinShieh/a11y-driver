package com.mobileappauto.engine.shell

import com.mobileappauto.engine.OpRegistry
import java.io.IOException
import java.io.InputStream
import java.io.InputStreamReader
import java.nio.charset.StandardCharsets
import java.util.concurrent.TimeUnit

/**
 * 一次 shell 执行的参数。
 *
 * 把三个参数收成一个对象，是因为它们总是配套出现，而且将来还会加
 * （比如 stdin、工作目录）。散着传容易在某个调用点漏掉 [opId]，
 * 结果就是"看起来能取消，实际取消不了"。
 */
data class ShellOptions(
    val timeoutMs: Long = 30_000L,
    /** 单条流最多保留多少字符（头+尾合计） */
    val maxChars: Int = OutputCollector.DEFAULT_LIMIT,
    /** 取消标识；为空表示不可取消 */
    val opId: String? = null
)

/** 统计读过的字节数，供 [ShellResult.stdoutBytes] 使用 */
private class CountingStream(private val inner: InputStream) : InputStream() {
    var count: Long = 0L
        private set

    override fun read(): Int {
        val b = inner.read()
        if (b >= 0) count++
        return b
    }

    override fun read(b: ByteArray, off: Int, len: Int): Int {
        val n = inner.read(b, off, len)
        if (n > 0) count += n
        return n
    }

    override fun close() = inner.close()
}

/**
 * 把「有界读流 → 等退出 → 可取消」这段逻辑收在一处，让 Shizuku 与 root 两条通道共用，
 * 避免两边各写一份、其中一份忘了限流。
 *
 * 三条必须遵守的约束，都是踩过坑换来的：
 *
 *  1. **必须先起读线程再等进程退出**。管道缓冲区写满后，进程会阻塞在 `write()` 上
 *     永远退不出去，于是走到超时，看起来像"命令卡死"。
 *  2. **读取必须限流**。`readText()` 全量读进内存，一条 `seq 1 400000`（2.7 MB）
 *     就能把 App 撑到 OOM 崩溃（0.4.7 实测）。
 *  3. **取消要 destroy 进程，不能只置标志位**。标志位只能让我们放弃等待，
 *     真正占着 CPU 的 `top` 会继续跑，用户以为停了其实没停。
 *
 * 纯 JVM 实现（只用 java.io / java.lang.reflect），不依赖 Android，可单元测试。
 */
object ProcessRunner {

    /** 等退出时轮询取消标志的间隔：足够跟手，又不会空转烧 CPU */
    const val POLL_INTERVAL_MS = 50L

    /** 进程退出后等读线程收尾的时间；流已关闭时立刻返回 */
    private const val DRAIN_JOIN_MS = 2_000L

    private const val BUFFER_CHARS = 8 * 1024

    /** 等待结果的三选一 */
    internal sealed class Outcome {
        class Exited(val code: Int) : Outcome()
        object Timeout : Outcome()
        object Cancelled : Outcome()
    }

    /**
     * 等进程退出。
     *
     * 注意不能用「一次性等满整个 timeout」：那样期间置的取消标志要等超时到点才生效，
     * 用户点了"停止"却要干等半分钟，体验上等同于没有取消。所以按 [POLL_INTERVAL_MS]
     * 切片等待，每片之间检查一次取消。
     *
     * @param waitForTimeout Shizuku 自带的 `waitForTimeout(long, TimeUnit)`；普通进程传 null。
     *   不能对 Shizuku 用标准 `waitFor(超时)`：ShizukuRemoteProcess 没重写它，
     *   会落到 JDK 默认实现并抛出 IllegalArgumentException（0.4.7 已踩过）。
     */
    internal fun awaitExit(
        process: Process,
        timeoutMs: Long,
        opId: String?,
        waitForTimeout: java.lang.reflect.Method? = null,
        now: () -> Long = System::currentTimeMillis
    ): Outcome {
        val deadline = now() + timeoutMs.coerceAtLeast(0L)
        val aliveMethod = findMethod(process, "alive")
        // 先试一次再判超时：timeoutMs=0 时也要把「立刻退出的进程」的退出码拿到，
        // 否则 `echo hi` 这种瞬间结束的命令会被误报成超时。
        var first = true
        while (true) {
            if (OpRegistry.isCancelled(opId)) return Outcome.Cancelled

            val remaining = deadline - now()
            if (!first && remaining <= 0) return Outcome.Timeout

            val slice = if (remaining <= 0) 0L else minOf(remaining, POLL_INTERVAL_MS)
            first = false

            if (waitSlice(process, slice, waitForTimeout, aliveMethod)) {
                return Outcome.Exited(exitCodeOrNull(process))
            }
        }
    }

    private fun findMethod(target: Any, name: String, vararg params: Class<*>): java.lang.reflect.Method? =
        try {
            target.javaClass.getMethod(name, *params).apply { isAccessible = true }
        } catch (t: Throwable) {
            null
        }

    /**
     * 等一个时间片；返回进程是否已退出。
     *
     * 优先级：Shizuku 的 waitForTimeout → 轮询 alive() → 标准 waitFor(超时)。
     * 中间那条不是多余的：0.4.7 之前 Shizuku 的哪个方法能用并不确定，
     * 两条都试才不至于在某些版本上直接失败。
     */
    private fun waitSlice(
        process: Process,
        sliceMs: Long,
        waitForTimeout: java.lang.reflect.Method?,
        aliveMethod: java.lang.reflect.Method?
    ): Boolean {
        val ms = sliceMs.coerceAtLeast(0L)
        if (waitForTimeout != null) {
            return try {
                when (val r = waitForTimeout.invoke(process, ms, TimeUnit.MILLISECONDS)) {
                    is Boolean -> r
                    else -> !process.isAlive
                }
            } catch (t: Throwable) {
                standardWait(process, ms.coerceAtLeast(1L))
            }
        }
        if (aliveMethod != null) {
            return try {
                if (aliveMethod.invoke(process) == false) {
                    true
                } else {
                    sleepQuietly(ms.coerceAtLeast(1L))
                    false
                }
            } catch (t: Throwable) {
                standardWait(process, ms.coerceAtLeast(1L))
            }
        }
        return standardWait(process, ms.coerceAtLeast(1L))
    }

    private fun sleepQuietly(ms: Long) {
        try {
            Thread.sleep(ms)
        } catch (e: InterruptedException) {
            Thread.currentThread().interrupt()
        }
    }

    /** 标准 Process 等待；Shizuku 进程可能抛异常，兜住后按 isAlive 判断 */
    private fun standardWait(process: Process, ms: Long): Boolean = try {
        process.waitFor(ms, TimeUnit.MILLISECONDS)
    } catch (t: InterruptedException) {
        Thread.currentThread().interrupt()
        !process.isAlive
    } catch (t: Throwable) {
        try {
            Thread.sleep(ms)
        } catch (e: InterruptedException) {
            Thread.currentThread().interrupt()
        }
        !process.isAlive
    }

    private fun exitCodeOrNull(process: Process): Int = try {
        process.exitValue()
    } catch (t: Throwable) {
        -1
    }

    /** 把一条流里过滤掉 ANSI 的文本灌进收集器，并记录读到的原始字节数 */
    private fun pump(source: InputStream, collector: OutputCollector) {
        val counter = CountingStream(source)
        val filter = AnsiFilter()
        try {
            InputStreamReader(counter, StandardCharsets.UTF_8).use { reader ->
                val buf = CharArray(BUFFER_CHARS)
                while (true) {
                    val n = try {
                        reader.read(buf)
                    } catch (t: IOException) {
                        break
                    }
                    if (n < 0) break
                    if (n == 0) continue
                    collector.append(filter.feed(String(buf, 0, n)))
                }
            }
            // 收尾：输出可能停在一个 OSC 序列中间，暂存区里的字符也是可见文本（R18 小项）
            collector.append(filter.flush())
        } catch (t: Throwable) {
            // destroy() 关流属正常收尾，不往 stderr 塞噪音
        }
        collector.bytesRead = counter.count
    }

    /**
     * 执行一个已启动的进程并收尾。
     *
     * @param startedAt 进程启动时刻，用于计算 elapsedMs
     * @param waitForTimeout Shizuku 的反射方法；普通进程传 null
     */
    fun run(
        process: Process,
        kind: String,
        options: ShellOptions,
        startedAt: Long = System.currentTimeMillis(),
        waitForTimeout: java.lang.reflect.Method? = null
    ): ShellResult {
        val limit = OutputCollector.clampLimit(options.maxChars)
        val out = OutputCollector(limit)
        val err = OutputCollector(limit)

        // 自己注册取消位，不依赖调用方先调 OpRegistry.begin：
        // 界面上的「停止」直接走 OpRegistry.cancel(opId)，一旦漏注册就点了没反应
        // （0.4.8 实测踩到过：按钮亮着、命令照样跑完）。重复注册是幂等的。
        OpRegistry.begin(options.opId)
        try {
            val outThread = Thread({ pump(process.inputStream, out) }, "shell-stdout").apply { isDaemon = true }
            val errThread = Thread({ pump(process.errorStream, err) }, "shell-stderr").apply { isDaemon = true }
            outThread.start()
            errThread.start()

            val outcome = awaitExit(process, options.timeoutMs, options.opId, waitForTimeout)

            if (outcome !is Outcome.Exited) {
                process.destroy()
            }
            outThread.join(DRAIN_JOIN_MS)
            errThread.join(DRAIN_JOIN_MS)

            return when (outcome) {
                is Outcome.Exited -> ShellResult(
                    ok = outcome.code == 0,
                    exitCode = outcome.code,
                    stdout = out.text(),
                    stderr = err.text(),
                    kind = kind,
                    elapsedMs = System.currentTimeMillis() - startedAt,
                    truncated = out.truncated || err.truncated,
                    stdoutBytes = out.bytesRead,
                    stderrBytes = err.bytesRead,
                    cancelled = false,
                    droppedChars = out.droppedChars + err.droppedChars
                )

                is Outcome.Timeout -> ShellResult(
                    ok = false,
                    exitCode = -1,
                    stdout = out.text(),
                    stderr = "超时（${options.timeoutMs}ms）",
                    kind = kind,
                    elapsedMs = System.currentTimeMillis() - startedAt,
                    truncated = out.truncated,
                    stdoutBytes = out.bytesRead,
                    stderrBytes = err.bytesRead,
                    cancelled = false,
                    droppedChars = out.droppedChars + err.droppedChars
                )

                is Outcome.Cancelled -> ShellResult(
                    ok = false,
                    exitCode = -1,
                    stdout = out.text(),
                    stderr = "已取消",
                    kind = kind,
                    elapsedMs = System.currentTimeMillis() - startedAt,
                    truncated = out.truncated,
                    stdoutBytes = out.bytesRead,
                    stderrBytes = err.bytesRead,
                    cancelled = true,
                    droppedChars = out.droppedChars + err.droppedChars
                )
            }
        } finally {
            OpRegistry.end(options.opId)
        }
    }
}
