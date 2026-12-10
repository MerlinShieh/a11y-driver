#!/usr/bin/env python3
"""底层 REST 调用：CLI 与 MCP 共用的唯一出口。

抽出来是为了避免「CLI 一套 HTTP、MCP 又一套」——那样两边对同一个端点的
理解迟早分叉（超时、鉴权头、二进制响应、查询串拼法都会各写一遍）。

只做传输，不含业务语义；工具定义仍然在 `tools.py`。
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request

from timeout_policy import timeout_for

__all__ = ["fetch", "request", "call_tool"]


def fetch(method: str, url: str, token: str, body: dict | None = None,
          timeout: float = 60.0) -> tuple[int, str, bytes]:
    """发请求，返回 (状态码, content-type, 原始字节)。

    截图类端点直接返回 PNG 字节而不是 JSON，所以这里不能假设响应是 JSON。
    """
    data = None
    headers = {"Accept": "application/json"}
    if token:
        headers["X-Auth-Token"] = token
    if body is not None and method == "POST":
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif body:
        query = urllib.parse.urlencode(
            {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in body.items()}
        )
        url = url + ("&" if "?" in url else "?") + query

    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read()


def request(method: str, url: str, token: str, body: dict | None = None,
            timeout: float = 60.0) -> tuple[int, dict]:
    status, _, raw = fetch(method, url, token, body, timeout)
    return status, json.loads(raw.decode() or "{}")


def call_tool(tool, payload: dict, base: str, token: str,
              timeout: float | None = None) -> tuple[int, str, bytes]:
    """按工具定义发请求，返回原始响应（可能是 JSON，也可能是图片字节）。

    `timeout` 不传时按 `timeout_policy.timeout_for(tool.name, payload)` 推算——
    否则 `--timeout-ms 120000` 会在 60s 被客户端自己断开（三次复核 R7）。
    """
    if timeout is None:
        timeout = timeout_for(tool.name, payload)
    return fetch(tool.method, base + tool.path, token, payload or None, timeout)
