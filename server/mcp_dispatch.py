#!/usr/bin/env python3
"""MCP 方法分发：把 JSON-RPC 请求接到工具注册表上（REQ-016 / C3）。

设计要点：
  * 工具清单**不手写**，一律来自 `tools.py`——`cli list` 与 `tools/list`
    因此不可能不一致；
  * 业务错误（找不到控件、超时）走 `isError: true` 的 result，
    协议错误（未知工具、参数不合法、版本不支持）才用 JSON-RPC error；
  * `inline` 是 MCP 层的开关，不往引擎透传。
"""

from __future__ import annotations

import base64
import itertools
import json
import os
import time
import urllib.error

import mcp_protocol as proto
import rest_call
import tools

#: 内联返回的图像上限：超过就落盘给链接，避免把 MB 级 base64 灌进上下文
MAX_INLINE_BYTES = 2 * 1024 * 1024

# 截图落盘用的进程内自增序号：time_ns() 在虚拟机上可能重复，不能单独作为唯一性来源
_SHOT_SEQ = itertools.count()

#: 落到这里（已在 .gitignore）
SHOT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "reports", "shots")

#: MCP 层自用、不透传给引擎的参数
#: 与 tools.LOCAL_ONLY 同源，避免两处各写一份
LOCAL_ONLY = set(tools.LOCAL_ONLY)


class Context:
    def __init__(self, base_url: str, token: str = "", allow_shell: bool = False):
        self.base_url = base_url
        self.token = token
        self.allow_shell = allow_shell


def visible_tools(ctx: Context) -> list[tools.Tool]:
    """按开关过滤工具；`android_shell` 默认不注册。"""
    return [tool for tool in tools.TOOLS
            if ctx.allow_shell or tool.name not in tools.GATED]


def tool_descriptor(tool: tools.Tool) -> dict:
    return {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.input_schema,
        "annotations": tool.annotations,
    }


def handle(raw: dict, ctx: Context) -> dict | None:
    """处理一条请求；返回响应字典，通知类返回 None。"""
    request_id = raw.get("id") if isinstance(raw, dict) else None
    try:
        method, params, request_id, is_notification = proto.parse_request(raw)
        if is_notification:
            # notifications/initialized、notifications/cancelled 都不需要回包
            return None
        result = _dispatch(method, params, ctx)
        return proto.ok_response(request_id, result)
    except proto.RpcError as exc:
        return proto.error_response(request_id, exc)
    except Exception as exc:  # 兜底：不让异常穿过协议层
        return proto.error_response(
            request_id, proto.RpcError(proto.INTERNAL_ERROR, f"内部错误：{exc}"))


def _dispatch(method: str, params: dict, ctx: Context) -> dict:
    if method == "server/discover":
        proto.check_meta(params)
        return proto.discover_result(len(visible_tools(ctx)), allow_shell=ctx.allow_shell)

    if method == "tools/list":
        proto.check_meta(params)
        return proto.envelope(
            {"tools": [tool_descriptor(tool) for tool in visible_tools(ctx)]},
            ttl_ms=0,
            cache_scope="private",
        )

    if method == "tools/call":
        proto.check_meta(params)
        return _call_tool(params, ctx)

    # ---- legacy 垫片（≤2025-11-25 的客户端只会走这些）----
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in proto.SUPPORTED else proto.LEGACY
        return proto.envelope({
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": proto.SERVER_INFO,
            "instructions": "A11y Driver：通过无障碍服务操作 Android 设备。",
        })

    if method == "ping":
        return proto.envelope({})

    if method == "logging/setLevel":
        return proto.envelope({})

    raise proto.RpcError(proto.METHOD_NOT_FOUND, f"不支持的方法：{method}")


