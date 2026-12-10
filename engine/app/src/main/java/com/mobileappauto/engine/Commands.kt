package com.mobileappauto.engine

import android.util.Base64
import org.json.JSONArray
import org.json.JSONObject

/**
 * 命令分发：HTTP 网关和反连通道共用同一套语义。
 *
 * 约定：
 *   - 所有可能耗时的命令都接受 `opId`，可通过 `/v1/cancel` 中断
 *   - `click` / `longclick` / `input` 支持 `retries` + `retryIntervalMs`
 *   - 失败一律带结构化 `error`
 */
object Commands {

    private val NO_A11Y_REQUIRED = setOf("ping", "device", "capabilities", "shell", "cancel", "ops")

    /** 单条命令的最长执行时间上限（5 分钟）：超过这个值的 timeoutMs 一律按上限处理 */
    const val MAX_OP_TIMEOUT_MS = 300_000L

    fun exec(cmd: String, p: JSONObject): JSONObject {
        // 只记命令名与参数键，不记参数值：text 里可能是账号、验证码这类内容
        if (Logx.verbose) {
            val keys = p.keys().asSequence().toList().sorted()
            Logx.d("Cmd", "执行 $cmd keys=$keys")
        }

        if (cmd !in NO_A11Y_REQUIRED && !AutoAccessibilityService.isReady()) {
            Logx.w("Cmd", "$cmd 被拒绝：无障碍未就绪")
            return JSONObject().put("ok", false).put("error", "ACCESSIBILITY_NOT_READY")
        }

        return try {
            when (cmd) {
                "ping" -> JSONObject()
                    .put("ok", true)
                    .put("accessibility", AutoAccessibilityService.isReady())
                    .put("package", AutoAccessibilityService.currentPackage)
                    .put("sdk", android.os.Build.VERSION.SDK_INT)

                "capabilities" -> JSONObject()
                    .put("ok", true)
                    .put("ui", JSONObject().put("available", AutoAccessibilityService.isReady()))
                    .put("accessibility", AutoAccessibilityService.isReady())
                    .put("shell", com.mobileappauto.engine.shell.ShellManager.capabilities())

                // 身份查询（REQ-023）：不依赖无障碍，PC 侧可用 adb forward 过来
                // 核对「这个地址背后到底是哪个安装实例」
                "device" -> {
                    val out = JSONObject().put("ok", true)
                    DeviceInfo.current().forEach { (k, v) -> out.put(k, v) }
                    out
                }

                "hierarchy" -> {
                    val tree = NodeDump.dump(
                        maxDepth = p.optInt("maxDepth", 64),
                        maxNodes = p.optInt("maxNodes", 4000),
                        includeInvisible = p.optBoolean("includeInvisible", false)
                    )
                    JSONObject().put("ok", !tree.has("error")).put("data", tree)
                }

                "find" -> withOp(p) { opId ->
                    val selector = Selector.fromJson(p.optJSONObject("selector") ?: JSONObject())
                    selectorError(selector)?.let { return@withOp it }
                    val node = Engine.find(selector, timeoutOf(p, 0L), opId)
                    if (node == null) {
                        JSONObject().put("ok", false).put(
                            "error",
                            if (OpRegistry.isCancelled(opId)) "CANCELLED" else "NOT_FOUND"
                        )
                    } else {
                        JSONObject().put("ok", true).put("node", Engine.summary(node))
                    }
                }

                "findall" -> withOp(p) { opId ->
                    val selector = Selector.fromJson(p.optJSONObject("selector") ?: JSONObject())
                    selectorError(selector)?.let { return@withOp it }
                    val limit = p.optInt("limit", 200)
                    val nodes = Engine.findAll(selector, timeoutOf(p, 0L), limit, opId)
                    val arr = JSONArray()
                    nodes.forEach { arr.put(Engine.summary(it)) }
                    JSONObject().put("ok", true).put("count", nodes.size).put("nodes", arr)
                }

                "wait" -> withOp(p) { opId ->
                    val selector = Selector.fromJson(p.optJSONObject("selector") ?: JSONObject())
                    selectorError(selector)?.let { return@withOp it }
                    val state = p.optString("state", "appear")
                    val wantPresent = state != "gone"
                    val r = Engine.waitFor(selector, wantPresent, timeoutOf(p, 10_000L), opId)
                    JSONObject()
                        .put("ok", r.ok)
                        .put("state", if (r.ok) state else (r.error ?: "timeout").lowercase())
                        .put("elapsedMs", r.elapsedMs)
                        .also { if (!r.ok) it.put("error", r.error) }
                }

                "waitstable" -> withOp(p) { opId ->
                    val r = Engine.waitStable(
                        timeoutOf(p, 5000L),
                        p.optLong("quietMs", 300L),
                        opId
                    )
                    JSONObject()
                        .put("ok", r.ok)
                        .put("elapsedMs", r.elapsedMs)
                        .also { if (!r.ok) it.put("error", r.error) }
                }

                "scroll" -> withOp(p) { opId ->
                    val selector = Selector.fromJson(p.optJSONObject("selector") ?: JSONObject())
                    selectorError(selector)?.let { return@withOp it }
                    val r = Engine.scrollIntoView(
                        selector,
                        p.optBoolean("down", true),
                        p.optInt("maxSwipes", 8),
                        timeoutOf(p, 2000L),
                        opId
                    )
                    if (r.node == null) {
                        JSONObject()
                            .put("ok", false)
                            .put("error", r.error ?: "NOT_FOUND")
                            .put("swipes", r.swipes)
                            .put("elapsedMs", r.elapsedMs)
                    } else {
                        JSONObject()
                            .put("ok", true)
                            .put("node", Engine.summary(r.node))
                            .put("swipes", r.swipes)
                            .put("elapsedMs", r.elapsedMs)
                    }
                }

                "click" -> withOp(p) { opId ->
                    val selector = p.optJSONObject("selector")?.let { Selector.fromJson(it) }
                    if (selector != null) selectorError(selector)?.let { return@withOp it }
                    val x = if (p.has("x")) p.getInt("x") else null
                    val y = if (p.has("y")) p.getInt("y") else null
                    val timeout = timeoutOf(p, 3000L)
                    retrying(p) { Engine.click(selector, x, y, timeout, opId) }
                }

                "longclick" -> withOp(p) { opId ->
                    val selector = Selector.fromJson(p.optJSONObject("selector") ?: JSONObject())
                    selectorError(selector)?.let { return@withOp it }
                    val timeout = timeoutOf(p, 3000L)
                    retrying(p) { Engine.longClick(selector, timeout, opId) }
                }

                "input" -> withOp(p) { opId ->
                    val selector = Selector.fromJson(p.optJSONObject("selector") ?: JSONObject())
                    selectorError(selector)?.let { return@withOp it }
                    val text = p.optString("text", "")
                    val timeout = timeoutOf(p, 3000L)
                    retrying(p) { Engine.setText(selector, text, timeout, opId) }
                }

                "swipe" -> JSONObject().put(
                    "ok",
                    Engine.swipe(
                        p.optInt("x1", 0),
                        p.optInt("y1", 0),
                        p.optInt("x2", 0),
                        p.optInt("y2", 0),
                        p.optLong("durationMs", 300L)
                    )
                )

                "gesture" -> withOp(p) { opId ->
                    val strokes = parseStrokes(p.optJSONArray("strokes"))
                        ?: return@withOp JSONObject().put("ok", false).put("error", "BAD_ARGS")
                    val r = Engine.gesture(strokes, opId)
                    JSONObject()
                        .put("ok", r.ok)
                        .put("elapsedMs", r.elapsedMs)
                        .put("strokes", strokes.size)
                        .also { if (!r.ok) it.put("error", r.error) }
                }

                "drag" -> {
                    val from = p.optJSONArray("from")
                    val to = p.optJSONArray("to")
                    if (from == null || to == null || from.length() < 2 || to.length() < 2) {
                        JSONObject().put("ok", false).put("error", "BAD_ARGS")
                    } else {
                        val started = System.currentTimeMillis()
                        val ok = Engine.drag(
                            from.getInt(0), from.getInt(1),
                            to.getInt(0), to.getInt(1),
                            p.optLong("holdMs", 500L),
                            p.optLong("durationMs", 400L)
                        )
                        JSONObject().put("ok", ok)
                            .put("elapsedMs", System.currentTimeMillis() - started)
                            .also { if (!ok) it.put("error", "ACTION_FAILED") }
                    }
                }

                "pinch" -> {
                    val center = p.optJSONArray("center")
                    if (center == null || center.length() < 2) {
                        JSONObject().put("ok", false).put("error", "BAD_ARGS")
                    } else {
                        val started = System.currentTimeMillis()
                        val ok = Engine.pinch(
                            center.getInt(0), center.getInt(1),
                            p.optInt("fromRadius", 200),
                            p.optInt("toRadius", 600),
                            p.optLong("durationMs", 400L)
                        )
                        JSONObject().put("ok", ok)
                            .put("elapsedMs", System.currentTimeMillis() - started)
                            .also { if (!ok) it.put("error", "ACTION_FAILED") }
                    }
                }

                "global" -> JSONObject().put("ok", Engine.global(p.optString("action", "")))

                "app.current" -> JSONObject().put("ok", true).put("package", Engine.currentPackage())

                "app.start" -> JSONObject().put("ok", Engine.appStart(p.optString("package", "")))

                "screenshot" -> {
                    val selector = p.optJSONObject("selector")?.let { Selector.fromJson(it) }
                    if (selector != null) selectorError(selector)?.let { return it }
                    val padding = p.optInt("padding", 0)
                    val raw = p.optString("format", "png") == "raw"

                    // 先找节点，再截图——这样错误码能区分"没找到"和"截不了"
                    var node: android.view.accessibility.AccessibilityNodeInfo? = null
                    if (selector != null) {
                        if (selector.isEmpty()) {
                            return JSONObject().put("ok", false).put("error", "BAD_ARGS")
                        }
                        node = Engine.find(selector, timeoutOf(p, 3000L))
                        if (node == null) {
                            return JSONObject().put("ok", false).put("error", "NODE_NOT_FOUND")
                        }
                    }

                    val bmp = if (node != null) {
                        Engine.cropBitmap(node, padding)
                    } else {
                        Engine.screenshotBitmap()
                    }

                    if (bmp == null) {
                        JSONObject().put("ok", false).put("error", "SCREENSHOT_FAILED")
                    } else {
                        try {
                            val width = bmp.width
                            val height = bmp.height
                            if (raw) {
                                // 原始 RGBA：PC 侧无需图像库即可做像素级对比
                                val size = bmp.byteCount
                                val buffer = java.nio.ByteBuffer.allocate(size)
                                bmp.copyPixelsToBuffer(buffer)
                                JSONObject()
                                    .put("ok", true)
                                    .put("format", "raw")
                                    .put("width", width)
                                    .put("height", height)
                                    .put("base64", Base64.encodeToString(buffer.array(), Base64.NO_WRAP))
                            } else {
                                val bos = java.io.ByteArrayOutputStream()
                                bmp.compress(android.graphics.Bitmap.CompressFormat.PNG, 100, bos)
                                JSONObject()
                                    .put("ok", true)
                                    .put("format", "png")
                                    .put("width", width)
                                    .put("height", height)
                                    .put("base64", Base64.encodeToString(bos.toByteArray(), Base64.NO_WRAP))
                            }
                        } finally {
                            bmp.recycle()
                        }
                    }
                }

                "shell" -> {
                    // 不要叫 cmd：会遮蔽外层 when(cmd) 的 `cmd`（编译器会警告）
                    val shellCmd = p.optString("cmd", "")
                    if (shellCmd.isBlank()) {
                        JSONObject().put("ok", false).put("error", "EMPTY_CMD")
                    } else {
                        // 走 withOp 才能被 /v1/cancel 打断：之前 shell 不在注册表里，
                        // 界面上点不动的长命令只能等超时。
                        withOp(p) { opId ->
                            val result = com.mobileappauto.engine.shell.ShellManager.exec(
                                shellCmd,
                                com.mobileappauto.engine.shell.ShellOptions(
                                    timeoutMs = timeoutOf(p, 30_000L),
                                    maxChars = com.mobileappauto.engine.shell.OutputCollector
                                        .clampLimit(p.optInt("maxChars", 0)),
                                    opId = opId
                                )
                            )
                            val out = result.toJson()
                            // 失败时要给出错误码，否则上层只能看到 ok=false + 空 error（会显示 UNKNOWN）
                            if (!result.ok) {
                                out.put(
                                    "error",
                                    when {
                                        result.cancelled -> "CANCELLED"
                                        result.kind == "none" -> "SHELL_UNAVAILABLE"
                                        else -> "SHELL_FAILED"
                                    }
                                )
                            }
                            out
                        }
                    }
                }

                "cancel" -> {
                    if (p.optBoolean("all", false)) {
                        JSONObject().put("ok", true).put("cancelled", OpRegistry.cancelAll())
                    } else {
                        val id = p.optString("opId", "")
                        if (id.isBlank()) {
                            JSONObject().put("ok", false).put("error", "BAD_ARGS")
                        } else {
                            val hit = OpRegistry.cancel(id)
                            JSONObject().put("ok", hit).put("cancelled", if (hit) 1 else 0)
                        }
                    }
                }

                "ops" -> {
                    val arr = JSONArray()
                    OpRegistry.running().forEach { arr.put(it) }
                    JSONObject().put("ok", true).put("running", arr)
                }

                else -> JSONObject().put("ok", false).put("error", "UNKNOWN_COMMAND").put("cmd", cmd)
            }
        } catch (t: Throwable) {
            // 这类异常原来被吞成一行 error 字符串，排查时完全看不到栈
            Logx.e("Cmd", "$cmd 执行异常", t)
            JSONObject().put("ok", false).put("error", t.toString())
        }
    }

