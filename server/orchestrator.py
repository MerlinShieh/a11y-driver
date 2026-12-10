#!/usr/bin/env python3
"""PC 侧编排器：给脚本一个统一入口，背后分流到两条通道。

    /v1/ui/*   ──HTTP──▶ 手机引擎（无障碍，经 hub 反连转发）
    /v1/shell  ──ADB───▶ 设备 shell（uid=2000，能做 pm/dumpsys/logcat）
    /v1/logcat ──ADB───▶ 设备日志

用法：
    python server/orchestrator.py --token <令牌> --serial emulator-5554

    --ui-port 7912       手机引擎（或 hub）所在端口
    --port 7920          本编排器监听端口
    --serial             指定设备；不填则自动取第一台
    --no-adb             只转发 UI，禁用 shell（模拟无 ADB 环境）
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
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


def detect_device() -> str:
    code, out, _ = adb("devices")
    if code != 0:
        return ""
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            return parts[0]
    return ""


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
            "logcat": {"available": Config.adb_enabled},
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

        def _handle(self, method: str) -> None:
            if self.headers.get("X-Auth-Token") != Config.token:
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

            if path in UI_ROUTES:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method == "POST" else None
                code, data, ctype = ui_request(path, method, body, parsed.query)
                self._send(code, data, ctype)
                return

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
            timeout = float(payload.get("timeoutMs", 30000)) / 1000.0
            started = time.time()
            code, out, err = adb("shell", cmd, timeout=timeout)
            # ADB 通道把设备输出整段回传，同样要限流：外部命令一条 `cat` 就能
            # 吐上百 MB，调用侧 json.loads 会直接吃掉几百 MB 内存。
            limit = clamp_output_limit(payload.get("maxBytes"))
            out, truncated, total = trim_output(out, limit)
            err, err_truncated, err_total = trim_output(err, limit)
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
            })

        def _logcat(self, query: dict) -> None:
            if not Config.adb_enabled:
                self._json(503, {"ok": False, "error": "LOGCAT_UNAVAILABLE"})
                return
            lines = int((query.get("lines") or ["200"])[0])
            filt = (query.get("filter") or [""])[0]
            args = ["logcat", "-d", "-t", str(lines)]
            if filt:
                args += ["-e", filt]
            code, out, err = adb(*args)
            self._json(200, {
                "ok": code == 0,
                "lines": out.splitlines(),
                "stderr": err,
            })

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return Handler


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

