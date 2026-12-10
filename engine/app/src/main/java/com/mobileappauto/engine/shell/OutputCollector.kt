package com.mobileappauto.engine.shell

/**
 * 有界输出收集器。
 *
 * 为什么必须有它：0.4.7 之前 shell 的输出是 `readText()` 全量读进内存再原样塞进
 * `TextView`，实测一条 `toybox seq 1 400000`（2.7 MB / 40 万行）就能让 App 抛
 * `OutOfMemoryError` 崩掉——TextView 要把两百万字符排成行，内存直接翻几倍。
 *
 * 三条设计取舍：
 *  1. **在读取侧就限流**，不是读完再截。读完再截等于没限——峰值内存已经付了。
 *  2. **超出部分不丢弃尾部**。用户看 `cat` 或 `ls -R` 时，往往关心的正是最后几行
 *     （报错、结论）。所以保留「头 [HEAD_RATIO] + 尾」并在中间标出丢了多少。
 *  3. **不追求精确字节语义**。这里按字符计数，只用于「展示多少」的判断；
 *     真实字节数由 [ShellResult.bytes] 单独统计，两个数不是一回事，不要混用。
 *
 * 纯 JVM 实现，不依赖 Android，可直接单元测试。
 */
class OutputCollector(
    /** 单条流最多保留多少字符（头+尾合计） */
    private val limit: Int = DEFAULT_LIMIT
) {

    companion object {
        /** 默认上限：约 2000 行短输出或几十屏，足够定位问题又不至于撑爆 UI */
        const val DEFAULT_LIMIT = 64 * 1024

        /** 上限的最小值：再小就没法看出发生了什么 */
        const val MIN_LIMIT = 1024

        /** 上限的最大值：超过这个值对「在手机上看」已经没有意义 */
        const val MAX_LIMIT = 4 * 1024 * 1024

        /** 头部占保留量的比例，其余留给尾部 */
        private const val HEAD_RATIO = 0.3

        /** 把调用方传的上限夹到合理区间；0 或负数表示用默认值 */
        fun clampLimit(raw: Int): Int = when {
            raw <= 0 -> DEFAULT_LIMIT
            raw < MIN_LIMIT -> MIN_LIMIT
            raw > MAX_LIMIT -> MAX_LIMIT
            else -> raw
        }

        /** 去 ANSI 转义序列；实现见 [AnsiFilter]，这里只是让调用点少写一个类名 */
        fun stripAnsi(text: String): String = AnsiFilter.strip(text)
    }

    private val head = StringBuilder()
    private val tail = StringBuilder()

    /** 读到的原始字符总数（含被丢弃的） */
    var totalChars: Int = 0
        private set

    /** 真实字节数（按 UTF-8 计），与实际占用内存口径不同，仅供展示 */
    var totalBytes: Long = 0
        private set

    /** 底层流实际读过的字节数；由 [ProcessRunner] 回填，比字符数更接近"文件多大" */
    var bytesRead: Long = 0L

    /** 是否发生过丢弃 */
    val truncated: Boolean
        get() = totalChars > head.length + tail.length

    /** 被丢弃的字符数 */
    val droppedChars: Int
        get() = (totalChars - head.length - tail.length).coerceAtLeast(0)

    val headLimit: Int = (limit * HEAD_RATIO).toInt().coerceAtLeast(1)
    val tailLimit: Int = (limit - headLimit).coerceAtLeast(1)

    /**
     * 追加一段文本。
     *
     * 头部没满就进头部；满了以后进尾部环形区（超了就丢最旧的）。
     * 这样峰值内存始终不超过 limit 的两倍左右，与命令真正输出多少无关。
     */
    fun append(chunk: String) {
        if (chunk.isEmpty()) return
        totalChars += chunk.length
        totalBytes += chunk.toByteArray(Charsets.UTF_8).size.toLong()

        var rest = chunk
        if (head.length < headLimit) {
            val room = headLimit - head.length
            if (rest.length <= room) {
                head.append(rest)
                return
            }
            head.append(rest, 0, room)
            rest = rest.substring(room)
        }
        if (rest.isEmpty()) return

        tail.append(rest)
        if (tail.length > tailLimit) {
            tail.delete(0, tail.length - tailLimit)
        }
    }

    /** 组装最终文本；发生截断时中间插入一行说明 */
    fun text(): String {
        if (!truncated) return head.toString() + tail.toString()
        return buildString {
            append(head)
            append("\n…… 已省略 ")
            append(droppedChars)
            append(" 字符（原输出 ")
            append(totalChars)
            append(" 字符）……\n")
            append(tail)
        }
    }

    override fun toString(): String = text()
}
