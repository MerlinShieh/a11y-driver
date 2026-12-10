package com.mobileappauto.engine

import fi.iki.elonen.NanoHTTPD
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayInputStream

/**
 * 手机端的 HTTP 网关（server 模式）。端口默认 7912。
 * 所有请求都要带 X-Auth-Token。
 * 监听地址由 [BindPolicy] 决定：`0.0.0.0`（默认，局域网可访问）或 `127.0.0.1`（仅本机）。
 * 命令语义统一走 Commands，和反连通道保持一致。
 */
class ApiServer(host: String, port: Int, private val token: String) : NanoHTTPD(host, port) {

    override fun serve(session: IHTTPSession): Response {
        val uri = session.uri ?: "/"
        val method = session.method?.name ?: "GET"
        val startedAt = System.currentTimeMillis()
        Logx.d("Server", "$method $uri")

        if (session.headers["x-auth-token"] != token) {
            Logx.w("Server", "$method $uri 令牌不匹配，已拒绝")
            return json(Response.Status.UNAUTHORIZED, JSONObject().put("ok", false).put("error", "UNAUTHORIZED"))
        }

        return try {
            val response = route(session, uri, method)
            Logx.d("Server", "$method $uri → ${response.status?.requestStatus} " +
                "(${System.currentTimeMillis() - startedAt}ms)")
            response
        } catch (t: Throwable) {
            Logx.e("Server", "$method $uri 处理异常", t)
            json(Response.Status.INTERNAL_ERROR, JSONObject().put("ok", false).put("error", t.toString()))
        }
    }

    private fun route(session: IHTTPSession, uri: String, method: String): Response {
        if (uri == "/v1/screenshot") {
            val payload = payloadOf(session, method)
            val result = Commands.exec("screenshot", payload)

            // raw 格式是 JSON（含宽高与 RGBA），png 走二进制
            if (result.optString("format") == "raw") {
                val status = if (result.optBoolean("ok")) Response.Status.OK else Response.Status.INTERNAL_ERROR
                return json(status, result)
            }

            val png = Commands.decodeScreenshot(result)
                ?: return json(Response.Status.INTERNAL_ERROR, result)
            return newFixedLengthResponse(
                Response.Status.OK,
                "image/png",
                ByteArrayInputStream(png),
                png.size.toLong()
            )
        }

        val cmd = when (uri) {
            "/v1/ping" -> "ping"
            "/v1/device" -> "device"
            "/v1/hierarchy" -> "hierarchy"
            "/v1/find" -> "find"
            "/v1/findall" -> "findall"
            "/v1/wait" -> "wait"
            "/v1/waitstable" -> "waitstable"
            "/v1/scroll" -> "scroll"
            "/v1/click" -> "click"
            "/v1/longclick" -> "longclick"
            "/v1/swipe" -> "swipe"
            "/v1/gesture" -> "gesture"
            "/v1/drag" -> "drag"
            "/v1/pinch" -> "pinch"
            "/v1/input" -> "input"
            "/v1/global" -> "global"
            "/v1/app/current" -> "app.current"
            "/v1/app/start" -> "app.start"
            "/v1/capabilities" -> "capabilities"
            "/v1/shell" -> "shell"
            "/v1/cancel" -> "cancel"
            "/v1/ops" -> "ops"
            else -> null
        }

        if (cmd == null) {
            return json(
                Response.Status.NOT_FOUND,
                JSONObject().put("ok", false).put("error", "NO_ROUTE").put("uri", uri).put("method", method)
            )
        }

        val payload = payloadOf(session, method)
        val result = Commands.exec(cmd, payload)
        val status = if (result.optBoolean("ok")) Response.Status.OK else Response.Status.OK
        return json(status, result)
    }

    /**
     * 组装命令参数：POST 读 body，其余读查询串，两者合并（body 优先）。
     *
     * 早期实现里 GET 一律给空 payload，于是 `?format=raw`、`?maxDepth=8`、
     * `?state=gone` 这类参数被静默丢弃 —— 文档写着支持、实际永远走默认值。
     * 现在两种方法都把查询串并进 payload。
     */
    private fun payloadOf(session: IHTTPSession, method: String): JSONObject {
        val payload = if (method == "POST") body(session) else JSONObject()
        val params = try {
            session.parameters
        } catch (t: Throwable) {
            null
        }
        params?.forEach { (key, values) ->
            if (!payload.has(key)) {
                val raw = values?.firstOrNull()
                if (raw != null) putCoerced(payload, key, raw)
            }
        }
        return payload
    }

    /** 查询串里一切都是字符串，按字面量还原类型，否则 optInt/optBoolean 取不到 */
    private fun putCoerced(target: JSONObject, key: String, raw: String) {
        val v = raw.trim()
        when {
            v.isEmpty() -> return
            v == "true" || v == "false" -> target.put(key, v.toBoolean())
            INT_LITERAL.matches(v) -> target.put(key, v.toInt())
            v.startsWith("{") -> runCatching { target.put(key, JSONObject(v)) }
            v.startsWith("[") -> runCatching { target.put(key, JSONArray(v)) }
            else -> target.put(key, raw)
        }
    }

    private fun body(session: IHTTPSession): JSONObject {
        val map = HashMap<String, String>()
        return try {
            session.parseBody(map)
            val raw = map["postData"]
            if (raw.isNullOrBlank()) JSONObject() else JSONObject(raw)
        } catch (t: Throwable) {
            JSONObject()
        }
    }

    private fun json(status: Response.Status, obj: JSONObject): Response =
        newFixedLengthResponse(status, "application/json; charset=utf-8", obj.toString())

    private companion object {
        val INT_LITERAL = Regex("-?\\d{1,9}")
    }
}
