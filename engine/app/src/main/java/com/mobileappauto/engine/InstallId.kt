package com.mobileappauto.engine

import android.content.Context
import java.util.UUID

/**
 * 安装实例标识（REQ-023）。
 *
 * 为什么不拿序列号当设备身份：实测同一台设备可以同时以 `emulator-5554` 与
 * `127.0.0.1:5555` 两条传输出现，且 `ro.serialno` 为空；多开模拟器下设备侧
 * IP 全是 `10.0.2.15`。传输地址只说明「PC 怎么连到它」，不说明「它是谁」。
 *
 * 所以：PC 侧用地址（host:port / USB 序列号）做**操作者可见的句柄**，
 * 引擎侧用这个 ID 做**身份指纹**——两者在注册表里对应起来。地址被换给
 * 另一台设备时，靠这个 ID 能立刻发现（见 `设计-多机管理.md` §3）。
 *
 * 首次调用时生成并持久化；卸载或清除数据后才会变。
 */
object InstallId {
    private const val PREFS = "mae_identity"
    private const val KEY = "install_id"

    @Volatile private var appCtx: Context? = null
    @Volatile private var cached: String? = null

    /** 跟随 ShellManager.init 的写法，在服务与界面启动时各调一次。 */
    fun init(ctx: Context) {
        appCtx = ctx.applicationContext
        get()
    }

    /** 取安装实例 ID；取不到持久化存储时退化为进程内临时值。 */
    fun get(): String {
        cached?.let { return it }
        synchronized(this) {
            cached?.let { return it }

            val ctx = appCtx
            val stored = if (ctx != null) {
                try {
                    ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString(KEY, null)
                } catch (t: Throwable) {
                    Logx.w("InstallId", "读取失败：${t.message}")
                    null
                }
            } else {
                null
            }

            val id = normalize(stored) ?: generate().also { fresh ->
                if (ctx != null) {
                    try {
                        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                            .edit().putString(KEY, fresh).apply()
                        Logx.i("InstallId", "已生成安装标识 $fresh")
                    } catch (t: Throwable) {
                        Logx.w("InstallId", "写入失败，本次运行使用临时值：${t.message}")
                    }
                }
            }
            cached = id
            return id
        }
    }

    /** 空白串一律当作「没有」，避免把 setText 空串之类写进注册表。 */
    fun normalize(stored: String?): String? = stored?.trim()?.takeIf { it.isNotEmpty() }

    /** 32 位十六进制（去掉 UUID 的连字符），比设备令牌长一倍，肉眼不易混淆。 */
    fun generate(): String = UUID.randomUUID().toString().replace("-", "")
}
