package com.mobileappauto.engine.shell

import android.content.Context
import android.content.pm.PackageManager
import rikka.shizuku.Shizuku

/**
 * 通过 Shizuku 以 shell 身份执行命令。
 *
 * 前提：用户装有 Shizuku 并已激活（Android 11+ 可用"无线调试"在手机上完成，无需电脑），
 * 且本应用已获得 Shizuku 授权。
 *
 * 说明：13.x 的 SDK 把 Shizuku.newProcess 收成了 private，这里用反射调用；
 * 拿不到就明确返回 SHIZUKU_PROCESS_UNSUPPORTED，不做静默降级。
 *
 * 等待退出**必须用 Shizuku 自己的 `waitForTimeout`，不能用 `Process.waitFor(超时)`**：
 * ShizukuRemoteProcess 没有重写 timeout 版 waitFor，落到 java.lang.Process 的默认实现，
 * 而默认实现轮询 exitValue() 且只捕获 IllegalThreadStateException；Shizuku 抛出的是
 * IllegalArgumentException("process hasn't exited")，不被捕获，直接炸给调用方。
 * 症状是任何命令都在几毫秒内失败、exit=-1、stderr 只有这一行堆栈。见 CHANGELOG 0.4.7。
 *
 * 读流与超时/取消的公共逻辑在 [ProcessRunner]，这里只负责"怎么造出进程"。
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

    private fun findWaitForTimeout(process: Process): java.lang.reflect.Method? = try {
        process.javaClass.getMethod(
            "waitForTimeout", Long::class.javaPrimitiveType!!, java.util.concurrent.TimeUnit::class.java
        ).apply { isAccessible = true }
    } catch (t: Throwable) {
        null
    }

    /**
     * 等进程退出，返回退出码；超时或被取消返回 null。
     *
     * 保留这个入口是为了让 0.4.7 的单元测试继续有效——真正的切片等待已挪到
     * [ProcessRunner.awaitExit]，这里只做一次「单轮到超时」的等价调用。
     */
    internal fun awaitExit(process: Process, timeoutMs: Long): Int? =
        when (val outcome = ProcessRunner.awaitExit(process, timeoutMs, null, findWaitForTimeout(process))) {
            is ProcessRunner.Outcome.Exited -> outcome.code
            else -> null
        }

    override fun exec(command: String, timeoutMs: Long): ShellResult =
        exec(command, ShellOptions(timeoutMs = timeoutMs))

    override fun exec(command: String, options: ShellOptions): ShellResult {
        val started = System.currentTimeMillis()
        if (!hasPermission()) {
            return ShellResult(false, -1, "", "SHIZUKU_PERMISSION_DENIED", kind, 0)
        }
        val process = newProcess(arrayOf("sh", "-c", command))
            ?: return ShellResult(false, -1, "", "SHIZUKU_PROCESS_UNSUPPORTED", kind, 0)

        return try {
            ProcessRunner.run(process, kind, options, started, findWaitForTimeout(process))
        } catch (t: Throwable) {
            ShellResult(false, -1, "", t.toString(), kind, System.currentTimeMillis() - started)
        }
    }
}
