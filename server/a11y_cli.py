#!/usr/bin/env python3
r"""a11y_cli：把工具注册表变成命令行（REQ-024）。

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

    # 以下四个走 PC 侧编排器（--pc-url，默认 7920），需要 adb：
    python server/a11y_cli.py logcat-stream --tag MyTag --duration-ms 5000
    python server/a11y_cli.py push .\app.apk /sdcard/Download/app.apk --verify
    python server/a11y_cli.py pull /sdcard/Download/log.txt .\log.txt
    python server/a11y_cli.py stat /sdcard/Download/app.apk --hash

退出码：0 成功 / 1 执行失败 / 2 参数错误 / 3 连不上引擎
"""

from __future__ import annotations

import argparse
import hashlib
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


# ------------------------------------------------------------------ PC 侧：流式与文件
#
# 这四个子命令**不走引擎**：`logcat` 与文件传输都依赖 adb，只有 PC 侧编排器有。
# 引擎侧的工具注册表（tools.py）里没有它们，所以这里直接用 urllib 请求编排器，
# 不复用 rest_call（它会把响应整段读进内存，流式就白做了）。

#: PC 侧编排器默认地址（`python server/orchestrator.py --port 7920`）。
PC_DEFAULT_URL = "http://127.0.0.1:7920"


def iter_sse(lines):
    """把 SSE 文本行解析成 (事件名, data)——纯函数，方便单测。

    只认 `event:` / `data:` / 注释（`:` 开头，编排器的心跳）与空行（事件分隔）。
    一条日志里的换行在服务端会被拆成多个 `data:` 行，这里按规范用换行拼回去。
    """
    event = ""
    data: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else raw
        line = line.rstrip("\r\n")
        if not line:
            if event or data:
                yield event, "\n".join(data)
            event, data = "", []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)
    if event or data:  # 连接被掐断时最后一条事件没有空行收尾
        yield event, "\n".join(data)


def _pc_open(url: str, token: str, method: str = "GET", data=None,
             headers: dict | None = None, timeout: float = 600.0):
    head = {"X-Auth-Token": token}
    head.update(headers or {})
    return urllib.request.urlopen(
        urllib.request.Request(url, data=data, method=method, headers=head), timeout=timeout)


def _print_http_error(exc: urllib.error.HTTPError) -> None:
    """把编排器的结构化错误（error/message/hint/detail）原样打出来。"""
    body = exc.read()
    text = body.decode("utf-8", "replace")
    try:
        payload = json.loads(text)
        parts = [str(payload.get("error", ""))]
        for key in ("message", "hint", "detail"):
            if payload.get(key):
                parts.append(f"{key}={payload[key]}")
        message = " ".join(part for part in parts if part)
    except (json.JSONDecodeError, AttributeError):
        message = text[:300]
    print(f"HTTP {exc.code}：{message}", file=sys.stderr)


