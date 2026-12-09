package com.mobileappauto.engine

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 日志策略的纯逻辑单测。
 *
 * 文件读写依赖 Android 环境，这里只钉"哪些级别记、文件怎么命名、什么时候轮转"
 * 这三条约定——它们改错的后果是日志悄悄丢失或磁盘被写满。
 */
class LogxTest {

    @Test
    fun `默认只记INFO及以上`() {
        assertFalse(Logx.levelEnabled(Logx.LEVEL_DEBUG, verbose = false))
        assertTrue(Logx.levelEnabled(Logx.LEVEL_INFO, verbose = false))
        assertTrue(Logx.levelEnabled(Logx.LEVEL_WARN, verbose = false))
        assertTrue(Logx.levelEnabled(Logx.LEVEL_ERROR, verbose = false))
    }

    @Test
    fun `打开开关后记DEBUG`() {
        assertTrue(Logx.levelEnabled(Logx.LEVEL_DEBUG, verbose = true))
        assertTrue(Logx.levelEnabled(Logx.LEVEL_INFO, verbose = true))
    }

    @Test
    fun `文件名按天与序号命名`() {
        assertEquals("mae-20261209-1.log", Logx.fileNameFor("20261209", 1))
        assertEquals("mae-20261209-7.log", Logx.fileNameFor("20261209", 7))
    }

    @Test
    fun `未达上限不轮转`() {
        assertFalse(Logx.shouldRotate(0, 100))
        assertFalse(Logx.shouldRotate(Logx.MAX_FILE_BYTES - 200, 100))
    }

    @Test
    fun `超过上限就轮转`() {
        assertTrue(Logx.shouldRotate(Logx.MAX_FILE_BYTES, 1))
        assertTrue(Logx.shouldRotate(Logx.MAX_FILE_BYTES - 10, 100))
    }

    @Test
    fun `单行格式包含时间级别与模块`() {
        val line = Logx.formatLine("2026-12-09 20:00:00.000", 'I', "Engine", "已启动")
        assertEquals("2026-12-09 20:00:00.000 I Engine 已启动", line)
    }

    @Test
    fun `异常在行尾带上类型与消息`() {
        val line = Logx.formatLine("t", 'E', "Cmd", "失败", IllegalStateException("坏掉了"))
        assertTrue(line.contains("IllegalStateException"))
        assertTrue(line.contains("坏掉了"))
    }

    @Test
    fun `保留文件数是个有限的数`() {
        // 防手滑：这个值决定磁盘占用上限（预计 5 × 1MB）
        assertTrue(Logx.KEEP_FILES in 1..20)
        assertTrue(Logx.MAX_FILE_BYTES in (64 * 1024)..(16 * 1024 * 1024))
    }

    @Test
    fun `没有文件时写第1个`() {
        assertEquals(1, Logx.pickSequence(emptyList()))
    }

    @Test
    fun `已有未满文件时继续追加而不是新建`() {
        // 这条曾经写错过：每次启动都新建一个空文件
        assertEquals(1, Logx.pickSequence(listOf(100L)))
        assertEquals(2, Logx.pickSequence(listOf(Logx.MAX_FILE_BYTES + 1, 100L)))
    }

    @Test
    fun `全部写满才开新文件`() {
        val full = Logx.MAX_FILE_BYTES + 1
        assertEquals(2, Logx.pickSequence(listOf(full)))
        assertEquals(3, Logx.pickSequence(listOf(full, full)))
    }

    @Test
    fun `崩溃记录首行给结论后面给栈`() {
        val lines = Logx.formatCrash("main", IllegalStateException("炸了"))
        assertTrue(lines.first().contains("main"))
        assertTrue(lines.first().contains("IllegalStateException"))
        assertTrue(lines.first().contains("炸了"))
        // 后面要能定位到出事的代码行
        assertTrue(lines.drop(1).any { it.contains("LogxTest") })
    }

    @Test
    fun `崩溃记录不会因为空消息报错`() {
        val lines = Logx.formatCrash("worker", RuntimeException())
        assertTrue(lines.first().contains("(无)"))
    }
}