    /** 注册/注销 opId，保证异常时也能清理 */
    private inline fun withOp(p: JSONObject, block: (String?) -> JSONObject): JSONObject {
        val opId = p.optString("opId", "").ifBlank { null }
        OpRegistry.begin(opId)
        return try {
            block(opId)
        } finally {
            OpRegistry.end(opId)
        }
    }

    /**
     * 非法正则的选择器直接拒绝（BAD_ARGS）。
     *
     * 不能"跳过这个条件"：`textMatches="["` 退化成匹配全部节点后，click 会点到
     * 界面上第一个可点控件，属于危险静默错误。返回 null 表示选择器可用。
     */
    private fun selectorError(selector: Selector): JSONObject? =
        if (selector.isValid()) null
        else JSONObject()
            .put("ok", false)
            .put("error", "BAD_ARGS")
            .put("field", selector.invalidRegex)
            .put("message", "选择器正则非法：${selector.invalidRegex}")

    /**
     * 读 timeoutMs 并夹到 [0, MAX_OP_TIMEOUT_MS]。
     * 不设上限时调用方（或脚本 bug）传个 10 分钟，会把线程池里的线程长期占住，
     * 后续命令（包括 cancel 之外的普通命令）只能排队——见复查报告 F3。
     */
    private fun timeoutOf(p: JSONObject, default: Long): Long {
        val raw = p.optLong("timeoutMs", default)
        if (raw <= 0L) return default // 0/负数按"未指定"处理，别变成立即超时
        return raw.coerceAtMost(MAX_OP_TIMEOUT_MS)
    }

