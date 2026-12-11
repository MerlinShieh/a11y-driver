package com.mobileappauto.engine.shell

/**
 * 流式 ANSI 转义序列过滤器。
 *
 * 为什么要在**读取时**过滤而不是读完再过滤：`top`、`ls --color` 这类命令的输出里
 * 控制码占比很高（实测 `top` 无参数时开头几十字节全是光标定位序列），如果先把它们
 * 计入输出额度，真正的文字会被挤掉一大截。
 *
 * 又因为是流式读，转义序列可能被切在两个 chunk 之间（`ESC` 落在上一个 chunk 末尾、
 * `[` 落在下一个开头），所以必须保留跨 chunk 状态，不能对每个 chunk 单独做正则替换。
 *
 * 纯 JVM 实现，不依赖 Android。
 */
class AnsiFilter {

    private enum class State { NORMAL, ESC, CSI, OSC, OSC_ESC }

    private var state = State.NORMAL

    /** OSC 内容暂存；超过 [MAX_PENDING] 判定为不合法，原样吐出而不是吞掉 */
    private val pending = StringBuilder()

    companion object {
        const val MAX_PENDING = 4096

        private const val ESC = '\u001b'

        /** 一次性过滤整段文本（非流式场景的便捷入口） */
        fun strip(text: String): String = AnsiFilter().feed(text)
    }

    /** 喂入一段文本，返回已过滤的可见文本 */
    fun feed(chunk: String): String {
        if (chunk.isEmpty()) return ""
        val sb = StringBuilder(chunk.length)
        for (c in chunk) {
            when (state) {
                State.NORMAL -> if (c == ESC) state = State.ESC else sb.append(c)

                State.ESC -> state = when (c) {
                    '[' -> State.CSI
                    ']' -> State.OSC
                    ESC -> State.ESC
                    // 孤立/不完整的 ESC 只吃掉自己，字符照常输出。
                    // 流被截断时更常见的是"末尾一个光秃秃的 ESC"，若按两字节序列
                    // 把下一个字符也吞掉，就会静默丢字——比留一个残留字符糟糕得多。
                    else -> { sb.append(c); State.NORMAL }
                }

                State.CSI ->
                    // 参数/中间字节 0x20-0x3F 一律丢弃，终止字节 0x40-0x7E 结束序列
                    state = if (c in '\u0040'..'\u007e') State.NORMAL
                    else if (c == ESC) State.ESC
                    else State.CSI

                State.OSC -> when {
                    c == '\u0007' -> { pending.setLength(0); state = State.NORMAL }  // BEL 结尾
                    c == ESC -> state = State.OSC_ESC                              // 可能是 ESC \
                    else -> {
                        pending.append(c)
                        if (pending.length > MAX_PENDING) {
                            sb.append(pending)
                            pending.setLength(0)
                            state = State.NORMAL
                        }
                    }
                }

                // OSC 的另一个合法结尾是 ESC \；其它情况按序列已结束处理
                State.OSC_ESC -> { pending.setLength(0); state = State.NORMAL }
            }
        }
        if (state == State.NORMAL) pending.setLength(0)
        return sb.toString()
    }

    /**
     * 流结束时收尾：丢弃未闭合的 OSC 内容并复位状态。
     *
     * 为什么是丢弃而不是吐出来：OSC（`ESC ]`）承载的是窗口标题、超链接这类**元数据**，
     * 不是可见文本；输出恰好断在 `\e]0;标题` 中间时，把 `0;标题` 当正文显示反而是脏数据。
     * 这里显式收尾是为了让「一股流结束后复用同一个过滤器」也不会把上一条流的状态带过去。
     */
    fun flush(): String {
        pending.setLength(0)
        state = State.NORMAL
        return ""
    }
}
