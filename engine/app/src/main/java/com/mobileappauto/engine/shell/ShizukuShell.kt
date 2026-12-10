package com.mobileappauto.engine.shell

import android.content.Context
import android.content.pm.PackageManager
import rikka.shizuku.Shizuku
import java.util.concurrent.TimeUnit

/**
 * 通过 Shizuku 以 shell 身份执行命令。
 *
 * 前提：用户装有 Shizuku 并已激活（Android 11+ 可用"无线调试"在手机上完成，无需电脑），
 * 且本应用已获得 Shizuku 授权。
 *
 * 说明：13.x 的 SDK 把 Shizuku.newProcess 收成了 private，这里用反射调用；
 * 拿不到就明确返回 SHIZUKU_PROCESS_UNSUPPORTED，不做静默降级。
 *
 * 等待退出**必须用 Shizuku 自己的 [waitForTimeout]，不能用 Process.waitFor(超时)**：
 * ShizukuRemoteProcess 没有重写 timeout 版 waitFor，落到 java.lang.Process 的默认实现，
 * 而默认实现轮询 exitValue() 且只捕获 IllegalThreadStateException；Shizuku 抛出的是
 * IllegalArgumentException("process hasn't exited")，不被捕获，直接炸给调用方。
 * 症状是任何命令都在几毫秒内失败、exit=-1、stderr 只有这一行堆栈。见 CHANGELOG 0.4.7。
 */
object ShizukuShell : ShellProvider {

    override val kind = "shizuku"

    private fun binderAlive(): Boolean = try {
        Shizuku.pingBinder()
    } catch (t: Throwable) {
        false
    }

    fun hasPermission(): Boolean = try {
        binderAlive() && Shizuku.checkSelfPermission() == PackageManager.PERMISSION_GRANTED
    } catch (t: Throwable) {
        false
    }

    fun requestPermission(requestCode: Int, onResult: (Boolean) -> Unit) {
        if (!binderAlive()) {
            onResult(false)
            return
        }
        try {
            Shizuku.addRequestPermissionResultListener { code, grantResult ->
                if (code == requestCode) onResult(grantResult == PackageManager.PERMISSION_GRANTED)
            }
            Shizuku.requestPermission(requestCode)
        } catch (t: Throwable) {
            onResult(false)
        }
    }

    override fun isAvailable(context: Context): Boolean = hasPermission()

    private fun newProcess(command: Array<String>): Process? = try {
        val m = Shizuku::class.java.getDeclaredMethod(
            "newProcess",
            Array<String>::class.java,
            Array<String>::class.java,
            String::class.java
        )
        m.isAccessible = true
        m.invoke(null, command, null, null) as? Process
    } catch (t: Throwable) {
        null
    }

    /** 轮询 alive() 的间隔；仅在拿不到 waitForTimeout 时才走这条路 */
    private const val POLL_INTERVAL_MS = 50L

    /** 读流的线程最多等这么久（进程退出后流会关，正常是立刻返回） */
    private const val STREAM_JOIN_MS = 2_000L

    private fun findMethod(target: Any, name: String, vararg params: Class<*>): java.lang.reflect.Method? =
        try {
            target.javaClass.getMethod(name, *params).apply { isAccessible = true }
        } catch (t: Throwable) {
            null
        }

    private fun exitCodeOrNull(process: Process): Int = try {
        process.exitValue()
    } catch (t: Throwable) {
        -1
    }

    /**
     * 等进程退出，返回退出码；超时返回 null。
     *
     * 三条路径按可靠性排序：
     *  1. Shizuku 自带的 `waitForTimeout(long, TimeUnit)` —— 唯一实现正确的超时等待；
     *  2. 轮询 `alive()` —— 拿不到 1 时的退路；
     *  3. 标准 `waitFor(超时)` —— 最后手段，会吞掉下面说的那个异常。
     *
     * 不能直接用第 3 条：`ShizukuRemoteProcess` 没有重写 timeout 版 `waitFor`，
     * 落到 `java.lang.Process` 的默认实现，而默认实现轮询时只捕获
     * `IllegalThreadStateException`；Shizuku 抛的却是
     * `IllegalArgumentException: process hasn't exited`，于是穿透出来。
     */
    internal fun awaitExit(process: Process, timeoutMs: Long): Int? {
        val waitForTimeout = findMethod(
            process, "waitForTimeout", Long::class.javaPrimitiveType!!, TimeUnit::class.java
        )
        if (waitForTimeout != null) {
            val finished = try {
                // 调用本身抛异常时返回 null 并继续往下试，不当成"超时"
                waitForTimeout.invoke(process, timeoutMs, TimeUnit.MILLISECONDS) as? Boolean
                    ?: return null
            } catch (t: Throwable) {
                null
            }
            if (finished != null) {
                return if (finished) exitCodeOrNull(process) else null
            }
        }

        val aliveMethod = findMethod(process, "alive")
        if (aliveMethod != null) {
            val deadline = System.currentTimeMillis() + timeoutMs
            while (true) {
                val alive = try {
                    aliveMethod.invoke(process) as? Boolean
                } catch (t: Throwable) {
                    null
                }
                if (alive == false) return exitCodeOrNull(process)
                if (alive == null) break
                if (System.currentTimeMillis() >= deadline) return null
                try {
                    Thread.sleep(POLL_INTERVAL_MS)
                } catch (t: InterruptedException) {
                    Thread.currentThread().interrupt()
                    return null
                }
            }
        }

        return try {
            val ok = process.waitFor(timeoutMs.coerceAtLeast(0L), TimeUnit.MILLISECONDS)
            if (ok) exitCodeOrNull(process) else null
        } catch (t: Throwable) {
            null
        }
    }

    override fun exec(command: String, timeoutMs: Long): ShellResult {
        val started = System.currentTimeMillis()
        if (!hasPermission()) {
            return ShellResult(false, -1, "", "SHIZUKU_PERMISSION_DENIED", kind, 0)
        }
        val process = newProcess(arrayOf("sh", "-c", command))
            ?: return ShellResult(false, -1, "", "SHIZUKU_PROCESS_UNSUPPORTED", kind, 0)

        val out = StringBuilder()
        val err = StringBuilder()
        // 必须先起读流线程再等待：管道缓冲区写满后进程会阻塞在写上，永远退不出去
        val outThread = Thread {
            try {
                process.inputStream.bufferedReader().use { out.append(it.readText()) }
            } catch (t: Throwable) {
                // 流被关闭属正常收尾，不往 stderr 里塞噪音
            }
        }
        val errThread = Thread {
            try {
                process.errorStream.bufferedReader().use { err.append(it.readText()) }
            } catch (t: Throwable) {
            }
        }
        outThread.start()
        errThread.start()

        return try {
            val exitCode = awaitExit(process, timeoutMs)
            if (exitCode == null) {
                process.destroy()
                outThread.join(STREAM_JOIN_MS)
                errThread.join(STREAM_JOIN_MS)
                return ShellResult(
                    false, -1, out.toString(), "超时（${timeoutMs}ms）", kind,
                    System.currentTimeMillis() - started
                )
            }
            outThread.join(STREAM_JOIN_MS)
            errThread.join(STREAM_JOIN_MS)
            ShellResult(
                exitCode == 0, exitCode, out.toString(), err.toString(), kind,
                System.currentTimeMillis() - started
            )
        } catch (t: Throwable) {
            ShellResult(false, -1, out.toString(), t.toString(), kind, System.currentTimeMillis() - started)
        }
    }
}

