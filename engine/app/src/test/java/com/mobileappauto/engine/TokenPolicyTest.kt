package com.mobileappauto.engine

import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 令牌强度策略（复查报告 S2）：弱令牌必须在界面和代码两条路径上都被拦住。
 *
 * `EngineService.setToken()` 直接复用 [TokenPolicy.validate]，所以这里只测纯逻辑；
 * 它的落盘分支在弱令牌时提前 return，不会写进 SharedPreferences。
 */
class TokenPolicyTest {

    @Test
    fun `默认生成的令牌满足策略`() {
        repeat(20) {
            val token = EngineService.randomToken()
            assertNull("默认令牌 $token 应合法", TokenPolicy.validate(token))
        }
    }

    @Test
    fun `弱令牌被拒绝并给出可读原因`() {
        for (weak in listOf("1", "abc", "0123456789abcde")) { // 最后一个是 15 位
            val reason = TokenPolicy.validate(weak)
            assertNotNull("$weak 应被拒绝", reason)
            assertTrue("原因应提到长度: $reason", reason!!.contains("16"))
        }
    }

    @Test
    fun `空串合法表示恢复随机令牌`() {
        assertNull(TokenPolicy.validate(""))
        assertNull(TokenPolicy.validate("   "))
        assertFalse(TokenPolicy.isUsable(""))
    }

    @Test
    fun `长度边界`() {
        assertNull(TokenPolicy.validate("abcdEF01-_234567"))                 // 正好 16
        // 正好 64 位且字符够杂才合法（"a" * 64 会被熵规则挡掉，见下面的用例）
        assertNull(TokenPolicy.validate("abcdEF01-_234567".repeat(4)))  // 正好 64
        assertNotNull(TokenPolicy.validate("a".repeat(TokenPolicy.MAX_LENGTH + 1)))
    }

    @Test
    fun `字符集限制`() {
        assertNull(TokenPolicy.validate("abcdEF01-_2345678"))
        assertNotNull(TokenPolicy.validate("abcd ef01 2345678")) // 空格
        assertNotNull(TokenPolicy.validate("abcd/ef01+2345678")) // 会破坏 URL / 头部
        assertNotNull(TokenPolicy.validate("abcd令牌0123456789"))
    }

    @Test
    fun `长度够但字符太单薄也算弱令牌`() {
        // 二次复核 R5：长度不等于熵，16 个相同字符能通过长度校验却没有强度
        assertNotNull(TokenPolicy.validate("a".repeat(16)))
        assertNotNull(TokenPolicy.validate("ab".repeat(8)))
        assertNotNull(TokenPolicy.validate("abc".repeat(6)))
        // 随机 16 位十六进制的不同字符数期望约 10，不能误伤
        assertNull(TokenPolicy.validate("9f2c7a41d8e05b63"))  // desensitize:ignore
        assertNull(TokenPolicy.validate("abcdEF01-_234567"))
    }

    @Test
    fun `前后空白会被裁掉再校验`() {
        assertNull(TokenPolicy.validate("  abcdEF01-_234567  "))
        assertTrue(TokenPolicy.isUsable(" abcdEF01-_234567 "))
    }
}