def cmd_logcat_stream(opts: dict, base: str, token: str, as_json: bool) -> int:
    """实时日志流：连 `/v1/logcat/stream`（SSE），逐行打印。

    事件：`backlog`（先补的历史行）、`line`（实时行）、`error`、`end`（收尾摘要）。
    断开（Ctrl-C）就收手——编排器检测到客户端断开会杀掉 adb logcat 子进程。
    """
    query = {name: value for name, value in opts.items() if value not in ("", 0)}
    url = base.rstrip("/") + "/v1/logcat/stream?" + urllib.parse.urlencode(query)
    try:
        resp = _pc_open(url, token, headers={"Accept": "text/event-stream"}, timeout=120.0)
    except urllib.error.HTTPError as exc:
        _print_http_error(exc)
        return EXIT_FAILED
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"连不上编排器（{base}）：{exc}", file=sys.stderr)
        return EXIT_OFFLINE

    ok = True
    ended = False
    try:
        with resp:
            for event, payload in iter_sse(resp):
                if event in ("line", "backlog"):
                    if as_json:
                        print(json.dumps({"event": event, "data": payload},
                                         ensure_ascii=False), flush=True)
                    else:
                        print(payload, flush=True)
                elif event == "error":
                    ok = False
                    print(f"错误：{payload}", file=sys.stderr, flush=True)
                elif event == "end":
                    ended = True
                    try:
                        summary = json.loads(payload or "{}")
                    except json.JSONDecodeError:
                        summary = {"raw": payload}
                    ok = ok and bool(summary.get("ok", True))
                    if as_json:
                        print(json.dumps({"event": "end", **summary}, ensure_ascii=False),
                              flush=True)
                    else:
                        print(f"[流结束] {json.dumps(summary, ensure_ascii=False)}",
                              file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        print("已中断（编排器会随之杀掉 logcat 子进程）", file=sys.stderr)
        return EXIT_OK
    except (TimeoutError, OSError) as exc:
        print(f"流中断：{exc}", file=sys.stderr)
        return EXIT_FAILED

    if not ended:
        print("流没有收到 end 事件就断了", file=sys.stderr)
        return EXIT_FAILED
    return EXIT_OK if ok else EXIT_FAILED


def cmd_push(local: str, remote: str, offset: int, mode: str, verify: bool,
             base: str, token: str, as_json: bool) -> int:
    """上传：请求体直接就是文件内容（不包 multipart），文件对象流式发，不整段进内存。

    `--offset N` 是续传：设备上已有 N 字节，本地也从第 N 字节开始发。
    """
    if not os.path.isfile(local):
        print(f"本地文件不存在：{local}", file=sys.stderr)
        return EXIT_BAD_ARGS
    size = os.path.getsize(local)
    if offset < 0 or offset > size:
        print(f"--offset {offset} 不在 0~{size} 之间", file=sys.stderr)
        return EXIT_BAD_ARGS
    try:
        handle = open(local, "rb")
    except OSError as exc:
        print(f"读不了本地文件 {local}：{exc}", file=sys.stderr)
        return EXIT_BAD_ARGS

    query = {"path": remote}
    if offset:
        query["offset"] = str(offset)
        # 续传时把本地前 offset 字节的摘要一起发过去：只有两边前缀一致，
        # 拼接出来的文件才是对的（服务端会拿设备上的 `head -c offset | sha256sum` 比对）
        digest = hashlib.sha256()
        with open(local, "rb") as head:
            remaining = offset
            while remaining > 0:
                block = head.read(min(256 * 1024, remaining))
                if not block:
                    break
                digest.update(block)
                remaining -= len(block)
        query["prefixSha256"] = digest.hexdigest()
    if mode:
        query["mode"] = mode
    if verify:
        query["verify"] = "1"
    url = base.rstrip("/") + "/v1/file/push?" + urllib.parse.urlencode(query)
    length = size - offset
    try:
        with handle:
            if offset:
                handle.seek(offset)
            with _pc_open(url, token, "POST", data=handle,
                          headers={"Content-Length": str(length),
                                   "Content-Type": "application/octet-stream"}) as resp:
                raw = resp.read()
    except urllib.error.HTTPError as exc:
        _print_http_error(exc)
        return EXIT_FAILED
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"连不上编排器（{base}）：{exc}", file=sys.stderr)
        return EXIT_OFFLINE

    result = json.loads(raw.decode("utf-8", "replace") or "{}")
    render(result, as_json)
    return EXIT_OK if result.get("ok") else EXIT_FAILED


def cmd_pull(remote: str, local: str, offset: int, length: int,
             base: str, token: str) -> int:
    """下载：响应体就是文件内容，按 256 KB 块写盘。短读（长度对不上）算失败。"""
    query = {"path": remote}
    if offset:
        query["offset"] = str(offset)
    if length:
        query["length"] = str(length)
    url = base.rstrip("/") + "/v1/file/pull?" + urllib.parse.urlencode(query)
    try:
        resp = _pc_open(url, token, timeout=600.0)
    except urllib.error.HTTPError as exc:
        _print_http_error(exc)
        return EXIT_FAILED
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"连不上编排器（{base}）：{exc}", file=sys.stderr)
        return EXIT_OFFLINE

    expected = int(resp.headers.get("X-File-Length") or resp.headers.get("Content-Length") or 0)
    parent = os.path.dirname(os.path.abspath(local))
    if parent:
        os.makedirs(parent, exist_ok=True)
    got = 0
    try:
        with resp, open(local, "wb") as handle:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
                got += len(chunk)
    except (TimeoutError, OSError) as exc:
        print(f"下载中断：{exc}（已写入 {got} 字节）", file=sys.stderr)
        return EXIT_FAILED

    print(f"已保存：{local}（{got} 字节）")
    if expected and got != expected:
        print(f"短读：期望 {expected} 字节，实得 {got} 字节", file=sys.stderr)
        return EXIT_FAILED
    return EXIT_OK


