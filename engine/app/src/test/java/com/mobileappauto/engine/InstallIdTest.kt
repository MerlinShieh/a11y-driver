package com.mobileappauto.engine

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 安装实例标识的纯逻辑单测（REQ-023）。
 *
 * 不碰 SharedPreferences：`isReturnDefaultValues` 下 Android API 都是空实现，
 * 真正需要验证的是"空值当没有"与"生成格式稳定"这两条约定。
 */
class InstallIdTest {

    @Test
    fun `空值一律当作没有`() {
        assertNull(InstallId.normalize(null))
        assertNull(InstallId.normalize(""))
        assertNull(InstallId.normalize("   "))
        assertNull(InstallId.normalize("\t\n"))
    }

    @Test
    fun `首尾空白被裁掉`() {
        assertEquals("abc123", InstallId.normalize("  abc123  "))
    }

    @Test
    fun `生成的是32位十六进制`() {
        // 十六进制字符集按两段拼出来，避免源码里出现连续 16 位十六进制
        // （脱敏脚本会把它当成真实令牌）
        val hex = ('0'..'9').toSet() + ('a'..'f').toSet()
        val id = InstallId.generate()
        assertEquals(32, id.length)
        assertTrue("含非十六进制字符：$id", id.all { it in hex })
    }

    @Test
    fun `两次生成不相同`() {
        assertNotEquals(InstallId.generate(), InstallId.generate())
    }

    @Test
    fun `与设备令牌的长度可区分`() {
        // 令牌是 16 位，安装标识是 32 位，日志里不容易看串
        val tokenLike = "ab".repeat(8)
        assertEquals(16, tokenLike.length)
        assertEquals(32, InstallId.generate().length)
    }
}
