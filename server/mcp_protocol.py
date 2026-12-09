#!/usr/bin/env python3
"""MCP 协议层：消息构造、错误码、`_meta` 校验（REQ-016 / C3）。

只放「协议形状」相关的东西，不放业务。工具清单来自 `tools.py`。

规范依据：MCP `2026-07-28`（无状态）——详见 `docs/设计-MCP.md` §2。
"""

from __future__ import annotations

import json

MODERN = "2026-07-28"
LEGACY = "2025-11-25"
SUPPORTED = [MODERN, LEGACY]

SERVER_INFO = {"name": "a11y-driver", "version": "0.4.0"}

# JSON-RPC / MCP 错误码（-32020~-32099 为规范保留段）
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
MISSING_CLIENT_CAPABILITY = -32021
UNSUPPORTED_PROTOCOL_VERSION = -32022

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"


class RpcError(Exception):
    """可直接序列化成 JSON-RPC error 的异常。"""

    def __init__(self, code: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data or {}

    def to_error(self) -> dict:
        error = {"code": self.code, "message": self.message}
        if self.data:
            error["data"] = self.data
        return error


def dumps(payload) -> str:
    """序列化成**单行** JSON（stdio 传输的硬要求：消息内不能有换行）。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def envelope(payload: dict, *, ttl_ms: int | None = None,
             cache_scope: str | None = None) -> dict:
    """包一层结果信封：现代规范要求 `resultType`，列表类还要求缓存字段。"""
    result = {"resultType": "complete"}
    result.update(payload)
    if ttl_ms is not None:
        result["ttlMs"] = ttl_ms
    if cache_scope is not None:
        result["cacheScope"] = cache_scope
    result.setdefault("_meta", {})[META_SERVER_INFO] = SERVER_INFO
    return result


def error_response(request_id, error: RpcError) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": error.to_error()}


def ok_response(request_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def parse_request(raw: dict) -> tuple[str, dict, object, bool]:
    """校验外层结构，返回 (method, params, id, 是否通知)。"""
    if not isinstance(raw, dict):
        raise RpcError(INVALID_REQUEST, "请求必须是 JSON 对象")
    if raw.get("jsonrpc") != "2.0":
        raise RpcError(INVALID_REQUEST, "jsonrpc 必须是 \"2.0\"")
    method = raw.get("method")
    if not isinstance(method, str) or not method:
        raise RpcError(INVALID_REQUEST, "缺少 method")
    params = raw.get("params") or {}
    if not isinstance(params, dict):
        raise RpcError(INVALID_PARAMS, "params 必须是对象")
    return method, params, raw.get("id"), "id" not in raw


def check_meta(params: dict, *, require_version: bool = True) -> str:
    """校验现代请求的 `_meta`，返回客户端声明的协议版本。

    缺失版本 → INVALID_PARAMS；版本不支持 → UNSUPPORTED_PROTOCOL_VERSION，
    并在 `data.supported` 里给出我们支持的版本（客户端据此重试）。
    """
    meta = params.get("_meta") or {}
    if not isinstance(meta, dict):
        raise RpcError(INVALID_PARAMS, "_meta 必须是对象")

    version = meta.get(META_VERSION)
    if not version:
        if require_version:
            raise RpcError(INVALID_PARAMS, f"_meta 缺少 {META_VERSION}")
        return LEGACY
    if not isinstance(version, str):
        raise RpcError(INVALID_PARAMS, f"{META_VERSION} 必须是字符串")
    if version not in SUPPORTED:
        raise RpcError(
            UNSUPPORTED_PROTOCOL_VERSION,
            f"不支持的协议版本：{version}",
            {"supported": SUPPORTED, "requested": version},
        )
    return version


def check_header(name: str, header_value: str | None, body_value: str | None) -> None:
    """HTTP 传输用：header 与 body 必须一致，否则 -32020。"""
    if header_value is None:
        raise RpcError(HEADER_MISMATCH, f"缺少 header {name}")
    if body_value is not None and header_value != body_value:
        raise RpcError(
            HEADER_MISMATCH,
            f"header {name} 与 body 不一致",
            {"header": header_value, "body": body_value},
        )


def discover_result(tools_count: int, *, allow_shell: bool = False) -> dict:
    capabilities = {"tools": {"listChanged": False}}
    if allow_shell:
        capabilities["tools"]["listChanged"] = False
    return envelope(
        {
            "supportedVersions": SUPPORTED,
            "capabilities": capabilities,
            "serverInfo": SERVER_INFO,
            "instructions": (
                f"A11y Driver：通过无障碍服务操作 Android 设备，共 {tools_count} 个工具。"
                "先调 android_device 确认目标设备，再用 android_dump_hierarchy / android_find 观察界面，"
                "最后做点击与输入。设备可能未授权无障碍，此时返回 ACCESSIBILITY_NOT_READY。"
            ),
        },
        ttl_ms=0,
        cache_scope="private",
    )
