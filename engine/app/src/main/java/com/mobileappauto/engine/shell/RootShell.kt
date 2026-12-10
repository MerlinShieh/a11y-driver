package com.mobileappauto.engine.shell

import android.content.Context
import java.util.concurrent.TimeUnit

/** 有 su 的设备（测试机、工程机） */
object RootShell : ShellProvider {

    override val kind = "root"

    override fun isAvailable(context: Context): Boolean = try {
        val p = ProcessBuilder("su", "-c", "id").redirectErrorStream(true).start()
        val done = p.waitFor(2, TimeUnit.SECONDS)
        if (!done) {
            p.destroy()
            false
        } else {
            // 探测只要看身份，最多读 256 字节就够，不做全量读
            val buf = ByteArray(256)
            val n = p.inputStream.read(buf)
            val out = if (n > 0) String(buf, 0, n) else ""
            out.contains("uid=0")
        }
    } catch (t: Throwable) {
        false
    }

    override fun exec(command: String, timeoutMs: Long): ShellResult =
        exec(command, ShellOptions(timeoutMs = timeoutMs))

    override fun exec(command: String, options: ShellOptions): ShellResult {
        val started = System.currentTimeMillis()
        return try {
            val p = ProcessBuilder("su", "-c", command).start()
            ProcessRunner.run(p, kind, options, started)
        } catch (t: Throwable) {
            ShellResult(false, -1, "", t.toString(), kind, System.currentTimeMillis() - started)
        }
    }
}
