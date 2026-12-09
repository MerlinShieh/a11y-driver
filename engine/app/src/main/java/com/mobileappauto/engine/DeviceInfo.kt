package com.mobileappauto.engine

import android.content.Context
import java.net.Inet4Address
import java.net.NetworkInterface

/**
 * 设备身份信息（REQ-023）。
 *
 * 这里刻意只产出 `Map<String, Any>`：`org.json` 在 JVM 单测里是空实现，
 * 直接把 JSON 拼在这一层就没法测了。JSON 化交给调用方。
 */
object DeviceInfo {

    @Volatile private var appCtx: Context? = null

    fun init(ctx: Context) {
        appCtx = ctx.applicationContext
        InstallId.init(ctx)
    }

    /** `/v1/device` 与反连 `hello` 共用同一份字段，避免两处漂移。 */
    fun fields(
        installId: String,
        model: String,
        brand: String,
        sdk: Int,
        fingerprint: String,
        appVersion: String,
        ip: String
    ): Map<String, Any> = linkedMapOf(
        "install_id" to installId,
        "model" to model,
        "brand" to brand,
        "sdk" to sdk,
        "fingerprint" to fingerprint,
        "app_version" to appVersion,
        "ip" to ip
    )

    /** 当前运行环境的字段；真机上直接调用即可。 */
    fun current(): Map<String, Any> = fields(
        installId = InstallId.get(),
        model = android.os.Build.MODEL ?: "",
        brand = android.os.Build.BRAND ?: "",
        sdk = android.os.Build.VERSION.SDK_INT,
        fingerprint = android.os.Build.FINGERPRINT ?: "",
        appVersion = appCtx?.let { appVersion(it) } ?: "",
        ip = ipv4()
    )

    /** 多开模拟器下这里会全是 10.0.2.15，故只作展示用，绝不参与身份判断。 */
    fun ipv4(): String {
        return try {
            NetworkInterface.getNetworkInterfaces()
                .asSequence()
                .filter { it.isUp && !it.isLoopback }
                .flatMap { it.inetAddresses.asSequence() }
                .filterIsInstance<Inet4Address>()
                .map { it.hostAddress ?: "" }
                .firstOrNull { it.isNotEmpty() && !it.startsWith("127.") }
                ?: ""
        } catch (t: Throwable) {
            Logx.w("DeviceInfo", "取 IP 失败：${t.message}")
            ""
        }
    }

    fun appVersion(ctx: Context): String {
        return try {
            ctx.packageManager.getPackageInfo(ctx.packageName, 0).versionName ?: ""
        } catch (t: Throwable) {
            Logx.w("DeviceInfo", "取版本号失败：${t.message}")
            ""
        }
    }
}
