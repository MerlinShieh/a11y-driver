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

#: 工具名与路由名不一致的那几个（`server/tools.py` 的 Tool.name → 路由末段）。
#: 只列会落到"慢命令"判定上的；其余命令快慢默认值相同，归不归一化无所谓。
_TOOL_ALIASES = {
    "wait_for": "wait",
    "wait_stable": "waitstable",
    "scroll_to": "scroll",
}


def normalize_command(cmd: str) -> str:
    """把各种写法的命令标识统一成"路由末段"（五次复核 R12）。

    同一个命令在四处调用点有三种写法：编排器传路径 `/v1/shell`、rest_call 传工具名
    `android_shell`、hub 与客户端传路由名 `shell`。不归一化的后果是慢命令的 60s
    默认值只在后两处生效——实测 `timeout_for("/v1/shell", {})` 返回 25s，于是
    文档宣称的"没带 timeoutMs 时慢命令 60s"对编排器与 CLI/MCP 并不成立。

        >>> normalize_command("/v1/shell")
        'shell'
        >>> normalize_command("android_wait_for")
        'wait'
        >>> normalize_command("shell?x=1")
        'shell'
    """
    if not isinstance(cmd, str):
        return ""
    name = cmd.strip().lower()
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    name = name.split("?", 1)[0].strip()
    if name.startswith("android_"):
        name = name[len("android_"):]
    return _TOOL_ALIASES.get(name, name)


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
        base = SLOW_TIMEOUT_S if normalize_command(cmd) in SLOW_COMMANDS else FAST_TIMEOUT_S

    upper = ENGINE_MAX_TIMEOUT_S + ENGINE_GRACE_S
    return min(max(base, FAST_TIMEOUT_S), upper)