def cmd_stat(remote: str, want_hash: bool, base: str, token: str, as_json: bool) -> int:
    """查看设备文件的大小/权限/类型（`--hash` 顺便算 sha256）。不存在不是错误。"""
    query = {"path": remote}
    if want_hash:
        query["hash"] = "1"
    url = base.rstrip("/") + "/v1/file/stat?" + urllib.parse.urlencode(query)
    try:
        with _pc_open(url, token, timeout=300.0) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        _print_http_error(exc)
        return EXIT_FAILED
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"连不上编排器（{base}）：{exc}", file=sys.stderr)
        return EXIT_OFFLINE

    result = json.loads(raw.decode("utf-8", "replace") or "{}")
    render(result, as_json)
    if not result.get("exists", True):
        print("（设备上没有这个文件）", file=sys.stderr)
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
    parser.add_argument("--pc-url", default=os.environ.get("A11Y_PC_URL", PC_DEFAULT_URL),
                        help=f"PC 侧编排器地址（logcat-stream/push/pull/stat 用），"
                             f"默认 {PC_DEFAULT_URL}，也可用环境变量 A11Y_PC_URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出全部工具")
    p_help = sub.add_parser("help", help="查看某个工具的参数")
    p_help.add_argument("tool")
    p_call = sub.add_parser("call", help="调用工具")
    p_call.add_argument("rest", nargs=argparse.REMAINDER)
    sub.add_parser("devices", help="列出在线设备")
    p_raw = sub.add_parser("raw", help="直接请求 REST 端点（逃生口）")
    p_raw.add_argument("rest", nargs=argparse.REMAINDER)

    # ---- 走 PC 侧编排器的四个（需要 adb）
    p_stream = sub.add_parser("logcat-stream", help="实时设备日志流（PC 编排器，需要 adb）")
    p_stream.add_argument("--lines", type=int, default=0, help="先补多少行历史（0=不补）")
    p_stream.add_argument("--max-lines", type=int, default=0, help="实时行数上限（0=不限）")
    p_stream.add_argument("--duration-ms", type=int, default=0, help="最长持续多久（0=不限）")
    p_stream.add_argument("--tag", default="", help="只看某个 tag")
    p_stream.add_argument("--level", default="", help="V/D/I/W/E/F")
    p_stream.add_argument("--filter", default="", help="logcat -e 的正则")
    p_stream.add_argument("--buffer", default="", help="main,system,crash,events")
    p_stream.add_argument("--format", default="", help="logcat -v 的格式，默认 threadtime")

    p_push = sub.add_parser("push", help="上传本地文件到设备（PC 编排器，需要 adb）")
    p_push.add_argument("local")
    p_push.add_argument("remote")
    p_push.add_argument("--offset", type=int, default=0,
                        help="续传：设备上已有多少字节，本地也从这里开始发")
    p_push.add_argument("--mode", default="", help="上传后 chmod 的八进制权限，如 644")
    p_push.add_argument("--verify", action="store_true", help="上传后核对 sha256")

    p_pull = sub.add_parser("pull", help="下载设备文件到本地（PC 编排器，需要 adb）")
    p_pull.add_argument("remote")
    p_pull.add_argument("local")
    p_pull.add_argument("--offset", type=int, default=0, help="从设备文件的第几字节开始")
    p_pull.add_argument("--length", type=int, default=0, help="取多少字节（0=到文件尾）")

    p_stat = sub.add_parser("stat", help="查看设备文件（PC 编排器，需要 adb）")
    p_stat.add_argument("remote")
    p_stat.add_argument("--hash", action="store_true", help="顺便算设备侧 sha256")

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

    if args.cmd in ("logcat-stream", "push", "pull", "stat"):
        token = args.token or os.environ.get("A11Y_PC_TOKEN", "")
        if not token:
            print("缺少令牌：用 --token 或环境变量 A11Y_TOKEN / A11Y_PC_TOKEN",
                  file=sys.stderr)
            return EXIT_BAD_ARGS
        if args.cmd == "logcat-stream":
            opts = {"format": args.format, "buffer": args.buffer, "tag": args.tag,
                    "level": args.level, "filter": args.filter, "lines": args.lines,
                    "maxLines": args.max_lines, "durationMs": args.duration_ms}
            return cmd_logcat_stream(opts, args.pc_url, token, as_json)
        if args.cmd == "push":
            return cmd_push(args.local, args.remote, args.offset, args.mode, args.verify,
                            args.pc_url, token, as_json)
        if args.cmd == "pull":
            return cmd_pull(args.remote, args.local, args.offset, args.length,
                            args.pc_url, token)
        return cmd_stat(args.remote, args.hash, args.pc_url, token, as_json)

    parser.print_help()
    return EXIT_BAD_ARGS


if __name__ == "__main__":
    raise SystemExit(main())
