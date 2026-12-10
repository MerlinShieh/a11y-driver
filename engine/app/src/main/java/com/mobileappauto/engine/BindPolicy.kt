package com.mobileappauto.engine

/**
 * 监听地址策略（复查报告 S3）。
 *
 * server 模式默认监听 `0.0.0.0`，同网段任何人都能连上来读屏幕节点、输入文本、截图，
 * 而链路上只有明文 HTTP + 静态令牌。真正解决要上 TLS（协议层改动，另行评估），
 * 这里先给一个零成本的收敛开关：把监听范围限制在设备本机。
 *
 * `127.0.0.1` 模式下 PC 需要通过 `adb forward tcp:7912 tcp:7912`（或
 * `adb reverse`）访问，其它主机直连会被内核拒绝——这是本开关的全部意义。
 */
object BindPolicy {

    /** 全部网卡：局域网 / 模拟器 NAT 都能访问，默认值，保持既有用法不变。 */
    const val ALL = "0.0.0.0"

    /** 仅本机回环：只有 `adb forward` / 设备上的本地进程能连。 */
    const val LOOPBACK = "127.0.0.1"

    /**
     * 只允许这两个值。
     *
     * 不做"任意 IP"是有意的：写错一个字符就监听不到，排查成本远高于收益；
     * 真要绑指定网卡，用 `0.0.0.0` + 系统防火墙更可控。
     */
    fun normalize(raw: String?): String =
        if ((raw ?: "").trim() == LOOPBACK) LOOPBACK else ALL

    /** 界面上显示的中文说明。 */
    fun describe(addr: String): String =
        if (normalize(addr) == LOOPBACK) "仅本机（用 adb forward 访问）" else "全部网络（局域网可访问）"

    /**
     * 改监听地址后要不要重启引擎。
     *
     * 只有"值真的变了 + 引擎正在运行"才重启。引擎没跑的时候在这里重启，
     * 等于用一个设置项把引擎偷偷拉起来，违背"启动必须由用户明确点"的约定
     * （二次复核报告 R3）。
     */
    fun shouldRestart(running: Boolean, current: String, target: String): Boolean =
        running && normalize(current) != normalize(target)
}
