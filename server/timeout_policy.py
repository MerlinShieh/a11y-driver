"""超时策略：全链路唯一的"该等多久"来源（三次复核报告 R7）。

背景：0.4.5 只给 hub 修了超时推算，编排器仍硬编码 30s、CLI/MCP 走 `rest_call`
的默认 60s。于是 `--timeout-ms 120000` 这类调用会在 60s 被客户端自己断开，
而引擎其实还在跑——文档写的「按 timeoutMs 推算」只对 hub 成立。

规则（四处共用，别再各写一份）：
  * 调用方给了 `timeoutMs`：按它 + 5s 余量（网络往返与序列化开销）；
  * 没给：慢命令 60s、其余 25s（沿用旧行为）；
  * 上下限：不低于 25s，不高于「引擎单操作上限 300s + 10s」。
"""

from __future__ import annotations

#: 引擎侧单条命令的最长时间（与 `Commands.MAX_OP_TIMEOUT_MS` 对齐）
ENGINE_MAX_TIMEOUT_S = 300.0

#: 引擎上限之外再留的余量：让"引擎先超时、我们后放弃"，避免假超时
ENGINE_GRACE_S = 10.0

SLOW_COMMANDS = ("wait", "waitstable", "scroll", "shell")
SLOW_TIMEOUT_S = 60.0
FAST_TIMEOUT_S = 25.0

#: 按 timeoutMs 推算时额外加的余量
MARGIN_S = 5.0


def timeout_for(cmd: str, payload: dict | None = None) -> float:
    """按命令与请求参数算出这次调用该等多久（秒）。"""
    wanted = 0.0
    raw = payload.get("timeoutMs") if isinstance(payload, dict) else None
    try:
        wanted = float(raw) / 1000.0
    except (TypeError, ValueError):
        wanted = 0.0

    if wanted > 0:
        base = wanted + MARGIN_S
    else:
        base = SLOW_TIMEOUT_S if cmd in SLOW_COMMANDS else FAST_TIMEOUT_S

    upper = ENGINE_MAX_TIMEOUT_S + ENGINE_GRACE_S
    return min(max(base, FAST_TIMEOUT_S), upper)
