#!/usr/bin/env python3
"""a11y_cli：把工具注册表变成命令行（REQ-024）。

为什么要有它：MCP 把「点一下」包装成协议协商 + 能力声明 + 结果信封，
人日常调试或 CI 冒烟时太重。CLI 与 MCP 共用 `tools.py` 里的同一份定义，
所以两条入口的行为不可能漂移——CLI 跑通，就等于 MCP 那一段是通的。

用法：
    python server/a11y_cli.py list                                # 全部工具
    python server/a11y_cli.py help android_click                  # 参数说明（由 schema 渲染）
    python server/a11y_cli.py call android_click --selector-text 登录
    python server/a11y_cli.py call android_screenshot --format raw --json
    python server/a11y_cli.py devices                             # 在线设备
    python server/a11y_cli.py raw GET /v1/hierarchy               # 逃生口

退出码：0 成功 / 1 执行失败 / 2 参数错误 / 3 连不上引擎
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tools  # noqa: E402
from rest_call import call_tool, fetch, request  # noqa: E402  （与 MCP 共用同一套传输）

DEFAULT_URL = "http://127.0.0.1:7912"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_BAD_ARGS = 2
EXIT_OFFLINE = 3


# ------------------------------------------------------------------ 参数解析

class ArgError(Exception):
    pass


def parse_flags(args: list[str], schema: dict) -> dict:
    """把 `--selector-text 登录 --inline` 解析成嵌套 dict。

    规则（与 docs/设计-CLI.md §2 一致）：
      * `--selector-text` → `{"selector": {"text": ...}}`，层级由 schema 决定；
      * `--flag=value` 与 `--flag value` 等价；
      * 布尔型参数可以只写 `--flag`（等价 true），也接受 `--flag=false`；
      * 未知参数直接报错，避免"写了却没生效"这种最难查的问题。
    """
    props = schema.get("properties", {})
    payload: dict = {}
    index = 0
    while index < len(args):
        raw = args[index]
        index += 1
        if not raw.startswith("--"):
            raise ArgError(f"多余的位置参数：{raw}（参数要写成 --名字）")

        body = raw[2:]
        if "=" in body:
            flag, value = body.split("=", 1)
            inline = True
        else:
            flag, value, inline = body, None, False

        target, prop = _resolve(flag, props)
        if target is None:
            known = ", ".join("--" + tools.kebab(name) for name in props)
            raise ArgError(f"未知参数 --{flag}；可用：{known}")

        if value is None:
            if prop.get("type") == "boolean":
                value = "true"
            else:
                if index >= len(args):
                    raise ArgError(f"--{flag} 缺少取值")
                value = args[index]
                index += 1
        _assign(payload, target, _coerce(flag, value, prop), flag, inline)
    return payload


def _resolve(flag: str, props: dict, path: tuple[str, ...] = ()) -> tuple[tuple[str, ...] | None, dict]:
    """把 kebab 参数名按 schema 逐层解析，返回 (路径, 目标属性定义)。"""
    for name, prop in props.items():
        if tools.kebab(name) == flag:
            return path + (name,), prop
    # 再试一层嵌套（例如 selector-text）
    for name, prop in props.items():
        if prop.get("type") != "object":
            continue
        nested = prop.get("properties", {})
        for sub, subprop in nested.items():
            if f"{tools.kebab(name)}-{tools.kebab(sub)}" == flag:
                return path + (name, sub), subprop
    return None, {}


def _assign(payload: dict, path: tuple[str, ...], value, flag: str, inline: bool) -> None:
    node = payload
    for name in path[:-1]:
        node = node.setdefault(name, {})
    node[path[-1]] = value


def _coerce(flag: str, value: str, prop: dict):
    kind = prop.get("type")
    if kind == "integer":
        try:
            return int(value)
        except ValueError:
            raise ArgError(f"--{flag} 需要整数，收到 {value!r}")
    if kind == "boolean":
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
        raise ArgError(f"--{flag} 需要 true/false，收到 {value!r}")
    if kind == "object" or kind == "array":
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            raise ArgError(f"--{flag} 需要 JSON，收到 {value!r}")
    return value


def check_required(schema: dict, payload: dict) -> None:
    missing = [name for name in schema.get("required", []) if name not in payload]
    if missing:
        flags = ", ".join("--" + tools.kebab(name) for name in missing)
        raise ArgError(f"缺少必填参数：{flags}")


# ------------------------------------------------------------------ 输出

def save_binary(raw: bytes, content_type: str, path: str | None) -> str:
    """把二进制响应落盘；不给路径就放临时文件。返回落盘路径。"""
    if not path:
        suffix = ".png" if "png" in content_type else ".bin"
        path = os.path.join(
            os.environ.get("TEMP") or os.environ.get("TMPDIR") or ".",
            f"a11y-{datetime.now().strftime('%Y%m%d-%H%M%S')}{suffix}",
        )
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(raw)
    return path


def render(result: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if result.get("ok") is False:
        print(f"失败：{result.get('error', 'UNKNOWN')}", file=sys.stderr)
        for key in ("message", "hint", "uri"):
            if result.get(key):
                print(f"  {key}: {result[key]}", file=sys.stderr)
        return
    print(json.dumps(result, ensure_ascii=False, indent=2))


# ------------------------------------------------------------------ 子命令

def cmd_list(as_json: bool) -> int:
    if as_json:
        print(json.dumps([{"name": t.name, "method": t.method, "path": t.path,
                           "description": t.description,
                           "annotations": t.annotations} for t in tools.TOOLS],
                         ensure_ascii=False, indent=2))
        return EXIT_OK
    width = max(len(t.name) for t in tools.TOOLS)
    for tool in tools.TOOLS:
        mark = "只读" if tool.annotations.get("readOnlyHint") else "写"
        print(f"{tool.name:<{width}}  {mark}  {tool.description}")
    return EXIT_OK


def cmd_help(name: str, as_json: bool) -> int:
    tool = tools.get(name)
    if tool is None:
        print(f"没有这个工具：{name}（用 list 查看全部）", file=sys.stderr)
        return EXIT_BAD_ARGS
    if as_json:
        print(json.dumps({"name": tool.name, "description": tool.description,
                          "input_schema": tool.input_schema,
                          "annotations": tool.annotations},
                         ensure_ascii=False, indent=2))
        return EXIT_OK

    print(f"{tool.name} — {tool.description}")
    print(f"  映射：{tool.method} {tool.path}")
    print(f"  风险：{tool.annotations}")
    schema = tool.input_schema
    required = set(schema.get("required", []))
    print("  参数：")
    for key, prop in schema.get("properties", {}).items():
        flag = "--" + tools.kebab(key)
        star = "（必填）" if key in required else ""
        nested = ""
        if prop.get("type") == "object":
            subs = ", ".join("--" + tools.kebab(key) + "-" + tools.kebab(s)
                             for s in prop.get("properties", {}))
            nested = f"\n      嵌套可用：{subs}"
        print(f"    {flag:<28} {prop.get('type', 'string'):<8} {prop.get('description', '')}{star}{nested}")
    return EXIT_OK


def cmd_call(rest: list[str], base: str, token: str, as_json: bool,
             save: str | None = None) -> int:
    if not rest:
        print("用法：call <工具名> [--参数 值 ...]", file=sys.stderr)
        return EXIT_BAD_ARGS
    name, args = rest[0], rest[1:]
    tool = tools.get(name)
    if tool is None:
        print(f"没有这个工具：{name}（用 list 查看全部）", file=sys.stderr)
        return EXIT_BAD_ARGS

    try:
        payload = parse_flags(args, tool.input_schema)
        check_required(tool.input_schema, payload)
    except ArgError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return EXIT_BAD_ARGS

    # 工具层参数 → 引擎 body（映射定义在 tools.py，CLI 与 MCP 共用）
    payload = tool.payload_for(payload)

    try:
        # 走 call_tool 而不是 fetch：只有它会把 timeoutMs 换算成传输层超时
        # （三次复核 R7 只改了 fetch 的调用方之一，CLI 仍在 60s 被自己掐断）
        _, content_type, raw = call_tool(tool, payload, base, token)
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code}：{base}{tool.path}", file=sys.stderr)
        return EXIT_OFFLINE
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"连不上引擎（{base}）：{exc}", file=sys.stderr)
        return EXIT_OFFLINE

    # 截图这类端点直接回 PNG 字节，不是 JSON：落盘并在终端给路径
    if "json" not in content_type.lower():
        path = save_binary(raw, content_type, save)
        print(f"二进制响应已保存：{path}")
        print(f"  类型 {content_type or '未知'}，{len(raw)} 字节")
        return EXIT_OK

    result = json.loads(raw.decode() or "{}")
    render(result, as_json)
    return EXIT_OK if result.get("ok", True) else EXIT_FAILED


def cmd_devices(base: str, token: str, as_json: bool) -> int:
    """优先用 /v1/devices（多机注册表）；未实现时退回单机的 /v1/device。"""
    try:
        _, result = request("GET", base + "/v1/devices", token)
        render(result, as_json)
        return EXIT_OK
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            print(f"HTTP {exc.code}", file=sys.stderr)
            return EXIT_OFFLINE
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"连不上引擎（{base}）：{exc}", file=sys.stderr)
        return EXIT_OFFLINE

    try:
        _, single = request("GET", base + "/v1/device", token)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"连不上引擎（{base}）：{exc}", file=sys.stderr)
        return EXIT_OFFLINE
    single["note"] = "多机注册表（/v1/devices）尚未实现，这里只列出直接连到的那一台"
    render(single, as_json)
    return EXIT_OK


def cmd_raw(rest: list[str], base: str, token: str, as_json: bool,
            save: str | None = None) -> int:
    if not rest:
        print("用法：raw <METHOD> <PATH> [--字段 值 ...]", file=sys.stderr)
        return EXIT_BAD_ARGS
    method, path = rest[0].upper(), rest[1] if len(rest) > 1 else "/"
    leftover = rest[2:]
    try:
        # 逃生口不校验 schema，但仍然支持 --k v 转成 body
        body = {}
        index = 0
        while index < len(leftover):
            raw = leftover[index]
            index += 1
            if not raw.startswith("--"):
                raise ArgError(f"多余的位置参数：{raw}")
            key = tools.camel(raw[2:])
            if index < len(leftover) and not leftover[index].startswith("--"):
                body[key] = leftover[index]
                index += 1
            else:
                body[key] = True
    except ArgError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return EXIT_BAD_ARGS

    try:
        _, content_type, raw = fetch(method, base + path, token, body or None)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"请求失败：{exc}", file=sys.stderr)
        return EXIT_OFFLINE

    if "json" not in content_type.lower():
        saved = save_binary(raw, content_type, save)
        print(f"二进制响应已保存：{saved}（{len(raw)} 字节，{content_type or '未知'}）")
        return EXIT_OK
    result = json.loads(raw.decode() or "{}")
    render(result if isinstance(result, dict) else {"ok": True, "data": result}, as_json)
    return EXIT_OK


# ------------------------------------------------------------------ 入口

def _extract_globals(argv: list[str]) -> tuple[list[str], bool, str | None]:
    """把可以写在任意位置的全局开关摘出来。

    `call` / `raw` 用 REMAINDER 收工具参数，写在工具参数之后的 `--json` /
    `--save` 会被当成工具参数，所以必须先摘掉。
    """
    keep: list[str] = []
    loose_json = False
    save: str | None = None
    index = 0
    while index < len(argv):
        item = argv[index]
        index += 1
        if item == "--json":
            loose_json = True
            continue
        if item == "--save":
            if index < len(argv):
                save = argv[index]
                index += 1
            continue
        if item.startswith("--save="):
            save = item.split("=", 1)[1]
            continue
        keep.append(item)
    return keep, loose_json, save


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    raw_argv, loose_json, loose_save = _extract_globals(
        list(sys.argv[1:] if argv is None else argv))

    parser = argparse.ArgumentParser(
        prog="a11y_cli", description="A11y Driver 命令行（与 MCP 共用工具注册表）")
    parser.add_argument("--url", default=os.environ.get("A11Y_URL", DEFAULT_URL),
                        help=f"引擎或 hub 地址，默认 {DEFAULT_URL}")
    parser.add_argument("--token", default=os.environ.get("A11Y_TOKEN", ""),
                        help="访问令牌，建议用环境变量 A11Y_TOKEN")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON")
    parser.add_argument("--save", default=None,
                        help="二进制响应（截图）的保存路径；省略则存临时文件")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出全部工具")
    p_help = sub.add_parser("help", help="查看某个工具的参数")
    p_help.add_argument("tool")
    p_call = sub.add_parser("call", help="调用工具")
    p_call.add_argument("rest", nargs=argparse.REMAINDER)
    sub.add_parser("devices", help="列出在线设备")
    p_raw = sub.add_parser("raw", help="直接请求 REST 端点（逃生口）")
    p_raw.add_argument("rest", nargs=argparse.REMAINDER)

    args = parser.parse_args(raw_argv)
    as_json = args.json or loose_json
    save = args.save or loose_save

    if args.cmd == "list":
        return cmd_list(as_json)
    if args.cmd == "help":
        return cmd_help(args.tool, as_json)
    if args.cmd == "call":
        return cmd_call(args.rest, args.url, args.token, as_json, save)
    if args.cmd == "devices":
        return cmd_devices(args.url, args.token, as_json)
    if args.cmd == "raw":
        return cmd_raw(args.rest, args.url, args.token, as_json, save)

    parser.print_help()
    return EXIT_BAD_ARGS


if __name__ == "__main__":
    raise SystemExit(main())