    /** 在重试策略下执行一个动作 */
    private fun retrying(p: JSONObject, block: () -> OpResult): JSONObject {
        val retries = p.optInt("retries", 0)
        val interval = p.optLong("retryIntervalMs", 300L)
        val maxAttempts = RetryPolicy.attempts(retries)

        var attempt = 0
        var last: OpResult = OpResult.fail("UNKNOWN")
        var totalElapsed = 0L

        while (attempt < maxAttempts) {
            last = block()
            totalElapsed += last.elapsedMs
            if (last.ok) {
                return JSONObject()
                    .put("ok", true)
                    .put("attempts", attempt + 1)
                    .put("elapsedMs", totalElapsed)
            }
            if (!RetryPolicy.shouldRetry(attempt, retries, last.error)) break
            attempt++
            if (attempt < maxAttempts) {
                try {
                    Thread.sleep(interval.coerceIn(0L, 5000L))
                } catch (e: InterruptedException) {
                    Thread.currentThread().interrupt()
                    break
                }
            }
        }

        return JSONObject()
            .put("ok", false)
            .put("error", last.error ?: "UNKNOWN")
            .put("attempts", attempt + 1)
            .put("elapsedMs", totalElapsed)
    }

    /** 解析 strokes：[{"points":[[x,y],...],"startDelayMs":0,"durationMs":300}, ...] */
    private fun parseStrokes(arr: JSONArray?): List<Stroke>? {
        if (arr == null || arr.length() == 0) return null
        val out = ArrayList<Stroke>()
        for (i in 0 until arr.length()) {
            val obj = arr.optJSONObject(i) ?: return null
            val pts = obj.optJSONArray("points") ?: return null
            val points = ArrayList<Pair<Int, Int>>()
            for (j in 0 until pts.length()) {
                val pt = pts.optJSONArray(j) ?: return null
                if (pt.length() < 2) return null
                points.add(pt.getInt(0) to pt.getInt(1))
            }
            if (points.isEmpty()) return null
            out.add(
                Stroke(
                    points,
                    obj.optLong("startDelayMs", 0L),
                    obj.optLong("durationMs", 300L)
                )
            )
        }
        return out
    }

    fun decodeScreenshot(result: JSONObject): ByteArray? {
        if (!result.optBoolean("ok")) return null
        val b64 = result.optString("base64", "")
        if (b64.isEmpty()) return null
        return try {
            Base64.decode(b64, Base64.DEFAULT)
        } catch (t: Throwable) {
            null
        }
    }
}
