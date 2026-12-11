#!/usr/bin/env python3
"""PC 侧编排器：给脚本一个统一入口，背后分流到两条通道。

    /v1/ui/*          ──HTTP──▶ 手机引擎（无障碍，经 hub 反连转发）
    /v1/shell         ──ADB───▶ 设备 shell（uid=2000，能做 pm/dumpsys/logcat）
    /v1/logcat        ──ADB───▶ 设备日志（一次性快照）
    /v1/logcat/stream ──ADB───▶ 设备日志（SSE 实时流）
    /v1/file/*        ──ADB───▶ 文件上传 / 下载 / 查看

用法：
    python server/orchestrator.py --token <令牌> --serial emulator-5554

    --ui-port 7912       手机引擎（或 hub）所在端口
    --port 7920          本编排器监听端口
    --serial             指定设备；不填则自动取第一台
    --no-adb             只转发 UI，禁用 shell（模拟无 ADB 环境）

流式与文件传输都只走 ADB，不改手机端 APK：这两个能力本来就依赖「PC 上有 adb」，
而没有 adb 时它们没有等价物（普通 App 读不了 logcat，也写不了公共目录）。
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from timeout_policy import timeout_for
from logging_setup import setup, add_level_arg

log = setup("mae.orchestrator")

# 不写死本机路径：优先环境变量，其次 PATH
ADB = os.environ.get("ADB") or shutil.which("adb") or "adb"


def mask_token(token: str) -> str:
    """令牌脱敏：只露首尾各 2 位，够确认"是不是同一把"，不足以复原。"""
    if not token:
        return "(空)"
    if len(token) <= 6:
        return "*" * len(token)
    return f"{token[:2]}…{token[-2:]}（{len(token)} 位）"

UI_ROUTES = {
    "/v1/ping", "/v1/device", "/v1/devices", "/v1/capabilities", "/v1/hierarchy", "/v1/find", "/v1/findall",
    "/v1/wait", "/v1/waitstable", "/v1/scroll", "/v1/click", "/v1/longclick",
    "/v1/swipe", "/v1/gesture", "/v1/drag", "/v1/pinch", "/v1/input", "/v1/global", "/v1/app/current", "/v1/app/start",
    "/v1/shell", "/v1/cancel", "/v1/ops", "/v1/screenshot",
}


class Config:
    token = ""
    serial = ""
    ui_base = "http://127.0.0.1:7912"
    adb_enabled = True


# 单条命令的输出上限：40 万行（约 3 MB）全量回传给脚本没有意义，
# 还会让调用侧的 json.loads 和内存一起飙。默认 64 KB，可用 maxBytes 调整。
DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024
MAX_OUTPUT_BYTES_LIMIT = 4 * 1024 * 1024


def clamp_output_limit(raw: object) -> int:
    """把调用方给的上限夹到 [1 KB, 4 MB]；非法值回落默认。"""
    try:
        value = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_MAX_OUTPUT_BYTES
    if value <= 0:
        return DEFAULT_MAX_OUTPUT_BYTES
    return max(1024, min(value, MAX_OUTPUT_BYTES_LIMIT))


def trim_output(text: str, max_bytes: int) -> tuple[str, bool, int]:
    """按字节上限截断文本，首尾各留一半。

    为什么保留尾部：`cat` 大文件、`ls -R` 这类命令，用户真正要看的是最后几行
    （报错、结论）。只留头部等于把最有用的部分丢掉。

    返回 (截断后的文本, 是否截断, 原始字节数)。
    """
    raw = text.encode("utf-8", "replace")
    total = len(raw)
    if total <= max_bytes:
        return text, False, total

    head_bytes = int(max_bytes * 0.3)
    tail_bytes = max_bytes - head_bytes
    head = raw[:head_bytes].decode("utf-8", "ignore")
    tail = raw[-tail_bytes:].decode("utf-8", "ignore")
    dropped = total - head_bytes - tail_bytes
    merged = f"{head}\n…… 已省略 {dropped} 字节（原输出 {total} 字节）……\n{tail}"
    return merged, True, total


def adb(*args: str, timeout: float = 30.0) -> tuple[int, str, str]:
    """执行 adb 命令，返回 (exitCode, stdout, stderr)。"""
    cmd = [ADB]
    if Config.serial:
        cmd += ["-s", Config.serial]
    cmd += list(args)
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return -1, "", f"adb 超时（{timeout}s）"
    except FileNotFoundError:
        return -1, "", f"找不到 adb: {ADB}"


#: 同时在跑的日志流上限。每条流占一个工作线程并持续拉起 `adb logcat` 子进程；
#: 不限的话「多开几个终端看日志」就能把 PC 侧打满。
MAX_LOG_STREAMS = 4

#: 日志流的并发名额（拒绝时不排队：新请求直接 503，而不是让调用方干等）
_stream_slots = threading.BoundedSemaphore(MAX_LOG_STREAMS)


def detect_device() -> str:
    code, out, _ = adb("devices")
    if code != 0:
        return ""
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            return parts[0]
    return ""


# ------------------------------------------------------------------ 流式：logcat

#: SSE 心跳间隔。设备安静时也要写点东西，否则中间的代理/客户端会判定连接死了。
SSE_HEARTBEAT_S = 15.0

#: 单次流最多推多少行。没人看的连接不该把 PC 侧带宽和内存吃光。
MAX_STREAM_LINES = 1_000_000

#: 单次流最长持续时间（毫秒）。默认不限，交给调用方自己断开。
MAX_STREAM_DURATION_MS = 24 * 3600 * 1000

#: backlog 最多取多少行（`logcat -t` 一次要读整个环形缓冲，太大很慢）。
MAX_BACKLOG_LINES = 100_000

#: logcat 读缓冲时打印的分隔头（`--------- beginning of main`），不是日志行。
LOGCAT_HEADER_PREFIX = "--------- beginning of"

#: logcat `-T` 认的时间格式：`MM-DD HH:MM:SS.mmm`。
_LOGCAT_TIME_RE = re.compile(r"^\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$")

#: 一行 threadtime 日志开头的时间戳（用来推进轮询游标）。
_LOGCAT_LINE_TIME_RE = re.compile(r"^(\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\s")

#: 轮询间隔（秒）。logcat 的输出是**块缓冲**的（实测约 4 KB 一块：单行新日志 20 秒都到
#: 不了 PC，管道 / pty / `-f` 写文件全一样），长驻进程读不到实时行，只能反复「打完就退出」。
LOGCAT_POLL_INTERVAL_S = 0.3

#: 单次轮询的超时（秒）。设备卡住时不能让一个 adb 调用把整条流拖死。
LOGCAT_POLL_TIMEOUT_S = 15.0

#: `-v` 只接受这些取值：写错会被 logcat 当成 filterspec，报错还看不出原因。
LOGCAT_FORMATS = {"brief", "long", "process", "raw", "tag", "thread", "threadtime", "time"}

#: `-b` 的取值。kernel 只在 userdebug/eng 上有，普通设备上会报错，所以照样放行。
LOGCAT_BUFFERS = {"main", "system", "radio", "events", "crash", "default", "all", "kernel"}

LOGCAT_LEVELS = "VDIWEFS"

#: tag 允许的字符集。tag 会拼成 `tag:level` 交给 logcat，必须挡住空格和冒号。
_TAG_RE = re.compile(r"^[A-Za-z0-9_.$@/-]{1,128}$")


def sse_frame(event: str, data: str) -> bytes:
    """按 SSE 规范编码一条事件。

    data 里的换行必须拆成多个 `data:` 行——否则一条多行日志会被客户端当成
    「事件结束」，后面的内容全部丢失。这是最容易写错的地方，所以单独抽出来测。
    """
    lines = "".join(f"data: {line}\n" for line in data.split("\n"))
    return f"event: {event}\n{lines}\n".encode("utf-8")


def _int_param(raw: str, name: str, minimum: int, maximum: int) -> int:
    """解析整数查询参数；不合法直接抛错，让调用方回 400 而不是悄悄回落默认值。

    流式和文件接口都是新加的，参数写错时「静默按默认值跑」比直接报错难查得多。
    """
    if raw == "":
        return 0
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} 需要整数，收到 {raw!r}")
    if value < minimum or value > maximum:
        raise ValueError(f"{name} 超出范围 [{minimum}, {maximum}]：{value}")
    return value


def parse_stream_params(query: str) -> dict:
    """解析并校验 `/v1/logcat/stream` 的查询串。

    所有值最终都会变成 logcat 的命令行参数。subprocess 用列表传参（不过 shell），
    所以真正要防的是「值被 logcat 当成另一个选项」——以 `-` 开头的值必须拒掉。
    """
    params = urllib.parse.parse_qs(query)

    def one(name: str, default: str = "") -> str:
        values = params.get(name)
        return values[0] if values else default

    out = {
        "format": one("format", "threadtime") or "threadtime",
        "buffer": one("buffer"),
        "tag": one("tag"),
        "level": one("level").upper(),
        "filter": one("filter"),
        "lines": _int_param(one("lines"), "lines", 0, MAX_BACKLOG_LINES),
        "maxLines": _int_param(one("maxLines"), "maxLines", 0, MAX_STREAM_LINES),
        "durationMs": _int_param(one("durationMs"), "durationMs", 0, MAX_STREAM_DURATION_MS),
    }

    if out["format"] not in LOGCAT_FORMATS:
        raise ValueError(f"format 不支持：{out['format']}（可用：{sorted(LOGCAT_FORMATS)}）")
    for name in out["buffer"].split(","):
        if name and name not in LOGCAT_BUFFERS:
            raise ValueError(f"buffer 不支持：{name}（可用：{sorted(LOGCAT_BUFFERS)}）")
    # R16：`LOGCAT_LEVELS` 是字符串，原来的 `in` 是子串判断，`"VDIWEF"` 这种乱写
    # 也能通过，然后被拼进 `tag:level` 交给 logcat。只认单个字母。
    if out["level"] and (len(out["level"]) != 1 or out["level"] not in LOGCAT_LEVELS):
        raise ValueError(f"level 只能是 {LOGCAT_LEVELS} 中的单个字母，收到 {out['level']!r}")
    if out["tag"] and not _TAG_RE.match(out["tag"]):
        raise ValueError(f"tag 含非法字符：{out['tag']!r}")
    if out["filter"].startswith("-"):
        raise ValueError("filter 不能以 - 开头（会被 logcat 当成选项）")
    if len(out["filter"]) > 512:
        raise ValueError("filter 太长（上限 512 字符）")
    return out


def _logcat_common_args(params: dict) -> list[str]:
    args = ["-v", params["format"]]
    if params["buffer"]:
        args += ["-b", params["buffer"]]
    if params["filter"]:
        args += ["-e", params["filter"]]
    if params["tag"]:
        args += [f"{params['tag']}:{params['level'] or 'V'}"]
        # 只给一个 tag 设级别时，其它 tag 默认仍是 V——不加 `*:S` 就是全量刷屏，
        # 「只看某个 tag」根本不成立（实测 1.5 秒 4844 行）。
        args.append("*:S")
    return args


def logcat_backlog_count(params: dict) -> int:
    """backlog 该向 logcat 要多少行（之后在 PC 侧只留最后 `lines` 行）。

    `logcat -t N` 的语义是「先取环形缓冲最后 N 行、**再**套过滤」，不是「最后 N 条
    匹配行」。过滤一收紧就几乎取不到东西——实测 `-t 3 ActivityManager:I *:S` 在设备上
    输出为空、退出码还是 0；放大到 `-t 500` 仍然是 0 行，而整个缓冲里有 282 行匹配。

    所以带 `tag`/`filter` 时直接把尾部取满（实测全缓冲 2.6 万行约 0.4 秒、过滤后只传
    585 行），再由调用方截回 `lines`；不带过滤时 `-t lines` 本来就是精确的。
    """
    if params["tag"] or params["filter"]:
        return MAX_BACKLOG_LINES
    return params["lines"]


def logcat_backlog_args(params: dict) -> list[str]:
    """backlog：`-d -t N` 打完就退出（实测 `-t` 会隐含 `-d`）。"""
    return ["logcat", "-d", "-t", str(logcat_backlog_count(params))] + _logcat_common_args(params)


def device_now() -> str:
    """设备当前时间，格式是 logcat `-T` 认的 `MM-DD HH:MM:SS.mmm`；取不到返回空串。

    `date` 的格式串带空格，必须整体加引号交给设备 shell，否则 toybox 会报
    「Max 1 argument」（实测）。取不到时间时调用方只能退回「重放缓冲区」，
    所以这里宁可返回空串也不要猜一个假时间。
    """
    code, out, _ = adb("shell", "date '+%m-%d %H:%M:%S.000'", timeout=10.0)
    value = out.strip()
    if code != 0 or not _LOGCAT_TIME_RE.match(value):
        return ""
    return value


def logcat_line_time(line: str) -> str:
    """取一行日志开头的时间戳（`MM-DD HH:MM:SS.mmm`）；不是 threadtime 行就返回空串。"""
    match = _LOGCAT_LINE_TIME_RE.match(line)
    return match.group(1) if match else ""


def logcat_poll_args(params: dict, since: str = "") -> list[str]:
    """增量取一段：`logcat -d [-T <游标>] + 公共参数`。

    必须带 `-d`：logcat 的输出是块缓冲的，只有进程退出时 stdio 才会刷出来（实测见
    `LOGCAT_POLL_INTERVAL_S` 的注释）。`-T` 挡掉游标之前的历史；`-T 0` 无效
    （实测「-T 0 invalid, setting to 1」），所以游标必须是真实时间。
    """
    args = ["logcat", "-d"]
    if since:
        args += ["-T", since]
    return args + _logcat_common_args(params)


def logcat_new_lines(rows: list[str], cursor: str,
                     seen: "collections.Counter[str]") -> tuple[list[str], str, "collections.Counter[str]"]:
    """从一次轮询的输出里挑出还没发过的行，并推进游标。

    `-T` 在游标那一刻是「含」还是「不含」不可靠（同一毫秒里可能还有新行写进来），
    所以游标只推进到最后一行的时间戳，再用 `seen` 记住那一刻**已经发过**的行：
    下次轮询把重复的那几行扣掉，同一毫秒里新写的行照发不误。
    时间戳比游标还早的行（设备时钟回拨）照发，但不会把游标往回带。

    注意 `seen` 本身不能被「抵消」掉：`-T` 是含边界的，下一次轮询还会把这一刻的行再吐
    一遍，抵消掉就等于把它们当新行重发。所以只在本次轮询里用一份副本做匹配。
    """
    fresh: list[str] = []
    new_cursor = cursor
    pending = collections.Counter(seen)
    for row in rows:
        stamp = logcat_line_time(row)
        if stamp and stamp == cursor and pending.get(row, 0) > 0:
            pending[row] -= 1
            continue
        fresh.append(row)
        if stamp and (not new_cursor or stamp >= new_cursor):
            new_cursor = stamp
    if new_cursor != cursor:
        new_seen: "collections.Counter[str]" = collections.Counter(
            row for row in fresh if logcat_line_time(row) == new_cursor)
    else:
        new_seen = collections.Counter(seen)
        for row in fresh:
            if logcat_line_time(row) == cursor:
                new_seen[row] += 1
    return fresh, new_cursor, new_seen


def logcat_cursor_from_dump(params: dict) -> str:
    """取不到设备时间时的兜底：整缓冲打一次，只留最后一行的时间当游标（历史行不发）。"""
    code, out, _ = adb(*logcat_poll_args(params, ""), timeout=60.0)
    if code != 0:
        return ""
    for row in reversed(out.splitlines()):
        stamp = logcat_line_time(row)
        if stamp:
            return stamp
    return ""


def adb_popen(args: list[str], **kwargs) -> subprocess.Popen:
    """起一个 adb 子进程（不等待）。与 `adb()` 的区别是拿到的是管道而不是结果。"""
    cmd = [ADB]
    if Config.serial:
        cmd += ["-s", Config.serial]
    cmd += list(args)
    return subprocess.Popen(cmd, **kwargs)


def terminate(proc: subprocess.Popen | None) -> None:
    """杀掉 adb 子进程并回收。

    流式接口的客户端断开后必须走这里：留着 `logcat` 就是让设备一直空转。
    先 kill 再关管道，否则读线程会卡在阻塞读上。
    """
    if proc is None:
        return
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    for stream in (proc.stdout, proc.stdin):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


# ------------------------------------------------------------------ 文件传输

#: 单次上传的上限。超过就 413，不让一个请求把 PC 侧磁盘/内存打满。
MAX_UPLOAD_BYTES = 512 * 1024 * 1024

#: offset / length 的取值上限（1 TB）。它只是「别传 nonsense」的下限保护：
#: 下载的 offset 合法地可以超过单次上传上限，所以不能拿 MAX_UPLOAD_BYTES 卡它，
#: 否则「offset 比文件大」会被误报成 400 BAD_ARGS 而不是 416。
MAX_FILE_OFFSET = 1 << 40

#: 读写 body 的块大小。取 64 KB：再大对 adb 的管道没有收益，再小 syscalls 太多。
IO_CHUNK = 64 * 1024

#: 读写 body 时「多久没有任何进展」就算卡死（秒）。
#: 客户端声明了 Content-Length 却只发一半就挂着，或者下载时客户端不再读响应，都会让
#: 一个工作线程被永久占住——实测一个 10 字节的短 body 就能把请求挂到客户端自己超时。
#: 不能直接给 Handler 设 `timeout`：SSE 流在两次写之间会静默十几秒，统一超时会把正常的
#: 日志流掐掉，所以只在读写 body 的那一段临时设、读完恢复原值。
SOCKET_IDLE_TIMEOUT_S = 60.0

#: 拒绝请求时最多陪对端读多少请求体（五次复核 R14）。超过就不再读、直接关连接：
#: 关连接是规范允许的，而无上限的排空会让一个错误的大上传把工作线程占满。
MAX_DRAIN_BYTES = 16 * 1024 * 1024

#: 路径长度上限（Linux PATH_MAX 是 4096）。
MAX_PATH_LEN = 4096

#: `chmod` 允许的八进制权限。
_MODE_RE = re.compile(r"^[0-7]{3,4}$")


def parse_file_params(query: str) -> dict:
    """解析并校验 `/v1/file/*` 的查询串。路径最终会拼进设备侧 shell 命令。"""
    params = urllib.parse.parse_qs(query)

    def one(name: str, default: str = "") -> str:
        values = params.get(name)
        return values[0] if values else default

    path = one("path")
    if not path:
        raise ValueError("缺少 path（设备侧路径）")
    if len(path) > MAX_PATH_LEN:
        raise ValueError(f"path 太长（上限 {MAX_PATH_LEN}）")
    if "\n" in path or "\r" in path or "\x00" in path:
        raise ValueError("path 不能含换行或 NUL")

    mode = one("mode")
    if mode and not _MODE_RE.match(mode):
        raise ValueError(f"mode 必须是 3~4 位八进制，收到 {mode!r}")

    return {
        "path": path,
        "offset": _int_param(one("offset"), "offset", 0, MAX_FILE_OFFSET),
        "length": _int_param(one("length"), "length", 0, MAX_FILE_OFFSET),
        "mode": mode,
        "verify": one("verify").lower() in ("1", "true", "yes", "on"),
        "hash": one("hash").lower() in ("1", "true", "yes", "on"),
        #: 续传时远端前 `offset` 字节的期望摘要（R18 小项）；空串表示不校验
        "prefix": one("prefixSha256").strip().lower(),
    }


def quote_remote(path: str) -> str:
    """设备侧路径 → shell 安全参数。

    `adb shell` 的最后一个参数会在设备上被 shell 再解析一次，所以必须自己引号化，
    否则路径里的空格、`;`、`$()` 都会变成命令注入。
    """
    return shlex.quote(path)


def stat_remote(path: str) -> dict:
    """读设备侧文件的大小/权限/类型。

    `stat` 失败就当「不存在」——它同时覆盖了「没这个文件」和「没权限看」，
    调用方拿到 `exists:false` 后再决定是 404 还是提示权限。
    """
    quoted = quote_remote(path)
    code, out, err = adb("shell", f"stat -c '%s|%a|%F|%Y' {quoted}", timeout=15.0)
    text = out.strip()
    if code != 0 or text.count("|") != 3:
        return {"path": path, "exists": False, "size": 0, "mode": "", "type": "", "mtime": 0,
                "error": err.strip() or "stat 失败"}
    size, mode, kind, mtime = text.split("|")
    try:
        return {"path": path, "exists": True, "size": int(size), "mode": mode,
                "type": kind.strip(), "mtime": int(mtime), "error": ""}
    except ValueError:
        return {"path": path, "exists": False, "size": 0, "mode": "", "type": "", "mtime": 0,
                "error": f"stat 输出无法解析：{text!r}"}


def remote_sha256(path: str) -> str:
    """设备侧算 sha256（本地读一遍，不走网络传输）。失败返回空串。"""
    code, out, _ = adb("shell", f"sha256sum {quote_remote(path)}", timeout=300.0)
    if code != 0:
        return ""
    parts = out.strip().split()
    return parts[0] if parts else ""


def remote_prefix_sha256(path: str, length: int) -> str:
    """设备侧只算前 `length` 字节的摘要（续传前校验远端已有前缀，R18 小项）。

    只读前缀、不把整段拉回 PC：`head -c` 在设备上截断，管道进 `sha256sum`。
    失败返回空串——调用方按「校验不了」处理，不该静默当成匹配。
    """
    if length <= 0:
        return ""
    command = f"head -c {length} {quote_remote(path)} | sha256sum"
    code, out, _ = adb("shell", command, timeout=300.0)
    if code != 0:
        return ""
    parts = out.strip().split()
    return parts[0] if parts else ""


def adb_push(local: str, remote: str) -> tuple[int, str, str]:
    """`adb push`。走 sync 协议，比 `cat >>` 快，也不受 shell 解析影响。"""
    return adb("push", local, remote, timeout=600.0)


#: 远端分块临时文件的序号。同一进程里并发续传也不能撞名。
_PART_SEQ = itertools.count()


def remote_part_path() -> str:
    """续传时用来暂存分块的设备侧路径。

    放 `/data/local/tmp`：shell 用户（uid=2000）可写，adb root 下也能写，
    而且不会污染用户看得见的目录。
    """
    return f"/data/local/tmp/a11y-push-{os.getpid()}-{time.time_ns()}-{next(_PART_SEQ)}.part"


def append_command(target: str, part: str, offset: int) -> str:
    """续传用的设备侧命令：先截断到 offset，再把分块文件追加上去。

    **不能**用 `cat >> 目标` 直接吃 adb 的 stdin：Windows 上的 adb.exe 以文本模式读
    stdin，遇到 0x1A（Ctrl-Z）就当 EOF，二进制内容会被悄悄截断——实测 500 字节的
    随机数据只落盘 114 字节，而且退出码是 0，看起来完全成功。

    所以分块先 `adb push` 成远端临时文件（sync 协议，二进制安全），再在设备侧
    `cat` 追加。`truncate` 在前：把上次没写完的尾巴丢掉，保证 offset 之后的内容
    全部来自这一块。
    """
    quoted_target = quote_remote(target)
    return (f"truncate -s {offset} {quoted_target} && "
            f"cat {quote_remote(part)} >> {quoted_target}")


def pull_range_command(path: str, offset: int, length: int, size: int) -> str:
    """拼下载命令。片段走 `tail -c +N | head -c M`（实测可用）。

    即使整文件也用 `head -c <size>` 而不是裸 `cat`：`Content-Length` 是按 stat 时
    的大小算的，文件在传输过程中变大时裸 `cat` 会多发字节，客户端就会把它当成
    下一个响应的开头。
    """
    quoted = quote_remote(path)
    if offset == 0:
        return f"head -c {length} {quoted}"
    return f"tail -c +{offset + 1} {quoted} | head -c {length}"


def _payload_of(body: bytes | None, query: str) -> dict:
    """从 body 或查询串里抠出 timeoutMs，供超时推算使用。"""
    if body:
        try:
            parsed = json.loads(body.decode("utf-8") or "{}")
            if isinstance(parsed, dict):
                return parsed
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
    if query:
        params = urllib.parse.parse_qs(query)
        out: dict = {}
        for key in ("timeoutMs", "cmd"):
            values = params.get(key)
            if values:
                out[key] = values[0]
        if "timeoutMs" in out:
            try:
                out["timeoutMs"] = int(out["timeoutMs"])
            except (TypeError, ValueError):
                out.pop("timeoutMs", None)
        return out
    return {}


def ui_request(path: str, method: str, body: bytes | None,
               query: str = "") -> tuple[int, bytes, str]:
    """把请求转发给手机引擎，返回 (status, body, contentType)。

    查询串必须一起带过去：多机场景下 `?device=...` 就在里面，丢了它就会
    静默操作到「默认那一台」上——这类错误最难查。
    """
    url = Config.ui_base + path + (f"?{query}" if query else "")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"X-Auth-Token": Config.token, "Content-Type": "application/json"},
        method=method,
    )
    # 超时跟着请求里的 timeoutMs 走：写死 30s 会让 wait/scroll 在新版里必然 503
    # （三次复核 R7）。payload 在 body 里，method 非 POST 时从查询串里找。
    wait = timeout_for(path, _payload_of(body, query))

    try:
        with urllib.request.urlopen(req, timeout=wait) as r:
            return r.status, r.read(), r.headers.get("Content-Type", "application/json")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), "application/json"
    except urllib.error.URLError as e:
        return 503, json.dumps(
            {"ok": False, "error": f"UI_CHANNEL_UNAVAILABLE: {e.reason}"}
        ).encode(), "application/json"


def capabilities() -> dict:
    shell_kind = "none"
    if Config.adb_enabled:
        code, out, _ = adb("exec-out", "id")
        if code == 0:
            if "uid=2000" in out:
                shell_kind = "adb-shell"      # 正常 shell 身份
            elif "uid=0" in out:
                shell_kind = "adb-root"       # adbd 以 root 运行（adb root）
            else:
                shell_kind = "adb-other"

    ui_ok = False
    sem = "unknown"
    try:
        st, body, _ = ui_request("/v1/ping", "GET", None)
        if st == 200:
            info = json.loads(body)
            ui_ok = bool(info.get("accessibility"))
            sem = "ready" if ui_ok else "accessibility_not_ready"
    except Exception:
        sem = "unreachable"

    return {
        "ok": True,
        "channels": {
            "ui": {"available": ui_ok, "state": sem, "transport": "reverse-hub"},
            "shell": {"available": shell_kind != "none", "kind": shell_kind, "via": "adb"},
            "logcat": {"available": Config.adb_enabled, "snapshot": "/v1/logcat",
                       "stream": "/v1/logcat/stream"},
            "file": {"available": Config.adb_enabled, "push": "/v1/file/push",
                     "pull": "/v1/file/pull", "stat": "/v1/file/stat",
                     "maxUploadBytes": MAX_UPLOAD_BYTES},
        },
        "device": {
            "serial": Config.serial,
            "model": adb("shell", "getprop", "ro.product.model")[1].strip() if Config.adb_enabled else "",
            "sdk": adb("shell", "getprop", "ro.build.version.sdk")[1].strip() if Config.adb_enabled else "",
        },
    }


def make_handler():
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if not raw.strip():
                return {}
            try:
                return json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return {}

        def _drain_body(self) -> bool:
            """把对端声明的请求体读完并丢掉（不缓存），用于"还没读 body 就要拒绝"的分支。

            五次复核 R14：401/404/405 原来都是「不读请求体直接回响应」。对端如果带了大
            body（把文件传到了错误的端点、或用错令牌重试），我们先关连接，内核会把还在
            路上的响应变成 RST——调用方看到的是难懂的「连接被重置」而不是 401。
            """
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                # chunked 没有声明长度，不知道读到哪才算完；宁可关连接
                self.close_connection = True
                return False
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self.close_connection = True
                return False
            if length <= 0:
                return True
            return self._drain(length)

        def _handle(self, method: str) -> None:
            if self.headers.get("X-Auth-Token") != Config.token:
                # R14：先排空请求体再回 401，否则带大 body 的调用方只会收到 RST
                self._drain_body()
                self._json(401, {"ok": False, "error": "UNAUTHORIZED"})
                return

            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if path == "/v1/capabilities":
                self._json(200, capabilities())
                return

            if path == "/v1/shell":
                self._shell(method)
                return

            if path == "/v1/logcat":
                self._logcat(query)
                return

            # 流式与文件传输只走 ADB：没有 adb 时它们没有等价物，直接 503
            if path == "/v1/logcat/stream":
                if method != "GET":
                    self._drain_body()
                    self._json(405, {"ok": False, "error": "METHOD_NOT_ALLOWED",
                                     "allow": "GET"})
                    return
                self._logcat_stream(parsed.query)
                return

            if path == "/v1/file/push":
                # 请求体就是文件内容，用 GET 发会把 body 丢掉
                if method != "POST":
                    self._drain_body()
                    self._json(405, {"ok": False, "error": "METHOD_NOT_ALLOWED",
                                     "allow": "POST"})
                    return
                self._file_push(parsed.query)
                return

            if path == "/v1/file/pull":
                if method != "GET":
                    self._drain_body()
                    self._json(405, {"ok": False, "error": "METHOD_NOT_ALLOWED",
                                     "allow": "GET"})
                    return
                self._file_pull(parsed.query)
                return

            if path == "/v1/file/stat":
                self._file_stat(parsed.query)
                return

            if path in UI_ROUTES:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method == "POST" else None
                code, data, ctype = ui_request(path, method, body, parsed.query)
                self._send(code, data, ctype)
                return

            self._drain_body()
            self._json(404, {"ok": False, "error": "NO_ROUTE", "uri": path})

        def _shell(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""

            # 没有 ADB 时，退回到设备侧通道（Shizuku / root）
            if not Config.adb_enabled:
                code, data, ctype = ui_request("/v1/shell", "POST", raw)
                self._send(code, data, ctype)
                return

            try:
                payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except json.JSONDecodeError:
                payload = {}

            cmd = (payload.get("cmd") or "").strip()
            if not cmd:
                self._json(400, {"ok": False, "error": "EMPTY_CMD"})
                return
            timeout = timeout_for("shell", payload)
            started = time.time()
            code, out, err = adb("shell", cmd, timeout=timeout)
            # ADB 通道把设备输出整段回传，同样要限流：外部命令一条 `cat` 就能
            # 吐上百 MB，调用侧 json.loads 会直接吃掉几百 MB 内存。
            # R17：工具层只发 maxChars（引擎按字符截），ADB 通道按字节截，两个都要认。
            limit = clamp_output_limit(payload.get("maxBytes", payload.get("maxChars")))
            raw_out, raw_err = out, err
            out, truncated, total = trim_output(raw_out, limit)
            err, err_truncated, err_total = trim_output(raw_err, limit)
            self._json(200, {
                "ok": code == 0,
                "exitCode": code,
                "stdout": out,
                "stderr": err,
                "elapsedMs": int((time.time() - started) * 1000),
                "cmd": cmd,
                "kind": "adb",
                "truncated": truncated or err_truncated,
                "stdoutBytes": total,
                "stderrBytes": err_total,
                "maxBytes": limit,
                # 与引擎侧 ShellResult 的字段对齐（R18）：ADB 通道没法走 OpRegistry 取消，
                # 但调用方按同一份 schema 解析时不该缺字段。
                "cancelled": False,
                "droppedChars": max(0, len(raw_out) - len(out)) + max(0, len(raw_err) - len(err)),
            })

        def _logcat(self, query: dict) -> None:
            if not Config.adb_enabled:
                self._json(503, {"ok": False, "error": "LOGCAT_UNAVAILABLE"})
                return
            # R15：`int(...)` 遇到 `?lines=abc` 会直接抛 ValueError，连接被掐断、
            # 调用方拿不到任何 JSON；超大 `lines` 也没上限，能把内存打满。
            try:
                want = _int_param((query.get("lines") or ["200"])[0], "lines", 0,
                                  MAX_BACKLOG_LINES)
            except ValueError as exc:
                self._json(400, {"ok": False, "error": "BAD_ARGS", "message": str(exc)})
                return
            lines = want or 200
            filt = (query.get("filter") or [""])[0]
            args = ["logcat", "-d", "-t", str(lines)]
            if filt:
                args += ["-e", filt]
            code, out, err = adb(*args)
            limit = clamp_output_limit((query.get("maxBytes") or [None])[0])
            text, truncated, total = trim_output(out, limit)
            self._json(200, {
                "ok": code == 0,
                "lines": text.splitlines(),
                "stderr": err,
                "truncated": truncated,
                "stdoutBytes": total,
                "maxBytes": limit,
            })

        # ---------------------------------------------- 流式：logcat（SSE）

        def _sse_write(self, data: bytes) -> None:
            self.wfile.write(data)
            self.wfile.flush()

        @contextlib.contextmanager
        def _idle_timeout(self):
            """读写 body 期间给连接加空闲超时，结束后恢复原值。

            超时只覆盖「传输 body」这一段：SSE 流的静默是正常的，不能被它误伤。
            """
            previous = self.connection.gettimeout()
            self.connection.settimeout(SOCKET_IDLE_TIMEOUT_S)
            try:
                yield
            finally:
                try:
                    self.connection.settimeout(previous)
                except OSError:
                    pass

        def _drain(self, length: int) -> bool:
            """把请求体读完丢掉。返回 False 表示没读完（客户端断了或卡住了）。

            拒绝一个上传请求时必须先收完 body：直接关连接的话，客户端还没读到
            413 就先收到 RST，报错会变成难懂的「连接被重置」。
            """
            left = length
            try:
                with self._idle_timeout():
                    while left > 0:
                        chunk = self.rfile.read(min(IO_CHUNK, left))
                        if not chunk:
                            self.close_connection = True
                            return False
                        left -= len(chunk)
            except (TimeoutError, OSError):
                # body 没读完，连接上的字节流已经对不上了，不能再复用
                self.close_connection = True
                return False
            return True

        def _logcat_stream(self, query: str) -> None:
            """SSE 实时日志流。

            设备侧 logcat 是块缓冲的，长驻进程 + 读管道拿不到实时行（实测 20 秒 0 行），
            所以这里改成轮询 `logcat -d -T <游标>`：每次 adb 调用都会退出，stdio 随之刷出。
            事件：`backlog`（先补的历史行）、`line`（实时行）、`error`、`end`。
            """
            if not Config.adb_enabled:
                self._json(503, {"ok": False, "error": "LOGCAT_UNAVAILABLE"})
                return
            try:
                params = parse_stream_params(query)
            except ValueError as exc:
                self._json(400, {"ok": False, "error": "BAD_ARGS", "message": str(exc)})
                return
            if not _stream_slots.acquire(blocking=False):
                self._json(503, {"ok": False, "error": "LOGCAT_BUSY",
                                 "message": f"同时最多 {MAX_LOG_STREAMS} 条日志流，请稍后再试"})
                return
            try:
                self._logcat_stream_body(params)
            finally:
                _stream_slots.release()

        def _logcat_stream_body(self, params: dict) -> None:
            """真正发流的部分（并发名额已在 `_logcat_stream` 里拿到）。"""
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                # 中间有代理的话默认会缓冲，缓冲了就不叫「实时」了
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
            except OSError:
                return
            # 没有 Content-Length 的流只能靠关连接来结束
            self.close_connection = True

            started = time.time()
            deadline = started + params["durationMs"] / 1000.0 if params["durationMs"] else 0.0
            max_lines = params["maxLines"]
            backlog = 0
            sent = 0
            reason = "eof"
            try:
                if params["lines"] > 0:
                    code, out, err = adb(*logcat_backlog_args(params), timeout=60.0)
                    if code != 0:
                        self._sse_write(sse_frame("error", json.dumps(
                            {"ok": False, "error": "LOGCAT_FAILED",
                             "stderr": err.strip()[:2000]}, ensure_ascii=False)))
                        reason = "error"
                    else:
                        # `-t` 是「先取尾部再过滤」，所以多取的行在这里截回 lines；
                        # 分隔头（`--------- beginning of main`）不是日志行，先剔掉
                        rows = [row for row in out.splitlines()
                                if not row.startswith(LOGCAT_HEADER_PREFIX)]
                        for line in rows[-params["lines"]:]:
                            self._sse_write(sse_frame("backlog", line))
                            backlog += 1

                if reason != "error":
                    # 历史已经由 backlog 发过，实时流必须从「现在」开始，否则会把整个
                    # 缓冲区再重放一遍；取不到设备时间时用整缓冲的最后一行时间定游标
                    cursor = device_now() or logcat_cursor_from_dump(params)
                    seen: "collections.Counter[str]" = collections.Counter()
                    last_write = time.time()
                    while True:
                        if deadline and time.time() >= deadline:
                            reason = "duration"
                            break
                        if max_lines and sent >= max_lines:
                            reason = "max_lines"
                            break
                        code, out, err = adb(*logcat_poll_args(params, cursor),
                                             timeout=LOGCAT_POLL_TIMEOUT_S)
                        if code != 0:
                            self._sse_write(sse_frame("error", json.dumps(
                                {"ok": False, "error": "LOGCAT_FAILED",
                                 "stderr": err.strip()[:2000]}, ensure_ascii=False)))
                            reason = "error"
                            break
                        rows = [row for row in out.splitlines()
                                if row and not row.startswith(LOGCAT_HEADER_PREFIX)]
                        fresh, cursor, seen = logcat_new_lines(rows, cursor, seen)
                        for line in fresh:
                            self._sse_write(sse_frame("line", line))
                            sent += 1
                            last_write = time.time()
                            if max_lines and sent >= max_lines:
                                reason = "max_lines"
                                break
                        if reason == "max_lines":
                            break
                        if time.time() - last_write >= SSE_HEARTBEAT_S:
                            self._sse_write(b": ping\n\n")
                            last_write = time.time()
                        wait = LOGCAT_POLL_INTERVAL_S
                        if deadline:
                            wait = min(wait, max(0.0, deadline - time.time()))
                        if wait > 0:
                            time.sleep(wait)
            except (BrokenPipeError, ConnectionResetError, OSError):
                reason = "client_closed"
            try:
                self._sse_write(sse_frame("end", json.dumps(
                    {"ok": reason not in ("error",), "reason": reason, "lines": sent,
                     "backlog": backlog,
                     "elapsedMs": int((time.time() - started) * 1000)},
                    ensure_ascii=False)))
            except OSError:
                pass

        # ---------------------------------------------- 文件传输（只走 ADB）

        def _file_push(self, query: str) -> None:
            """请求体就是文件内容，**不**包 multipart。

            整文件：body 流式写本地临时文件再 `adb push`（不整段进内存）。
            续传（offset>0）：body 同样先落本地临时文件，`adb push` 成设备侧分块，
            再在设备上 `truncate -s <offset> && cat 分块 >> 目标`。
            不能把二进制直接喂给 adb 的 stdin——原因见 `append_command`。
            """
            if not Config.adb_enabled:
                # body 还没读，直接关连接：留着它会被当成下一个请求的开头
                self.close_connection = True
                self._json(503, {"ok": False, "error": "ADB_UNAVAILABLE"})
                return
            if self.headers.get("Transfer-Encoding"):
                # chunked 没有 Content-Length，无从知道该读多少，只能关连接
                self.close_connection = True
                self._json(400, {"ok": False, "error": "BAD_ARGS",
                                 "message": "不支持 chunked 请求体，请带 Content-Length"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                params = parse_file_params(query)
            except ValueError as exc:
                self._drain(length)
                self._json(400, {"ok": False, "error": "BAD_ARGS", "message": str(exc)})
                return

            if length > MAX_UPLOAD_BYTES:
                # CLI 侧会先看文件大小，正常不会走到这里；这里只是兜底
                self._drain(length)
                self._json(413, {"ok": False, "error": "TOO_LARGE",
                                 "maxUploadBytes": MAX_UPLOAD_BYTES})
                return
            if params["verify"] and params["offset"] > 0:
                self._drain(length)
                self._json(400, {"ok": False, "error": "BAD_ARGS",
                                 "message": "verify 只支持整文件上传（offset=0）；"
                                            "续传后请用 /v1/file/stat?hash=1 核对"})
                return

            path = params["path"]
            offset = params["offset"]
            quoted = quote_remote(path)
            started = time.time()
            digest = hashlib.sha256()
            got = 0
            kind = "adb-push" if offset == 0 else "append"
            part = "" if offset == 0 else remote_part_path()

            if offset > 0:
                # 续传前先确认设备上的文件确实有 offset 那么多字节
                info = stat_remote(path)
                if not info["exists"]:
                    self._drain(length)
                    self._json(409, {"ok": False, "error": "OFFSET_MISMATCH",
                                     "hint": "设备上没有这个文件，offset 必须从 0 开始",
                                     "offset": offset})
                    return
                if info["size"] < offset:
                    self._drain(length)
                    self._json(409, {"ok": False, "error": "OFFSET_MISMATCH",
                                     "hint": "offset 比设备上的文件还大",
                                     "offset": offset, "size": info["size"]})
                    return
                # 续传要确认远端前缀确实是本文件的头部（R18 小项）：只比大小的话，
                # 设备上躺着一个「同样大小但内容不同」的文件就会拼出损坏文件。
                if params["prefix"]:
                    remote_prefix = remote_prefix_sha256(path, offset)
                    if not remote_prefix:
                        self._drain(length)
                        self._json(409, {"ok": False, "error": "PREFIX_UNVERIFIABLE",
                                         "hint": "设备上算不出远端前缀摘要，无法确认续传起点",
                                         "offset": offset})
                        return
                    if remote_prefix != params["prefix"]:
                        self._drain(length)
                        self._json(409, {"ok": False, "error": "PREFIX_MISMATCH",
                                         "hint": "远端前缀与本地文件不一致，请删掉设备侧文件后重传",
                                         "offset": offset,
                                         "expected": params["prefix"],
                                         "remotePrefix": remote_prefix})
                        return

            handle = tempfile.NamedTemporaryFile(delete=False, suffix=".a11y-push")
            tmp = handle.name
            try:
                try:
                    with self._idle_timeout():
                        while got < length:
                            # read1：有多少先收多少。用 read 的话它会一直等到凑满
                            # IO_CHUNK 才返回，超时那一刻已经到手的字节会被吞掉，
                            # 报错里的 received 就成了 0，排查时会被误导
                            chunk = self.rfile.read1(min(IO_CHUNK, length - got))
                            if not chunk:
                                break
                            handle.write(chunk)
                            digest.update(chunk)
                            got += len(chunk)
                except TimeoutError:
                    # 客户端声明了长度却不发完：不能无限等，否则一个连接就占住一个线程
                    self.close_connection = True
                    self._json(408, {"ok": False, "error": "BODY_TIMEOUT",
                                     "expected": length, "received": got,
                                     "idleTimeoutS": SOCKET_IDLE_TIMEOUT_S})
                    return
                handle.close()
                if got != length:
                    self.close_connection = True
                    self._json(400, {"ok": False, "error": "SHORT_BODY",
                                     "expected": length, "received": got})
                    return
                if offset == 0:
                    code, out, err = adb_push(tmp, path)
                    if code != 0:
                        self._json(502, {"ok": False, "error": "PUSH_FAILED",
                                         "stderr": (err or out).strip()[:2000]})
                        return
                else:
                    code, out, err = adb_push(tmp, part)
                    if code != 0:
                        self._json(502, {"ok": False, "error": "PUSH_FAILED",
                                         "stderr": (err or out).strip()[:2000],
                                         "hint": "分块临时文件写入设备失败"})
                        return
                    code, out, err = adb("shell", append_command(path, part, offset),
                                         timeout=600.0)
                    if code != 0:
                        self._json(502, {"ok": False, "error": "PUSH_FAILED",
                                         "stderr": (err or out).strip()[:2000]})
                        return
            finally:
                try:
                    handle.close()
                except OSError:
                    pass
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                if part:
                    # 失败也要清掉分块，否则设备上会攒一堆 .part
                    adb("shell", f"rm -f {quote_remote(part)}", timeout=30.0)

            if params["mode"]:
                adb("shell", f"chmod {params['mode']} {quoted}", timeout=15.0)

            info = stat_remote(path)
            expected = offset + got
            if info["exists"] and info["size"] != expected:
                # adb 说成功但大小对不上：内容被截断或被别的进程改过。
                # 宁可报错，也不要让调用方以为文件是完整的。
                self._json(502, {"ok": False, "error": "SIZE_MISMATCH", "path": path,
                                 "expected": expected, "size": info["size"],
                                 "bytes": got, "offset": offset})
                return
            result = {
                "ok": True, "path": path, "bytes": got, "offset": offset,
                "size": info["size"], "sha256": digest.hexdigest(),
                "elapsedMs": int((time.time() - started) * 1000), "kind": kind,
            }
            if params["verify"]:
                device_hash = remote_sha256(path)
                result["deviceSha256"] = device_hash
                result["verified"] = bool(device_hash) and device_hash == result["sha256"]
                if not result["verified"]:
                    result["ok"] = False
                    result["error"] = "VERIFY_FAILED"
            self._json(200 if result["ok"] else 502, result)

        def _file_pull(self, query: str) -> None:
            """响应体就是文件内容（application/octet-stream），可按 offset/length 取片段。"""
            if not Config.adb_enabled:
                self._json(503, {"ok": False, "error": "ADB_UNAVAILABLE"})
                return
            try:
                params = parse_file_params(query)
            except ValueError as exc:
                self._json(400, {"ok": False, "error": "BAD_ARGS", "message": str(exc)})
                return

            path = params["path"]
            info = stat_remote(path)
            if not info["exists"]:
                self._json(404, {"ok": False, "error": "FILE_NOT_FOUND", "path": path,
                                 "detail": info.get("error", "")})
                return
            if info["type"] == "directory":
                self._json(400, {"ok": False, "error": "IS_A_DIRECTORY", "path": path})
                return

            size = info["size"]
            offset = params["offset"]
            if offset > size:
                self._json(416, {"ok": False, "error": "RANGE_NOT_SATISFIABLE",
                                 "offset": offset, "size": size})
                return
            length = size - offset
            if params["length"]:
                length = min(params["length"], size - offset)

            # 响应头只放 ASCII 数字：路径可能含中文，塞进头里 send_header 会炸
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            self.send_header("X-File-Size", str(size))
            self.send_header("X-File-Offset", str(offset))
            self.send_header("X-File-Length", str(length))
            self.end_headers()
            if length == 0:
                return

            with tempfile.TemporaryFile() as errfile:
                proc = adb_popen(["exec-out", pull_range_command(path, offset, length, size)],
                                 stdout=subprocess.PIPE, stderr=errfile, bufsize=0)
                try:
                    sent = 0
                    with self._idle_timeout():
                        while sent < length:
                            chunk = proc.stdout.read(min(IO_CHUNK, length - sent))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            sent += len(chunk)
                    if sent != length:
                        # 长度对不上，连接状态已不可信，必须关掉
                        self.close_connection = True
                        log.warning("pull 短读：%s 期望 %d 实得 %d", path, length, sent)
                except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                    self.close_connection = True
                    if isinstance(exc, TimeoutError):
                        # 客户端不再读响应：socket 写缓冲写满后就会一直阻塞
                        log.warning("pull 写超时：%s 客户端 %s 秒没有读取", path,
                                    SOCKET_IDLE_TIMEOUT_S)
                finally:
                    terminate(proc)

        def _file_stat(self, query: str) -> None:
            if not Config.adb_enabled:
                self._json(503, {"ok": False, "error": "ADB_UNAVAILABLE"})
                return
            try:
                params = parse_file_params(query)
            except ValueError as exc:
                self._json(400, {"ok": False, "error": "BAD_ARGS", "message": str(exc)})
                return
            info = stat_remote(params["path"])
            # 不存在不是错误：查询的语义就是「它在不在」，404 留给 pull
            result = {"ok": True, **info}
            if params["hash"] and info["exists"] and info["type"] != "directory":
                result["sha256"] = remote_sha256(params["path"])
            self._json(200, result)

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return Handler


def _assert_port_free(port: int, host: str = "127.0.0.1") -> None:
    """端口已被占用就直接退出。

    Windows 上 `HTTPServer.allow_reuse_address=1`（SO_REUSEADDR）允许**第二个进程**
    绑定一个已被占用的端口且不报错，连接照样被旧进程接走——表现是「改了代码却在跑
    老逻辑」，排查起来非常费时间。所以绑定前先探一下，宁可启动失败。
    """
    import socket

    with socket.socket() as probe:
        probe.settimeout(0.5)
        if probe.connect_ex((host, port)) == 0:
            raise SystemExit(
                f"端口 {host}:{port} 已被占用（多半是上一个编排器没退出）。"
                f"请结束旧进程，或用 --port 换一个端口。")


def main() -> None:
    ap = argparse.ArgumentParser(description="A11y Driver PC 侧编排器")
    ap.add_argument("--token", required=True)
    ap.add_argument("--port", type=int, default=7920)
    ap.add_argument("--ui-port", type=int, default=7912)
    ap.add_argument("--serial", default="")
    ap.add_argument("--no-adb", action="store_true")
    add_level_arg(ap)
    args = ap.parse_args()
    setup("mae.orchestrator", args.log_level)

    _assert_port_free(args.port)

    Config.token = args.token
    Config.ui_base = f"http://127.0.0.1:{args.ui_port}"
    Config.adb_enabled = not args.no_adb
    Config.serial = args.serial or (detect_device() if Config.adb_enabled else "")

    log.info(f"[*] UI 通道      → {Config.ui_base}")
    if Config.adb_enabled:
        log.info(f"[*] Shell 通道   → adb -s {Config.serial or '(第一台)'}")
    else:
        log.info("[*] Shell 通道   → 已禁用（--no-adb）")
    log.info(f"[*] 本服务监听   → http://127.0.0.1:{args.port}")
    # 不打印令牌本身：控制台输出常被复制进 issue / 聊天记录（工程规范第 3 条）
    log.info("[*] 令牌         → 已设置（%s，不打印）", mask_token(args.token))

    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler())
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.shutdown()


if __name__ == "__main__":
    main()

