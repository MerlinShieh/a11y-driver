package com.mobileappauto.engine

import com.mobileappauto.engine.shell.ShizukuShell
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayInputStream
import java.io.InputStream
import java.io.OutputStream
import java.util.concurrent.TimeUnit

/**
 * Shizuku 的进程等待（0.4.7 修复）。
 *
 * 线上症状：装了 Shizuku 并授权后，任何命令都在 4~5ms 内失败，
 * `exit=-1 kind=shizuku`，stderr 只有一行
 * `java.lang.IllegalArgumentException: process hasn't exited`。
 *
 * 根因：`rikka.shizuku.ShizukuRemoteProcess` **没有重写** `Process.waitFor(long, TimeUnit)`，
 * 落回 `java.lang.Process` 的默认实现；默认实现轮询 `exitValue()` 且**只捕获
 * `IllegalThreadStateException`**，而 Shizuku 抛的是 `IllegalArgumentException`，
 * 于是异常穿透到调用方。Shizuku 自己提供了 `waitForTimeout(long, TimeUnit)`，我们漏用了。
 *
 * 下面用假的 Process 把三条等待路径都覆盖住，不依赖真机。
 */
class ShizukuAwaitExitTest {

    /** 只实现 Process 抽象方法；子类按需追加 waitForTimeout / alive */
    private abstract class FakeProcess : Process() {
        var destroyed = false
            private set

        override fun getOutputStream(): OutputStream = OutputStream.nullOutputStream()
        override fun getInputStream(): InputStream = ByteArrayInputStream(ByteArray(0))
        override fun getErrorStream(): InputStream = ByteArrayInputStream(ByteArray(0))
        override fun destroy() {
            destroyed = true
        }
    }

    /** 路径 1：有 waitForTimeout，应直接用，绝不碰 exitValue 的异常 */
    private class WithWaitForTimeout(
        private val finished: Boolean,
        private val code: Int = 0,
        private val exitValueThrows: Boolean = false
    ) : FakeProcess() {
        var calls = 0
            private set

        @Suppress("unused") // 由反射按名字查找
        fun waitForTimeout(timeout: Long, unit: TimeUnit): Boolean {
            calls++
            lastTimeoutMs = unit.toMillis(timeout)
            return finished
        }

        /** 记录底层收到的超时值，用于断言没有把负数传下去 */
        var lastTimeoutMs: Long = -1
            private set

        override fun waitFor(): Int = code
        override fun exitValue(): Int =
            if (exitValueThrows && !finished) {
                throw IllegalArgumentException("process hasn't exited")
            } else {
                code
            }
    }

    /** 路径 2：没有 waitForTimeout，但有 alive()，靠轮询 */
    private class WithAlive(private var aliveFor: Int, private val code: Int = 0) : FakeProcess() {
        var aliveCalls = 0
            private set

        @Suppress("unused")
        fun alive(): Boolean {
            aliveCalls++
            if (aliveFor > 0) {
                aliveFor--
                return true
            }
            return false
        }

        override fun waitFor(): Int = code
        override fun exitValue(): Int = code
    }

    /** 路径 3：两个都没有，只能退回标准 waitFor(超时) */
    private class PlainProcess(private val code: Int = 0) : FakeProcess() {
        override fun waitFor(): Int = code
        override fun waitFor(timeout: Long, unit: TimeUnit): Boolean = true
        override fun exitValue(): Int = code
    }

    @Test
    fun `优先使用 Shizuku 的 waitForTimeout`() {
        val p = WithWaitForTimeout(finished = true, code = 0, exitValueThrows = true)
        assertEquals("应拿到退出码 0", 0, ShizukuShell.awaitExit(p, 5_000))
        assertEquals("必须走 waitForTimeout，不能落到 exitValue 轮询", 1, p.calls)
    }

    @Test
    fun `waitForTimeout 返回 false 表示超时而不是失败`() {
        val p = WithWaitForTimeout(finished = false)
        assertNull("超时应返回 null（调用方据此返回『超时』而非堆栈）", ShizukuShell.awaitExit(p, 5_000))
    }

    @Test
    fun `非零退出码原样返回`() {
        val p = WithWaitForTimeout(finished = true, code = 1)
        assertEquals(1, ShizukuShell.awaitExit(p, 5_000))
    }

    @Test
    fun `没有 waitForTimeout 时退回 alive 轮询`() {
        val p = WithAlive(aliveFor = 2, code = 7)
        assertEquals("轮询到退出后应拿到真实退出码", 7, ShizukuShell.awaitExit(p, 5_000))
        assertTrue("至少轮询一次", p.aliveCalls >= 3)
    }

    @Test
    fun `alive 一直在返回 true 则按超时处理`() {
        val p = WithAlive(aliveFor = Int.MAX_VALUE)
        val startedAt = System.currentTimeMillis()
        assertNull(ShizukuShell.awaitExit(p, 300))
        val elapsed = System.currentTimeMillis() - startedAt
        assertTrue("应在超时附近返回，实际 ${elapsed}ms", elapsed in 200..2_000)
    }

    @Test
    fun `两个特殊方法都没有时退回标准 waitFor`() {
        assertEquals(0, ShizukuShell.awaitExit(PlainProcess(code = 0), 5_000))
    }

    @Test
    fun `超时值不会被当成负数传给底层`() {
        // 防御：上游若传 0 或负数，不应抛异常也不应无限等
        val p = WithWaitForTimeout(finished = false)
        assertNull(ShizukuShell.awaitExit(p, 0))
        assertTrue("传给底层的超时不该是负数，实际 ${p.lastTimeoutMs}", p.lastTimeoutMs >= 0)
    }
}
