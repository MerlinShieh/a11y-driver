package com.mobileappauto.engine

import com.mobileappauto.engine.shell.AnsiFilter
import com.mobileappauto.engine.shell.OutputCollector
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 输出限流（0.4.8）。
 *
 * 线上症状：在 App 里执行 `toybox seq 1 400000`，界面直接崩溃，
 * 日志是 `java.lang.OutOfMemoryError`。原因是 `readText()` 把 2.7 MB 全读进内存，
 * 再原样塞进 `TextView`，而 TextView 要把两百万字符排版成行，内存翻好几倍。
 *
 * 这里的约定：读的时候限流（不是读完再截），超限时保留「头 + 尾」，
 * 中间明确标注省略了多少——用户看 `cat`/`ls -R` 时关心的是最后几行。
 */
class OutputCollectorTest {

    @Test
    fun `小于上限时原样保留且不标截断`() {
        val c = OutputCollector(limit = 1000)
        c.append("hello\nworld")
        assertFalse("没有超出上限就不该标截断", c.truncated)
        assertEquals("hello\nworld", c.text())
    }

    @Test
    fun `超出上限时保留首尾并标出省略量`() {
        val c = OutputCollector(limit = 1000)
        val head = "H".repeat(200)
        val middle = "M".repeat(10_000)
        val tail = "T".repeat(200)
        c.append(head + middle + tail)

        assertTrue("必须标记为截断", c.truncated)
        assertTrue("总字符数要按原始输入计", c.totalChars == 10_400)
        assertEquals("README 里说的省略量应等于丢弃的字符数", 10_400 - 1000, c.droppedChars)

        val text = c.text()
        assertTrue("头部要保留", text.startsWith("H"))
        assertTrue("尾部要保留", text.endsWith("T"))
        assertTrue("中间要有省略说明", text.contains("已省略"))
        assertTrue("输出长度必须被限住，实际 ${text.length}", text.length < 1_200)
    }

    @Test
    fun `分多次 append 与一次 append 结果一致`() {
        val one = OutputCollector(limit = 500).apply { append("x".repeat(5_000)) }
        val many = OutputCollector(limit = 500)
        repeat(50) { many.append("x".repeat(100)) }
        assertEquals("切块方式不该影响最终文本", one.text(), many.text())
        assertEquals(one.totalChars, many.totalChars)
    }

    @Test
    fun `上限会被夹到合理区间`() {
        assertEquals("0 表示用默认值", OutputCollector.DEFAULT_LIMIT, OutputCollector.clampLimit(0))
        assertEquals("负数同样回落默认值", OutputCollector.DEFAULT_LIMIT, OutputCollector.clampLimit(-5))
        assertEquals("过小的值抬到下限", OutputCollector.MIN_LIMIT, OutputCollector.clampLimit(10))
        assertEquals("过大的值压到上限", OutputCollector.MAX_LIMIT, OutputCollector.clampLimit(Int.MAX_VALUE))
        assertEquals(8_192, OutputCollector.clampLimit(8_192))
    }

    @Test
    fun `峰值内存不随输入增长`() {
        // 关键性质：收集器内部只保留 head + tail，与真实输出量脱钩
        val c = OutputCollector(limit = 4_096)
        repeat(1_000) { c.append("y".repeat(1_000)) }
        assertEquals("总字符数照实统计", 1_000_000, c.totalChars)
        assertTrue("保留的文本必须远小于输入，实际 ${c.text().length}", c.text().length < 5_000)
    }

    @Test
    fun `空输入不算截断`() {
        val c = OutputCollector(limit = 100)
        c.append("")
        assertFalse(c.truncated)
        assertEquals("", c.text())
    }
}

/**
 * ANSI 控制码过滤。
 *
 * 症状：`top` 无参数时输出里混着 `ESC[s ESC[999C ESC[H ESC[J` 这类光标定位序列，
 * 直接显示出来是一堆方块，还白白占掉输出额度。
 *
 * 难点在流式：一个转义序列可能被切在两个 chunk 之间，所以必须保持跨 chunk 状态。
 */
class AnsiFilterTest {

    private val esc = '\u001b'

    @Test
    fun `去掉 CSI 颜色码`() {
        assertEquals("红色文字", AnsiFilter.strip("${esc}[31m红色${esc}[0m文字"))
    }

    @Test
    fun `去掉光标定位序列`() {
        val raw = "${esc}[s${esc}[999C${esc}[999B${esc}[6n${esc}[u${esc}[H${esc}[JTasks:"
        assertEquals("Tasks:", AnsiFilter.strip(raw))
    }

    @Test
    fun `跨 chunk 的序列也能正确识别`() {
        val f = AnsiFilter()
        // ESC [ 与参数分成两个 chunk 到达
        val a = f.feed("before${esc}[")
        val b = f.feed("31mred${esc}[0m")
        assertEquals("序列被切断时不能把参数当文字吐出来", "before", a)
        assertEquals("red", b)
    }

    @Test
    fun `OSC 序列被整段吃掉`() {
        val raw = "${esc}]0;窗口标题\u0007正文"
        assertEquals("正文", AnsiFilter.strip(raw))
    }

    @Test
    fun `普通文本不做改动`() {
        assertEquals("plain text 123", AnsiFilter.strip("plain text 123"))
    }

    @Test
    fun `末尾孤立的 ESC 不会吞掉后续文本`() {
        val f = AnsiFilter()
        // 末尾那个 ESC 不是完整序列：已经输出的文字要保留，不能因为状态未闭合就吞掉
        assertEquals("tail", f.feed("tail${esc}"))
        assertEquals("next", f.feed("next"))
    }

    @Test
    fun `流结束时未闭合的 OSC 不会当成正文吐出来`() {
        val f = AnsiFilter()
        // OSC 是元数据（窗口标题/超链接），不是可见文本；断在中间时丢弃，不能显示成 "0;标题"
        assertEquals("", f.feed("${esc}]0;标题"))
        assertEquals("", f.flush())
        assertEquals("收尾后再调用不应重复吐内容", "", f.flush())
        assertEquals("收尾后状态已复位，后续文本照常输出", "next", f.feed("next"))
    }

    @Test
    fun `流结束时已闭合的序列不会重复输出`() {
        val f = AnsiFilter()
        assertEquals("正文", f.feed("${esc}]0;标题\u0007正文"))
        assertEquals("", f.flush())
    }
}
