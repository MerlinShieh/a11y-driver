package com.mobileappauto.engine.shell

import org.json.JSONObject

/**
 * 一次 shell 执行的结果。
 *
 * 注意 [stdout] 是**已截断**的展示文本，不是原始输出。原始大小看 [stdoutBytes]，
 * 是否需要提示用户"还有更多"看 [truncated]。这两个值必须一起返回：只给截断后的
 * 字符串，调用方无从判断命令到底吐了多少，会把"只看到一部分"误当成"全部"。
 */
data class ShellResult(
    val ok: Boolean,
    val exitCode: Int,
    val stdout: String,
    val stderr: String,
    val kind: String,
    val elapsedMs: Long,
    /** 输出超出上限、已丢弃中间部分 */
    val truncated: Boolean = false,
    /** 原始 stdout 字节数（截断前） */
    val stdoutBytes: Long = -1L,
    /** 原始 stderr 字节数（截断前） */
    val stderrBytes: Long = -1L,
    /** 被用户取消（不是超时，也不是命令自己退出） */
    val cancelled: Boolean = false,
    /** 因超出上限丢弃的字符数，便于在 UI 上显示"省略了多少" */
    val droppedChars: Int = 0
) {
    fun toJson(): JSONObject = JSONObject()
        .put("ok", ok)
        .put("exitCode", exitCode)
        .put("stdout", stdout)
        .put("stderr", stderr)
        .put("kind", kind)
        .put("elapsedMs", elapsedMs)
        .put("truncated", truncated)
        .put("stdoutBytes", stdoutBytes)
        .put("stderrBytes", stderrBytes)
        .put("cancelled", cancelled)
        .put("droppedChars", droppedChars)
}
