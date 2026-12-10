package com.mobileappauto.engine

/**
 * 令牌强度策略（复查报告 S2）。
 *
 * 默认令牌是 64 位安全随机，强度足够；但界面原本允许用户改成 `1`、`abc` 这类弱值，
 * 而 server 模式默认监听 `0.0.0.0`，同网段任何人暴力枚举几次就能拿到屏幕读写权限。
 *
 * 这里把"什么算够用"收敛成一处纯逻辑：界面保存和 [EngineService.setToken] 都走它，
 * 避免出现"界面拦住、代码放行"的两套标准。空串是合法输入（表示恢复随机令牌）。
 */
object TokenPolicy {

    /** 长度下限：16 位十六进制 ≈ 64 位熵，与默认令牌一致。 */
    const val MIN_LENGTH = 16

    /** 长度上限：再长也不会更安全，只会让粘贴和日志排查变困难。 */
    const val MAX_LENGTH = 64

    /**
     * 不同字符数下限。
     *
     * 长度本身不等于熵：`aaaaaaaaaaaaaaaa` 长度达标但几乎无熵（二次复核 R5）。// desensitize:ignore
     * 随机 16 位十六进制的不同字符数期望约 10，取 6 不会误伤，却能挡掉
     * "同一个字符重复"和"几个字符循环"这两类典型弱令牌。
     */
    const val MIN_DISTINCT = 6

    /**
     * 校验用户输入的自定义令牌。
     *
     * @return `null` 表示合法；否则返回给用户看的中文原因（直接显示在界面上）。
     */
    fun validate(raw: String): String? {
        val token = raw.trim()
        if (token.isEmpty()) return null // 空 = 恢复随机生成
        if (token.length < MIN_LENGTH) {
            return "令牌至少 $MIN_LENGTH 位（当前 ${token.length} 位），太短容易被猜中"
        }
        if (token.length > MAX_LENGTH) {
            return "令牌最长 $MAX_LENGTH 位"
        }
        if (!token.all { c -> c in 'a'..'z' || c in 'A'..'Z' || c in '0'..'9' || c == '-' || c == '_' }) {
            return "令牌只能用字母、数字、- 和 _（不支持中文与符号）"
        }
        val distinct = token.toSet().size
        if (distinct < MIN_DISTINCT) {
            return "令牌太有规律（只有 $distinct 种字符，至少要 $MIN_DISTINCT 种），请用「随机生成新令牌」"
        }
        return null
    }

    /** 是否可以直接用于鉴权（空串不算）。 */
    fun isUsable(raw: String): Boolean = raw.trim().isNotEmpty() && validate(raw) == null
}
