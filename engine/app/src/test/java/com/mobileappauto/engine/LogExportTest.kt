package com.mobileappauto.engine

import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 只用纯函数部分（`buildContent`）：真正写文件与分享要 Android 环境。
 */
class LogExportTest {

    private val merged = LogExport.buildContent(
        listOf(
            "mae-20261209-1.log" to "2026-12-09 20:00:00 I Engine 启动\n",
            "mae-20261209-2.log" to "2026-12-09 20:01:00 E Cmd 失败"
        )
    )

    @Test
    fun `带导出头与文件数`() {
        assertTrue(merged.contains("# A11y Driver 日志导出"))
        assertTrue(merged.contains("# 文件数 2"))
    }

    @Test
    fun `每个文件有分隔标题`() {
        assertTrue(merged.contains("===== mae-20261209-1.log ====="))
        assertTrue(merged.contains("===== mae-20261209-2.log ====="))
    }

    @Test
    fun `内容按顺序拼接且不丢行`() {
        val first = merged.indexOf("I Engine 启动")
        val second = merged.indexOf("E Cmd 失败")
        assertTrue(first in 1..merged.length)
        assertTrue(second > first)
    }

    @Test
    fun `结尾没有换行的文件也会补齐`() {
        // 否则下一个分隔标题会粘在最后一行后面
        assertTrue(merged.contains("E Cmd 失败\n"))
    }

    @Test
    fun `空日志列表也能生成合法内容`() {
        val empty = LogExport.buildContent(emptyList())
        assertTrue(empty.contains("# 文件数 0"))
    }
}