def _call_tool(params: dict, ctx: Context) -> dict:
    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise proto.RpcError(proto.INVALID_PARAMS, "缺少 name")

    tool = tools.get(name)
    if tool is None or (tool.name in tools.GATED and not ctx.allow_shell):
        raise proto.RpcError(proto.METHOD_NOT_FOUND, f"没有这个工具：{name}")

    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise proto.RpcError(proto.INVALID_PARAMS, "arguments 必须是对象")

    missing = [key for key in tool.input_schema.get("required", []) if key not in arguments]
    if missing:
        raise proto.RpcError(proto.INVALID_PARAMS,
                             f"缺少必填参数：{', '.join(missing)}")

    local = {key: arguments[key] for key in list(arguments) if key in LOCAL_ONLY}
    payload = {key: value for key, value in arguments.items() if key not in LOCAL_ONLY}
    # 工具层参数 → 引擎 body（映射定义在 tools.py，CLI 与 MCP 共用）
    payload = tool.payload_for(payload)

    try:
        status, content_type, raw = rest_call.call_tool(tool, payload, ctx.base_url, ctx.token)
    except urllib.error.HTTPError as exc:
        # 4xx/5xx 是引擎或 hub 的**结构化答复**（设备离线、鉴权失败…），
        # 不能归成「连不上引擎」，否则模型分不清该重试还是该换设备
        body = exc.read() or b""
        ctype = (exc.headers.get("Content-Type", "") if exc.headers else "") or ""
        if "json" in ctype.lower() or body.startswith(b"{"):
            return _json_result(body, exc.code)
        return proto.envelope({
            "content": [{"type": "text",
                         "text": f"引擎返回 HTTP {exc.code}：{body[:200].decode(errors='replace')}"}],
            "structuredContent": {"code": f"HTTP_{exc.code}", "message": exc.reason},
            "isError": True,
        })
    except Exception as exc:
        # 只剩真正的连接层异常（拒绝连接、DNS、超时）
        return proto.envelope({
            "content": [{"type": "text", "text": f"无法连接到设备引擎：{exc}"}],
            "structuredContent": {"code": "ENGINE_UNREACHABLE", "message": str(exc)},
            "isError": True,
        })

    if "json" in content_type.lower():
        return _json_result(raw, status)

    return _binary_result(raw, content_type, bool(local.get("inline")))


def _json_result(raw: bytes, status: int) -> dict:
    try:
        payload = json.loads(raw.decode() or "{}")
    except json.JSONDecodeError as exc:
        return proto.envelope({
            "content": [{"type": "text", "text": f"引擎返回了无法解析的内容：{exc}"}],
            "structuredContent": {"code": "BAD_RESPONSE", "message": str(exc)},
            "isError": True,
        })

    ok = payload.get("ok", True)
    if ok:
        return proto.envelope({
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "structuredContent": payload,
        })

    code = payload.get("error", "UNKNOWN")
    return proto.envelope({
        "content": [{"type": "text",
                     "text": f"执行失败：{code}（HTTP {status}）"}],
        "structuredContent": {"code": code, "detail": payload},
        "isError": True,
    })


def _binary_result(raw: bytes, content_type: str, inline: bool) -> dict:
    """截图这类二进制响应：默认落盘给链接，显式要求才内联（且有上限）。"""
    if inline and len(raw) <= MAX_INLINE_BYTES:
        return proto.envelope({
            "content": [
                {"type": "text", "text": f"截图 {len(raw)} 字节，{content_type}"},
                {"type": "image",
                 "data": base64.b64encode(raw).decode(),
                 "mimeType": content_type or "image/png"},
            ],
            "structuredContent": {"bytes": len(raw), "mimeType": content_type,
                                  "inline": True},
        })

    os.makedirs(SHOT_DIR, exist_ok=True)
    # 同一进程里连拍的同尺寸截图字节数往往相同，只用 pid+长度会互相覆盖；
    # 用纳秒时间戳 + 进程内自增序号保证每次落盘唯一（时间戳仍可排序，便于对齐步骤顺序）。
    # 只靠 time_ns() 不够：虚拟机里 QPC 精度可能只有毫秒级，连续两次调用会拿到同一个值。
    path = os.path.join(
        SHOT_DIR,
        f"mcp-{os.getpid()}-{time.time_ns()}-{next(_SHOT_SEQ)}-{len(raw)}.png",
    )
    with open(path, "wb") as handle:
        handle.write(raw)

    if inline:
        reason = f"截图 {len(raw)} 字节超过内联上限 {MAX_INLINE_BYTES}，已改为落盘"
    else:
        reason = "已落盘（默认不内联图像）"
    return proto.envelope({
        "content": [
            {"type": "text", "text": f"{reason}：{path}"},
            {"type": "resource_link", "uri": "file://" + path.replace(os.sep, "/"),
             "name": os.path.basename(path), "mimeType": content_type or "image/png"},
        ],
        "structuredContent": {"path": path, "bytes": len(raw),
                              "mimeType": content_type, "inline": False},
    })
