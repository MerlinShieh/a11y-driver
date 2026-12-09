#!/usr/bin/env python3
"""MCP stdio 传输（REQ-016 / C3）。

协议要求（`2026-07-28`）：
  * 一行一条 JSON，消息内**不得**有换行；
  * stdout 只允许协议消息，日志一律走 stderr；
  * 客户端关 stdin 即优雅退出。

用法：
    python server/mcp_stdio.py --token <令牌> [--url http://127.0.0.1:7912]
    python server/mcp_stdio.py --allow-shell           # 注册 android_shell

手工冒烟（不需要 MCP 客户端）：
    echo {"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":{...}}} | python server/mcp_stdio.py
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mcp_dispatch  # noqa: E402
import mcp_protocol as proto  # noqa: E402

log = logging.getLogger("mae.mcp")

DEFAULT_URL = "http://127.0.0.1:7912"

#: 单行上限：内联截图会产生很长的单行，超出就明确报错而不是把内存吃光
MAX_LINE_BYTES = 8 * 1024 * 1024


def handle_line(line: str, ctx: mcp_dispatch.Context) -> str | None:
    """处理一行输入，返回要写回的字符串（None 表示不回包）。"""
    line = line.strip()
    if not line:
        return None
    try:
        raw = json.loads(line)
    except json.JSONDecodeError as exc:
        return proto.dumps(proto.error_response(
            None, proto.RpcError(proto.PARSE_ERROR, f"JSON 解析失败：{exc}")))

    response = mcp_dispatch.handle(raw, ctx)
    if response is None:
        return None
    return proto.dumps(response)


def serve(stream, ctx: mcp_dispatch.Context, out=None) -> None:
    """从 stream 逐行读、逐行回；stream 结束即返回。"""
    out = out or sys.stdout
    for line in stream:
        if len(line.encode("utf-8", "replace")) > MAX_LINE_BYTES:
            log.warning("单行超过 %d 字节，已拒绝", MAX_LINE_BYTES)
            out.write(proto.dumps(proto.error_response(
                None, proto.RpcError(proto.INVALID_REQUEST, "单条消息过大"))))
            out.write("\n")
            out.flush()
            continue
        reply = handle_line(line, ctx)
        if reply is not None:
            out.write(reply)
            out.write("\n")
            out.flush()


def main(argv: list[str] | None = None) -> int:
    # stdio 上的协议消息是 UTF-8；Windows 控制台默认 GBK，必须先切
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="A11y Driver MCP 服务（stdio）")
    parser.add_argument("--token", default=os.environ.get("A11Y_TOKEN", ""),
                        help="设备令牌（或引擎所在 hub 的令牌）")
    parser.add_argument("--url", default=os.environ.get("A11Y_URL", DEFAULT_URL),
                        help=f"引擎或 hub 地址，默认 {DEFAULT_URL}")
    parser.add_argument("--allow-shell", action="store_true",
                        help="注册 android_shell（默认不暴露，需底层有 Shizuku/root）")
    parser.add_argument("--log-level", default="WARNING")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.WARNING),
        # 日志必须走 stderr：stdout 被协议独占
        stream=sys.stderr,
        format="%(asctime)s %(levelname)-5s %(name)s %(message)s",
    )

    ctx = mcp_dispatch.Context(args.url, args.token, allow_shell=args.allow_shell)
    if not args.token:
        log.warning("未提供令牌，引擎调用会被拒绝（401）；用 --token 或 A11Y_TOKEN")

    try:
        serve(sys.stdin, ctx)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
