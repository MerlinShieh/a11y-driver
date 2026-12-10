#!/usr/bin/env python3
"""反连 hub：手机主动连过来，PC 侧脚本仍然用 http://127.0.0.1:7912 访问。

用法：
    python server/hub.py --token <手机界面上的令牌>

    --http-port 7912      PC 本地 HTTP 端口
    --device-port 7913    等手机连进来的 TCP 端口
    --bind 0.0.0.0        device 监听地址

手机端：设置里选「反连模式」，地址填 PC 的 IP:7913
       （Android 模拟器里 PC 的地址固定是 10.0.2.2）

三条通道：
    命令   HTTP  →  device（按 id 分发，支持并发在途）
    事件   device →  hub → WebSocket /v1/events
    心跳   hub   →  device，每 10s 一次，30s 无回应判定离线
"""

from __future__ import annotations

import argparse
import base64
import collections
import json
import os
import queue
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ws
from logging_setup import setup, add_level_arg

log = setup("mae.hub")

ROUTES = {
    "/v1/ping": "ping",
    "/v1/device": "device",
    "/v1/capabilities": "capabilities",
    "/v1/hierarchy": "hierarchy",
    "/v1/find": "find",
    "/v1/findall": "findall",
    "/v1/wait": "wait",
    "/v1/waitstable": "waitstable",
    "/v1/scroll": "scroll",
    "/v1/click": "click",
    "/v1/longclick": "longclick",
    "/v1/swipe": "swipe",
    "/v1/gesture": "gesture",
    "/v1/drag": "drag",
    "/v1/pinch": "pinch",
    "/v1/input": "input",
    "/v1/global": "global",
    "/v1/app/current": "app.current",
    "/v1/app/start": "app.start",
    "/v1/shell": "shell",
    "/v1/cancel": "cancel",
    "/v1/ops": "ops",
    "/v1/screenshot": "screenshot",
}

HEARTBEAT_INTERVAL = 10.0
HEARTBEAT_TIMEOUT = 30.0

# 反连通道的防护上限（复查报告 S4）：握手单行最大字节数、同时握手的连接数。
# 注意：这个上限**只用于握手**。认证后的响应里可能有一整张截图的 base64
# （几百 KB ~ 数 MB）或几千个节点的 JSON，用 64 KB 去卡会把正常响应掐断
# ——0.4.2 就踩过这个坑（二次复核报告 R1），所以响应侧单独给一个大上限。
MAX_LINE_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_HANDSHAKES = 16

# 引擎侧单个操作最长 300s（MAX_OP_TIMEOUT_MS），hub 不能比它先超时，
# 否则调用方收到 DEVICE_ERROR 时引擎还在跑、worker 被占着（二次复核 R6）。
ENGINE_MAX_TIMEOUT_S = 300.0
SLOW_COMMANDS = ("wait", "waitstable", "scroll", "shell")
SLOW_TIMEOUT_S = 60.0
FAST_TIMEOUT_S = 25.0


def call_timeout(cmd: str, payload: dict) -> float:
    """按调用方给的 timeoutMs 推算 hub 侧等待时间，再夹到引擎上限之上。

    * 带了 `timeoutMs`：用它 + 5s 余量（网络往返与序列化开销）；
    * 没带：慢命令 60s、其余 25s，和以前一致；
    * 上限：引擎最大 300s + 10s，避免调用方拿到"引擎还在跑"的假超时。
    """
    wanted = 0.0
    raw = payload.get("timeoutMs") if isinstance(payload, dict) else None
    try:
        wanted = float(raw) / 1000.0
    except (TypeError, ValueError):
        wanted = 0.0
    base = wanted + 5.0 if wanted > 0 else (
        SLOW_TIMEOUT_S if cmd in SLOW_COMMANDS else FAST_TIMEOUT_S)
    return min(max(base, FAST_TIMEOUT_S), ENGINE_MAX_TIMEOUT_S + 10.0)


