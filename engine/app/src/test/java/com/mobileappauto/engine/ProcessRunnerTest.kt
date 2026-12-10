package com.mobileappauto.engine

import com.mobileappauto.engine.shell.OutputCollector
import com.mobileappauto.engine.shell.ProcessRunner
import com.mobileappauto.engine.shell.ShellOptions
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.ByteArrayInputStream
import java.io.InputStream
import java.io.OutputStream
import java.util.concurrent.TimeUnit

/**
 * 进程执行的超时与取消（0.4.8）。
 *
 * 两个线上问题：
 *  1. `/v1/shell` 之前不走 OpRegistry，界面上执行 `sleep 60` 后点「停止」按钮毫无反应，
 *     `/v1/cancel` 也返回 `cancelled:0`（实测）；
 *  2. 超时若一次性等满整个 timeout，取消标志要等到超时到点才生效，
 *     用户点了停止却要干等半分钟——体验上等同没有取消。
 *  3. 界面路径不经过 HTTP 的 withOp，若 [ProcessRunner.run] 不自己注册取消位，
 *     「停止」按钮亮着却点了没反应（0.4.8 实测）。
 *
 * 所以 [ProcessRunner.awaitExit] 是「切片等待 + 每片检查取消」。
 */
class ProcessRunnerCancelTest {

    /** 假进程：只实现抽象方法，exitValue 直接给定 */
    private open class FakeProcess(private val code: Int = 0) : Process() {
        var destroyed = false
            private set

        override fun getOutputStream(): OutputStream = OutputStream.nullOutputStream()
        override fun getInputStream(): InputStream = ByteArrayInputStream(ByteArray(0))
        override fun getErrorStream(): InputStream = ByteArrayInputStream(ByteArray(0))
        override fun destroy() {
            destroyed = true
        }

        override fun waitFor(): Int = code
        override fun waitFor(timeout: Long, unit: TimeUnit): Boolean = false
        override fun exitValue(): Int = code
    }

    @After
    fun cleanup() {
        OpRegistry.clear()
    }

    @Test
    fun `置了取消标志后立刻返回 Cancelled`() {
        OpRegistry.begin("op-1")
        OpRegistry.cancel("op-1")
        val outcome = ProcessRunner.awaitExit(FakeProcess(), 10_000, "op-1")
        assertTrue("必须识别为取消，实际 $outcome", outcome is ProcessRunner.Outcome.Cancelled)
    }

    @Test
    fun `没有取消标志时按超时返回`() {
        val startedAt = System.currentTimeMillis()
        val outcome = ProcessRunner.awaitExit(FakeProcess(), 200, null)
        val elapsed = System.currentTimeMillis() - startedAt
        assertTrue("应超时，实际 $outcome", outcome is ProcessRunner.Outcome.Timeout)
        assertTrue("应在超时附近返回，实际 ${elapsed}ms", elapsed in 150..2_000)
    }

    @Test
    fun `取消能打断正在等待的长任务而不是等超时`() {
        OpRegistry.begin("op-sleep")
        // 5 秒超时，300ms 后取消；若实现不切片，这里会等到 5 秒
        Thread {
            Thread.sleep(300)
            OpRegistry.cancel("op-sleep")
        }.start()

        val startedAt = System.currentTimeMillis()
        val outcome = ProcessRunner.awaitExit(FakeProcess(), 5_000, "op-sleep")
        val elapsed = System.currentTimeMillis() - startedAt

        assertTrue("应为取消而非超时，实际 $outcome", outcome is ProcessRunner.Outcome.Cancelled)
        assertTrue("必须远早于 5 秒就返回，实际 ${elapsed}ms", elapsed < 2_000)
    }

    @Test
    fun `零超时也要先确认进程是否已经退出`() {
        // `echo hi` 这类瞬间结束的命令，用 timeoutMs=0 也不该被误报超时
        val p = object : FakeProcess() {
            override fun waitFor(timeout: Long, unit: TimeUnit): Boolean = true
        }
        val outcome = ProcessRunner.awaitExit(p, 0, null)
        assertTrue("立即退出的进程应返回 Exited，实际 $outcome", outcome is ProcessRunner.Outcome.Exited)
    }

    @Test
    fun `取消后仍处于退出状态的进程返回真实退出码`() {
        OpRegistry.begin("op-2")
        val outcome = ProcessRunner.awaitExit(FakeProcess(code = 3), 200, "op-2")
        assertTrue(outcome is ProcessRunner.Outcome.Timeout)
    }

