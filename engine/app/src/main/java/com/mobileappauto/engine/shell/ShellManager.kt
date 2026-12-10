package com.mobileappauto.engine.shell

import android.content.Context
import com.mobileappauto.engine.Logx
import org.json.JSONObject

/**
 * 设备侧 shell 能力探测与路由。
 * 探测顺序：Shizuku → root → 无。
 */
object ShellManager {

    private const val MODULE = "Shell"

    @Volatile
    private var current: ShellProvider? = null

    /**
     * 启动路径上的探测：**只探 Shizuku**。
     *
     * root 探测要跑 `su -c id`，在装了超级用户管理器的设备上会弹授权框。
     * 之前把它放在这里，结果每次点「启动执行引擎」都先弹一个 root 授权框，
     * 与用户想做的操作毫无关系。root 改成显式调用 [probeRoot]。
     */
    fun init(context: Context) {
        val previous = current
        val detected = if (ShizukuShell.isAvailable(context)) ShizukuShell else null
        current = detected
        if (previous?.kind != detected?.kind) {
            Logx.i(MODULE, "shell provider = ${detected?.kind ?: "none"}")
        }
    }

    /**
     * 显式探测 root：**会弹出超级用户授权框**，只能由用户主动触发。
     * 返回探测后的 provider 类型。
     */
    fun probeRoot(context: Context): String {
        if (current == null && RootShell.isAvailable(context)) {
            current = RootShell
            Logx.i(MODULE, "shell provider = root（用户主动检测）")
        }
        return kind()
    }

    fun provider(): ShellProvider? = current

    fun kind(): String = current?.kind ?: "none"

    fun available(): Boolean = current != null

    fun exec(command: String, timeoutMs: Long = 30_000): ShellResult =
        exec(command, ShellOptions(timeoutMs = timeoutMs))

    fun exec(command: String, options: ShellOptions): ShellResult {
        val p = current
            ?: return ShellResult(false, -1, "", "SHELL_UNAVAILABLE", "none", 0)
        return p.exec(command, options)
    }

    fun capabilities(): JSONObject = JSONObject()
        .put("available", available())
        .put("kind", kind())
        .put("via", "on-device")
        .put("maxOutputChars", OutputCollector.DEFAULT_LIMIT)
        .put("maxOutputCharsLimit", OutputCollector.MAX_LIMIT)
        .put(
            "hint",
            if (available()) {
                ""
            } else {
                "未检测到 Shizuku / root。root 需在界面点『检测 root』主动触发" +
                    "（会弹授权框）；或改用 PC 侧 ADB 通道"
            }
        )
}