class EventHub:
    """事件环形缓冲 + 订阅广播。"""

    def __init__(self, capacity: int = 200):
        self.buffer: collections.deque = collections.deque(maxlen=capacity)
        self.subscribers: list[queue.Queue] = []
        self.lock = threading.Lock()

    def publish(self, event: dict, device: dict) -> None:
        item = {"event": event, "device": device}
        with self.lock:
            self.buffer.append(item)
            targets = list(self.subscribers)
        for q in targets:
            try:
                q.put_nowait(item)
            except queue.Full:
                pass  # 订阅者太慢，丢新事件而不是阻塞采集

    def recent(self, limit: int = 50) -> list[dict]:
        with self.lock:
            return list(self.buffer)[-limit:]

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=500)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)


EVENTS = EventHub()


class Link:
    """一条到手机的 JSON-lines 连接：支持并发在途请求、事件上行、心跳。"""

    def __init__(self, sock: socket.socket, addr):
        self.sock = sock
        self.addr = addr
        self.buf = b""
        self.send_lock = threading.Lock()
        self.pending: dict[str, dict] = {}
        self.pending_lock = threading.Lock()
        self.seq = 0
        self.seq_lock = threading.Lock()
        self.device = {}
        self.key = ""
        self.closed = False
        self.last_pong = time.time()
        self.reader: threading.Thread | None = None
        #: 同设备串行化：界面类操作互相打断，只能一个做完再做下一个
        self.write_lock = threading.Lock()

    # ---------- 收 ----------

    def _readline(self, timeout: float, max_bytes: int | None = None) -> str:
        """读一行。`max_bytes` 不传时按握手上限（`MAX_LINE_BYTES`）算。

        用 `None` 而不是直接写 `MAX_LINE_BYTES` 作默认值，是为了让上限在调用时
        才取模块常量——测试里把它临时调小才能真的生效。
        """
        if max_bytes is None:
            max_bytes = MAX_LINE_BYTES
        deadline = time.time() + timeout
        while b"\n" not in self.buf:
            remain = deadline - time.time()
            if remain <= 0:
                raise TimeoutError("等待手机响应超时")
            if len(self.buf) > max_bytes:
                # 没有换行的超长行：不要一直把内存吃下去（复查报告 S4）
                raise ConnectionError(f"单行消息超过 {max_bytes} 字节")
            self.sock.settimeout(remain)
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("手机断开了连接")
            self.buf += chunk
        line, _, self.buf = self.buf.partition(b"\n")
        return line.decode("utf-8", "replace")

    def start_reader(self) -> None:
        self.reader = threading.Thread(target=self._read_loop, name="hub-reader", daemon=True)
        self.reader.start()

    def _read_loop(self) -> None:
        try:
            while not self.closed:
                # 响应侧用大上限：截图 base64 / 大节点树 / 长 shell 输出都远大于 64 KB
                line = self._readline(600.0, MAX_RESPONSE_BYTES)
                if not line.strip():
                    continue
                obj = json.loads(line)

                # 无 id 的是控制消息（心跳 / 事件）
                if "id" not in obj:
                    self._on_control(obj)
                    continue

                with self.pending_lock:
                    slot = self.pending.pop(obj.get("id"), None)
                if slot is not None:
                    slot["result"] = obj
                    slot["event"].set()
        except Exception as e:
            if not self.closed:
                log.warning("读线程退出：%s", e)
        finally:
            self._fail_pending("连接已断开")
            self.closed = True

    def _on_control(self, obj: dict) -> None:
        kind = obj.get("type")
        if kind == "pong":
            self.last_pong = time.time()
        elif kind == "event":
            ev = obj.get("event", {})
            log.debug("收到事件：%s", ev.get("type"))
            # 事件一律补注设备身份，下游不用自己猜是哪个设备来的
            EVENTS.publish(ev, {
                "install_id": self.device.get("install_id", ""),
                "model": self.device.get("model", ""),
            })
        else:
            log.debug("未识别的控制消息：%s", kind)

    def _fail_pending(self, reason: str) -> None:
        with self.pending_lock:
            slots = list(self.pending.values())
            self.pending.clear()
        for slot in slots:
            slot["error"] = reason
            slot["event"].set()

    # ---------- 发 ----------

    def send(self, obj: dict) -> None:
        with self.send_lock:
            self.sock.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def call(self, cmd: str, payload: dict | None = None, timeout: float = 25.0) -> dict:
        if self.closed:
            raise ConnectionError("设备未连接")

        with self.seq_lock:
            self.seq += 1
            rid = str(self.seq)

        slot = {"event": threading.Event(), "result": None, "error": None}
        with self.pending_lock:
            self.pending[rid] = slot

        try:
            self.send({"id": rid, "cmd": cmd, "payload": payload or {}})
        except Exception:
            with self.pending_lock:
                self.pending.pop(rid, None)
            raise

        if not slot["event"].wait(timeout):
            with self.pending_lock:
                self.pending.pop(rid, None)
            raise TimeoutError(f"等待手机响应超时（{timeout}s）")

        if slot.get("error"):
            raise ConnectionError(slot["error"])
        return slot["result"]

    def start_heartbeat(self) -> None:
        def loop() -> None:
            while not self.closed:
                time.sleep(HEARTBEAT_INTERVAL)
                if self.closed:
                    return
                idle = time.time() - self.last_pong
                if idle > HEARTBEAT_TIMEOUT:
                    log.warning("心跳超时（%.0fs），断开 %s", idle, self.addr)
                    self.close()
                    return
                try:
                    self.send({"type": "ping", "ts": int(time.time() * 1000)})
                except Exception:
                    self.close()
                    return

        threading.Thread(target=loop, name="hub-heartbeat", daemon=True).start()

    def close(self) -> None:
        self.closed = True
        self._fail_pending("连接已关闭")
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------- 设备注册表
#
# 键的选择（REQ-023）：优先 install_id，老版本引擎没有时退化为连接地址。
# 地址是「PC 怎么连过来」，install_id 是「它是谁」；后者才能跨重连保持稳定。