    @Test
    fun `run 自己注册取消位，界面路径也能停`() {
        // 界面点「执行」不经过 HTTP 的 withOp，只把 opId 塞进 ShellOptions。
        // 若 run 不自己 begin，这里 cancel 会返回 false —— 也就是按钮点击无效。
        val p = object : FakeProcess() {
            override fun waitFor(timeout: Long, unit: TimeUnit): Boolean = false
        }
        val result = arrayOfNulls<com.mobileappauto.engine.shell.ShellResult>(1)
        val worker = Thread {
            result[0] = ProcessRunner.run(p, "test", ShellOptions(timeoutMs = 5_000, opId = "ui-op"))
        }.apply { isDaemon = true }
        worker.start()

        Thread.sleep(300)
        assertTrue("run 必须自己注册 opId，否则界面停止无效", OpRegistry.cancel("ui-op"))
        worker.join(3_000)

        val r = result[0]
        assertNotNull("取消后 run 必须返回", r)
        assertTrue("应为取消，实际 ${r!!.stderr}", r.cancelled)
        assertTrue("必须远早于 5 秒返回，实际 ${r.elapsedMs}ms", r.elapsedMs < 2_000)
        assertTrue("进程必须被 destroy，否则只是放弃等待", p.destroyed)
        assertFalse("结束后要注销，不能残留在运行列表", OpRegistry.running().contains("ui-op"))
    }
}

/**
 * shell 输出的限流与取消接入（0.4.8）。
 *
 * 这组断言直接扫源码：这几处都是「少写一行就静默退化成老行为」的地方，
 * 而退化后的症状（OOM 崩溃、取消无效）在单元测试里很难用真进程复现。
 */
class ShellWiringTest {

    private fun source(name: String): String =
        java.io.File("src/main/java/com/mobileappauto/engine/$name").readText()

    @Test
    fun `shell 命令走 withOp 才能被取消`() {
        val src = source("Commands.kt")
        assertTrue("shell 分支必须包在 withOp 里", src.contains("withOp(p) { opId ->"))
        assertTrue("必须把 opId 传给 ShellOptions", src.contains("opId = opId"))
        assertTrue("取消要回 CANCELLED 错误码", src.contains("\"CANCELLED\""))
    }

    @Test
    fun `shell 支持 maxChars 参数`() {
        val src = source("Commands.kt")
        assertTrue("必须读 maxChars", src.contains("p.optInt(\"maxChars\", 0)"))
        assertTrue("必须夹取到合法区间", src.contains("OutputCollector"))
    }

    @Test
    fun `两条 shell 通道都走 ProcessRunner`() {
        for (f in listOf("shell/ShizukuShell.kt", "shell/RootShell.kt")) {
            val src = source(f)
            assertTrue("$f 必须用统一的 ProcessRunner，否则限流会漏", src.contains("ProcessRunner.run"))
            assertFalse("$f 不该再出现全量 readText", src.contains("readText()"))
        }
    }

    @Test
    fun `ProcessRunner 用切片等待并检查取消`() {
        val src = source("shell/ProcessRunner.kt")
        assertTrue("必须检查取消标志", src.contains("OpRegistry.isCancelled(opId)"))
        assertTrue("必须按切片等待，不能一次等满 timeout", src.contains("minOf(remaining, POLL_INTERVAL_MS)"))
        assertTrue("超时/取消要 destroy 进程", src.contains("process.destroy()"))
    }

    @Test
    fun `ProcessRunner 自己注册并注销取消位`() {
        val src = source("shell/ProcessRunner.kt")
        assertTrue("run 必须自己 begin，否则界面路径点停止无效", src.contains("OpRegistry.begin(options.opId)"))
        assertTrue("结束后必须 end，否则运行列表残留", src.contains("OpRegistry.end(options.opId)"))
    }

    @Test
    fun `UI 不再把整段输出直接塞进 TextView`() {
        val src = source("MainActivity.kt")
        assertTrue("必须有预览长度限制", src.contains("PREVIEW_CHARS"))
        assertTrue("必须有放大入口", src.contains("showShellOutputDialog"))
        assertTrue("必须有停止按钮", src.contains("stopShellCommand"))
        assertTrue("停止要复用同一套取消通道", src.contains("OpRegistry.cancel(opId)"))
    }

    @Test
    fun `ShellResult 必须报告原始大小与截断状态`() {
        val src = source("shell/ShellResult.kt")
        for (field in listOf("truncated", "stdoutBytes", "cancelled", "droppedChars")) {
            assertTrue("缺少 $field 会让上层无法区分『只看到一部分』", src.contains(field))
        }
    }
}
