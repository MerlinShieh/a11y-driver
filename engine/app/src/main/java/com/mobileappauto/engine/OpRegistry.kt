package com.mobileappauto.engine

/**
 * 操作注册表：让长任务可被外部取消。
 *
 * 每个长任务在开始时用 `opId` 注册一个取消位，执行过程中轮询 `isCancelled`；
 * 另一个 HTTP 请求调用 `/v1/cancel` 置位即可中断。
 *
 * 纯 JVM 实现，不依赖 Android，可单元测试。
 */
object OpRegistry {

    /** 一个取消位 + 注册层数 */
    private class Entry {
        val flag = java.util.concurrent.atomic.AtomicBoolean(false)

        /** 还有几层在用这个 opId；只有归零才真正清理 */
        var count = 1
    }

    private val ops = java.util.concurrent.ConcurrentHashMap<String, Entry>()

    /**
     * 注册一个操作；id 为空则忽略（不允许取消）。
     *
     * 用引用计数而不是直接覆盖：同一个 opId 可能被内外两层先后注册
     * （HTTP 的 withOp 一层、ProcessRunner 一层），覆盖会把已置位的取消标志重置成 false，
     * 用户在两层之间点的那次「停止」就被静默丢掉了。
     */
    fun begin(id: String?) {
        if (id.isNullOrBlank()) return
        ops.compute(id) { _, entry ->
            val current = entry ?: Entry()
            if (entry != null) current.count += 1
            current
        }
    }

    /** 结束一层；最后一层结束时才清理 */
    fun end(id: String?) {
        if (id.isNullOrBlank()) return
        // 谁先结束就删会把这层还在跑的取消位一起删掉，用户随后点「停止」就没人响应
        ops.computeIfPresent(id) { _, entry ->
            entry.count -= 1
            if (entry.count <= 0) null else entry
        }
    }

    /** 取消指定操作，返回是否命中 */
    fun cancel(id: String): Boolean {
        val flag = ops[id]?.flag ?: return false
        flag.set(true)
        return true
    }

    /** 取消全部，返回数量 */
    fun cancelAll(): Int {
        var n = 0
        ops.forEach { (_, entry) ->
            entry.flag.set(true)
            n++
        }
        return n
    }

    fun isCancelled(id: String?): Boolean {
        if (id.isNullOrBlank()) return false
        return ops[id]?.flag?.get() == true
    }

    /** 当前在跑的操作 id 列表（排查用） */
    fun running(): List<String> = ops.keys.toList()


    /** 仅测试用：清空 */
    fun clear() {
        ops.clear()
    }
}