#: 会改变界面状态、必须串行的命令
WRITE_COMMANDS = {
    "click", "longclick", "input", "swipe", "gesture", "drag", "pinch",
    "scroll", "global", "app.start",
}

DEVICES: dict[str, Link] = {}
REGISTRY_LOCK = threading.Lock()

#: 别名 → install_id。反连模式下 hub 看不到 ADB 地址，靠别名把「用户眼里的
#: 那台设备」和 install_id 对上（自动绑定见 设计-多机管理.md §3.2）
ALIASES: dict[str, str] = {}
STATE_PATH = os.environ.get("A11Y_STATE") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "devices.json")


def load_state() -> None:
    try:
        with open(STATE_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return
    with REGISTRY_LOCK:
        ALIASES.clear()
        ALIASES.update(data.get("aliases") or {})
        if ALIASES:
            log.info("已载入 %d 条设备别名", len(ALIASES))


def save_state() -> None:
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        with REGISTRY_LOCK:
            payload = {"aliases": dict(ALIASES)}
        with open(STATE_PATH, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
    except OSError as exc:
        log.warning("保存设备别名失败：%s", exc)


def bind_alias(alias: str, device: str) -> dict:
    """把一个人读的别名（通常是 `127.0.0.1:5557` 这类 ADB 地址）绑到设备上。"""
    link, error = resolve(device, use_alias=False)
    if error is not None:
        return error
    with REGISTRY_LOCK:
        ALIASES[alias] = link.key
    save_state()
    log.info("别名 %s → %s", alias, link.key)
    return {"ok": True, "alias": alias, "key": link.key}


def _device_key(link: Link) -> str:
    install_id = (link.device or {}).get("install_id") or ""
    if install_id:
        return install_id
    # 老引擎：只能拿地址兜底，并在日志里说清楚
    return f"addr:{link.addr[0]}:{link.addr[1]}"


def register(link: Link) -> Link | None:
    """登记设备；同键的旧连接会被顶掉并返回（调用方负责关闭）。"""
    link.key = _device_key(link)
    with REGISTRY_LOCK:
        previous = DEVICES.get(link.key)
        DEVICES[link.key] = link
    EVENTS.publish({"type": "device.online", "device": public_view(link)},
                   {"install_id": link.key})
    return previous


def unregister(link: Link) -> None:
    """注销设备；只有真的移除了一条注册项才发布 offline 事件。

    未认证就断开的连接也会走到这里，无条件发布会让人用伪造握手刷满事件环形缓冲
    （二次复核 R2）。
    """
    removed = False
    with REGISTRY_LOCK:
        if DEVICES.get(link.key) is link:
            del DEVICES[link.key]
            removed = True
    if not removed:
        return
    EVENTS.publish({"type": "device.offline", "device": public_view(link)},
                   {"install_id": link.key})


def snapshot() -> list[dict]:
    # 注意：public_view 自己会加锁，这里必须先把列表取出来再逐个转换，
    # 否则对同一把非重入锁嵌套加锁会直接死锁（踩过一次）
    with REGISTRY_LOCK:
        links = list(DEVICES.values())
    return [public_view(link) for link in links]


def public_view(link: Link) -> dict:
    device = dict(link.device or {})
    device["key"] = link.key
    device["addr"] = f"{link.addr[0]}:{link.addr[1]}"
    with REGISTRY_LOCK:
        aliases = [alias for alias, key in ALIASES.items() if key == link.key]
    if aliases:
        device["aliases"] = aliases
    return device


def resolve(device: str | None, use_alias: bool = True) -> tuple[Link | None, dict | None]:
    """按 device 参数选连接；返回 (link, 错误响应)。错误响应为 None 表示成功。

    规则（与 `设计-多机管理.md` §4.2 一致）：
      * 不传 device：只有一台在线就用它，多台则报歧义而不是随便挑；
      * 传了就精确匹配，匹配不到不猜。
    """
    with REGISTRY_LOCK:
        links = list(DEVICES.items())
        if device and use_alias:
            device = ALIASES.get(device, device)

    if not links:
        return None, {"ok": False, "error": "DEVICE_OFFLINE"}

    if device:
        matched = [link for key, link in links
                   if device in {key, (link.device or {}).get("install_id", ""),
                                 (link.device or {}).get("model", ""),
                                 f"{link.addr[0]}:{link.addr[1]}"}]
        if len(matched) == 1:
            return matched[0], None
        if matched:
            # 型号不是唯一标识：两台同型号设备时按顺序取第一台属于静默猜错
            # （复查报告 F6），这里明确报歧义，让调用方改用地址或 install_id
            return None, {"ok": False, "error": "DEVICE_AMBIGUOUS", "device": device,
                          "hint": "有多台设备匹配这个标识（同型号？），请改用地址或 install_id",
                          "matched": [public_view(link) for link in matched]}
        return None, {"ok": False, "error": "DEVICE_NOT_FOUND", "device": device,
                      "online": [public_view(link) for _, link in links]}

    if len(links) == 1:
        return links[0][1], None

    return None, {"ok": False, "error": "DEVICE_AMBIGUOUS",
                  "hint": "有多台设备在线，请用 device 参数指定（地址或 install_id）",
                  "online": [public_view(link) for _, link in links]}


def _guarded_device_thread(conn: socket.socket, addr, tokens: set[str],
                           handshake_slots: threading.BoundedSemaphore) -> None:
    """握手阶段限流：只有拿到槽位的连接才允许读那一行 hello。

    设备端口默认绑 0.0.0.0，未认证的对端本来可以无限开连接/发超长行把
    hub 的线程和内存吃光（复查报告 S4）。槽位在认证通过后立刻归还，
    长连接本身不再占用握手额度；名额的释放在 device_thread 里一次性完成。
    """
    device_thread(conn, addr, tokens, handshake_slots)


def device_thread(conn: socket.socket, addr, tokens: set[str],
                  handshake_slots: threading.BoundedSemaphore | None = None) -> None:
    link = Link(conn, addr)
    try:
        try:
            hello = json.loads(link._readline(10.0))
        except (TimeoutError, ConnectionError, ValueError) as exc:
            log.warning("%s 握手失败：%s", addr, exc)
            link.close()
            return
        if not isinstance(hello, dict) or hello.get("token") not in tokens:
            log.warning("%s 令牌不匹配，已拒绝", addr)
            link.send({"ok": False, "error": "UNAUTHORIZED"})
            link.close()
            return

        # 认证已通过：先交还握手名额，避免正常设备因为别人占位而连不进来
        if handshake_slots is not None:
            handshake_slots.release()
            handshake_slots = None

        link.device = hello.get("device", {})
        model = link.device.get("model", "unknown")
        install_id = link.device.get("install_id", "")
        if not install_id:
            # 老版本引擎（0.3.1 之前）不带 install_id，多机时会无法区分
            log.warning("设备未上报 install_id（引擎版本过旧？）：%s", model)
        log.info("设备已连接：%s install_id=%s (%s:%s)",
                 model, install_id or "无", addr[0], addr[1])

        previous = register(link)
        if previous is not None and previous is not link:
            # 同一台设备重连：顶掉旧连接，避免两路命令打到同一台机器上
            log.warning("设备 %s 重复接入，已断开旧连接", link.key)
            previous.close()

        link.start_reader()
        link.start_heartbeat()
        link.reader.join()
    except Exception as e:
        log.warning("设备连接异常：%s", e)
    finally:
        link.close()
        unregister(link)
        log.info("设备已断开：%s:%s", addr[0], addr[1])
        if handshake_slots is not None:
            handshake_slots.release()


def start_device_server(bind: str, port: int, tokens: set[str]) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((bind, port))
    srv.listen(8)
    log.info("等待手机反连：%s:%s", bind, port)
    # 同时处于「未认证握手」状态的连接上限；正常设备一般只有 1~3 台
    slots = threading.BoundedSemaphore(MAX_HANDSHAKES)
    while True:
        conn, addr = srv.accept()
        if not slots.acquire(blocking=False):
            log.warning("%s 握手连接数已达上限 %d，直接拒绝", addr, MAX_HANDSHAKES)
            try:
                conn.close()
            except OSError:
                pass
            continue
        threading.Thread(target=_guarded_device_thread,
                         args=(conn, addr, tokens, slots), daemon=True).start()


def make_handler(tokens: set[str]):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            log.debug("HTTP %s", fmt % args)

        def _reply(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict) -> None:
            self._reply(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8")

        # ---------- WebSocket ----------

        def _serve_events_ws(self) -> None:
            key = self.headers.get("Sec-WebSocket-Key")
            if not key:
                self._json(400, {"ok": False, "error": "NOT_A_WEBSOCKET"})
                return

            self.wfile.write(ws.handshake_response(key))
            self.wfile.flush()
            self.close_connection = True

            q = EVENTS.subscribe()
            log.info("事件订阅者加入：%s（当前 %d）", self.client_address[0], len(EVENTS.subscribers))
            try:
                # 先补发最近事件，避免订阅者错过
                for item in EVENTS.recent(20):
                    self.wfile.write(ws.encode_frame(
                        json.dumps(item, ensure_ascii=False).encode("utf-8")))
                self.wfile.flush()

                while True:
                    try:
                        item = q.get(timeout=20)
                        self.wfile.write(ws.encode_frame(
                            json.dumps(item, ensure_ascii=False).encode("utf-8")))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(ws.encode_frame(b"", opcode=ws.OP_PING))
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                EVENTS.unsubscribe(q)
                log.info("事件订阅者离开：%s", self.client_address[0])

        # ---------- 路由 ----------

        def _handle(self, method: str) -> None:
            if self.headers.get("X-Auth-Token") not in tokens:
                self._json(401, {"ok": False, "error": "UNAUTHORIZED"})
                return

            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/v1/events":
                self._serve_events_ws()
                return

            if path == "/v1/events/recent":
                query = urllib.parse.parse_qs(parsed.query)
                limit = int((query.get("limit") or ["50"])[0])
                self._json(200, {"ok": True, "events": EVENTS.recent(limit)})
                return

            if path == "/v1/devices":
                self._json(200, {"ok": True, "devices": snapshot()})
                return

            if path == "/v1/devices/bind":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    data = json.loads(raw.decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    self._json(400, {"ok": False, "error": "BAD_JSON"})
                    return
                alias = data.get("alias")
                target = data.get("device")
                if not alias or not target:
                    self._json(400, {"ok": False, "error": "BAD_ARGS",
                                     "hint": '{"alias":"127.0.0.1:5557","device":"<install_id 或型号>"}'})
                    return
                result = bind_alias(alias, target)
                self._json(200 if result.get("ok") else 400, result)
                return

            cmd = ROUTES.get(path)
            if cmd is None:
                self._json(404, {"ok": False, "error": "NO_ROUTE", "uri": path})
                return

            payload = {}
            if method == "POST":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if raw.strip():
                    try:
                        payload = json.loads(raw.decode("utf-8"))
                    except json.JSONDecodeError:
                        self._json(400, {"ok": False, "error": "BAD_JSON"})
                        return

            # device 既可以从 query 传，也可以放在 body 里；透传给引擎没有意义
            query = urllib.parse.parse_qs(parsed.query)
            device = (query.get("device") or [None])[0]
            device = payload.pop("device", device)

            link, error = resolve(device)
            if error is not None:
                status = 503 if error.get("error") == "DEVICE_OFFLINE" else 400
                self._json(status, error)
                return

            try:
                timeout = call_timeout(cmd, payload)
                if cmd in WRITE_COMMANDS:
                    # 同一台设备上的界面操作必须排队，否则两个点击会互相打断
                    with link.write_lock:
                        result = link.call(cmd, payload, timeout=timeout)
                else:
                    result = link.call(cmd, payload, timeout=timeout)
            except Exception as e:
                self._json(503, {"ok": False, "error": f"DEVICE_ERROR: {e}"})
                return

            if cmd == "screenshot":
                # raw 格式是 JSON，png 走二进制
                if result.get("format") == "raw":
                    self._json(200 if result.get("ok") else 500, result)
                    return
                if not result.get("ok") or not result.get("base64"):
                    self._json(500, result)
                    return
                self._reply(200, base64.b64decode(result["base64"]), "image/png")
                return

            self._json(200, result)

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description="A11y Driver 反连 hub")
    # 多台设备的令牌各不相同，所以允许多次传；HTTP 侧也接受其中任意一个
    ap.add_argument("--token", required=True, action="append", dest="tokens",
                    help="手机界面上显示的令牌；多台设备令牌不同时重复传多次")
    ap.add_argument("--http-port", type=int, default=7912, help="PC 本地 HTTP 端口")
    ap.add_argument("--device-port", type=int, default=7913, help="等手机连进来的端口")
    ap.add_argument("--bind", default="0.0.0.0", help="device 监听地址")
    add_level_arg(ap)
    args = ap.parse_args()
    setup("mae.hub", args.log_level)
    load_state()

    threading.Thread(
        target=start_device_server,
        args=(args.bind, args.device_port, set(args.tokens)),
        daemon=True,
    ).start()

    httpd = ThreadingHTTPServer(("127.0.0.1", args.http_port), make_handler(set(args.tokens)))
    log.info("HTTP 接口已就绪：http://127.0.0.1:%s", args.http_port)
    log.info("事件推送：ws://127.0.0.1:%s/v1/events", args.http_port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("退出")
        httpd.shutdown()


if __name__ == "__main__":
    main()

