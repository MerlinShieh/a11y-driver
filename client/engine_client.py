"""手机端执行引擎的 Python 客户端（纯标准库，无第三方依赖）。"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# 超时规则只允许有一个出处（见 server/timeout_policy.py 的模块注释）。
# 客户端与 CLI/MCP 用的是同一个模型：给了 timeoutMs 就按它算，否则用构造时的默认值。
# 这里把 server/ 挂进路径只为复用它——本仓库整体分发，client 不单独发布。
_SERVER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server")
if os.path.isdir(_SERVER_DIR) and _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

from timeout_policy import timeout_for  # noqa: E402


class EngineError(RuntimeError):
    pass


def transport_timeout(cmd: str, payload: dict | None, default: float) -> float:
    """算出这次请求该等多久。

    引擎的 `timeoutMs` 说的是「引擎愿意跑多久」，传输层必须比它更耐心，
    否则客户端先超时、引擎还在跑，调用方拿到的却是失败（0.4.6 复查发现的
    `wait_for(timeout=20)` 在 15.1s 被掐断就是这么来的）。
    """
    if isinstance(payload, dict) and "timeoutMs" in payload:
        return timeout_for(cmd, payload)
    return default


class EngineClient:
    def __init__(self, host: str, port: int = 7912, token: str = "", timeout: float = 15.0,
                 device: str | None = None):
        self.base = f"http://{host}:{port}"
        self.token = token
        self.timeout = timeout
        #: 多机寻址：别名（如 127.0.0.1:5557）或 install_id；None 表示"唯一在线那台"
        self.device = device

    def for_device(self, device: str | None) -> "EngineClient":
        """同一台 hub 上换一个设备，避免每台都重新拼一遍 host/token。"""
        return EngineClient(self.base.split("//")[1].rsplit(":", 1)[0],
                            int(self.base.rsplit(":", 1)[1]), self.token, self.timeout, device)

    # ---------- 底层 ----------

    def _request(self, path: str, method: str = "GET", payload: dict | None = None,
                 timeout: float | None = None) -> bytes:
        body = dict(payload) if payload else {}
        if self.device:
            body["device"] = self.device

        data = None
        headers = {"X-Auth-Token": self.token}
        if body:
            if method == "GET":
                # 引擎对 GET 只读 query，body 会被忽略，所以这里必须走 query
                path = path + ("&" if "?" in path else "?") + urllib.parse.urlencode(body)
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"

        # 调用方没显式给超时，就按 timeoutMs 推算；只带 device 这类元数据时不算数
        waited = timeout
        if waited is None:
            waited = transport_timeout(path.rsplit("/", 1)[-1], payload, self.timeout)

        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=waited) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            raise EngineError(f"HTTP {e.code}: {body}") from e
        except urllib.error.URLError as e:
            raise EngineError(f"连接失败 {self.base}: {e.reason}") from e

    def _json(self, path: str, method: str = "GET", payload: dict | None = None,
              timeout: float | None = None) -> dict:
        return json.loads(self._request(path, method, payload, timeout).decode("utf-8"))

    # ---------- 查询 ----------

    def ping(self) -> dict:
        return self._json("/v1/ping")

    def capabilities(self) -> dict:
        return self._json("/v1/capabilities")

    def wait_ready(self, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                info = self.ping()
                if info.get("accessibility"):
                    return
            except EngineError:
                pass
            time.sleep(0.3)
        raise EngineError("引擎未就绪（检查无障碍服务是否开启）")

    def hierarchy(self) -> dict:
        return self._json("/v1/hierarchy")

    def find(self, selector: dict, timeout: float = 0) -> dict | None:
        r = self._json("/v1/find", "POST", {"selector": selector, "timeoutMs": int(timeout * 1000)})
        return r.get("node") if r.get("ok") else None

    def find_all(self, selector: dict, timeout: float = 0, limit: int = 200) -> list[dict]:
        r = self._json("/v1/findall", "POST", {
            "selector": selector, "timeoutMs": int(timeout * 1000), "limit": limit})
        return r.get("nodes", []) if r.get("ok") else []

    def count(self, selector: dict) -> int:
        return len(self.find_all(selector, 0))

    def exists(self, selector: dict) -> bool:
        return self.find(selector, 0) is not None

    def current_app(self) -> str:
        return self._json("/v1/app/current").get("package", "")

    # ---------- 等待 ----------

    def wait_for(self, selector: dict, timeout: float = 10.0) -> dict:
        r = self._json("/v1/wait", "POST",
                       {"selector": selector, "state": "appear", "timeoutMs": int(timeout * 1000)})
        if not r.get("ok"):
            raise EngineError(f"等待出现超时: {selector}")
        return self.find(selector, 0) or {}

    def wait_gone(self, selector: dict, timeout: float = 10.0) -> bool:
        r = self._json("/v1/wait", "POST",
                       {"selector": selector, "state": "gone", "timeoutMs": int(timeout * 1000)})
        return bool(r.get("ok"))

    def wait_stable(self, timeout: float = 5.0, quiet: float = 0.3) -> bool:
        r = self._json("/v1/waitstable", "POST",
                       {"timeoutMs": int(timeout * 1000), "quietMs": int(quiet * 1000)})
        return bool(r.get("ok"))

    # ---------- 动作 ----------

    def click(self, selector: dict | None = None, x: int | None = None, y: int | None = None,
              timeout: float = 3.0, retries: int = 0, retry_interval: float = 0.3,
              op_id: str | None = None) -> bool:
        payload: dict = {"timeoutMs": int(timeout * 1000)}
        if selector:
            payload["selector"] = selector
        if x is not None and y is not None:
            payload["x"], payload["y"] = x, y
        if retries:
            payload["retries"] = retries
            payload["retryIntervalMs"] = int(retry_interval * 1000)
        if op_id:
            payload["opId"] = op_id
        return bool(self._json("/v1/click", "POST", payload).get("ok"))

    def click_detail(self, selector: dict | None = None, x: int | None = None,
                     y: int | None = None, timeout: float = 3.0, retries: int = 0,
                     op_id: str | None = None) -> dict:
        """返回完整结果（含 error / attempts / elapsedMs）"""
        payload: dict = {"timeoutMs": int(timeout * 1000)}
        if selector:
            payload["selector"] = selector
        if x is not None and y is not None:
            payload["x"], payload["y"] = x, y
        if retries:
            payload["retries"] = retries
        if op_id:
            payload["opId"] = op_id
        return self._json("/v1/click", "POST", payload)

    def long_click(self, selector: dict, timeout: float = 3.0, retries: int = 0,
                   op_id: str | None = None) -> bool:
        payload = {"selector": selector, "timeoutMs": int(timeout * 1000)}
        if retries:
            payload["retries"] = retries
        if op_id:
            payload["opId"] = op_id
        return bool(self._json("/v1/longclick", "POST", payload).get("ok"))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> bool:
        return bool(self._json("/v1/swipe", "POST",
                               {"x1": x1, "y1": y1, "x2": x2, "y2": y2,
                                "durationMs": duration_ms}).get("ok"))

    # ---------- 手势（多指 / 拖拽 / 缩放） ----------

    def gesture(self, strokes: list[dict], timeout: float = 20.0) -> dict:
        """多指多段手势。

        strokes: [{"points": [[x, y], ...], "startDelayMs": 0, "durationMs": 300}, ...]
        startDelayMs 相同的多条 stroke 会同时按下。
        """
        return self._json("/v1/gesture", "POST", {"strokes": strokes}, timeout=timeout)

    def drag(self, from_xy: tuple, to_xy: tuple, hold: float = 0.5,
             duration: float = 0.4) -> bool:
        """先按住 hold 秒，再拖到目标"""
        return bool(self._json("/v1/drag", "POST", {
            "from": list(from_xy), "to": list(to_xy),
            "holdMs": int(hold * 1000), "durationMs": int(duration * 1000)}).get("ok"))

    def pinch(self, center: tuple, from_radius: int = 200, to_radius: int = 600,
              duration: float = 0.4) -> bool:
        """双指缩放；to_radius > from_radius 为放大"""
        return bool(self._json("/v1/pinch", "POST", {
            "center": list(center), "fromRadius": from_radius,
            "toRadius": to_radius, "durationMs": int(duration * 1000)}).get("ok"))

    def scroll_into_view(self, selector: dict, down: bool = True,                         max_swipes: int = 8, timeout: float = 2.0,
                         op_id: str | None = None) -> dict | None:
        payload = {"selector": selector, "down": down, "maxSwipes": max_swipes,
                   "timeoutMs": int(timeout * 1000)}
        if op_id:
            payload["opId"] = op_id
        r = self._json("/v1/scroll", "POST", payload, timeout=40)
        return r.get("node") if r.get("ok") else None

    def input(self, selector: dict, text: str, timeout: float = 3.0, retries: int = 0,
              op_id: str | None = None) -> bool:
        payload = {"selector": selector, "text": text, "timeoutMs": int(timeout * 1000)}
        if retries:
            payload["retries"] = retries
        if op_id:
            payload["opId"] = op_id
        return bool(self._json("/v1/input", "POST", payload).get("ok"))

    # ---------- 取消 ----------

    def cancel(self, op_id: str | None = None, all_ops: bool = False) -> int:
        """取消指定操作或全部，返回被取消的数量"""
        payload = {"all": True} if all_ops else {"opId": op_id or ""}
        return int(self._json("/v1/cancel", "POST", payload).get("cancelled", 0))

    def running_ops(self) -> list[str]:
        return self._json("/v1/ops").get("running", [])

    # ---------- 事件 ----------

    def events_recent(self, limit: int = 50) -> list[dict]:
        """拉取最近事件（用于补齐订阅前发生的事）"""
        return self._json(f"/v1/events/recent?limit={limit}").get("events", [])

    def event_stream(self, timeout: float = 30.0):
        """返回一个可迭代的 WebSocket 事件流（需自行 connect 或 with 使用）"""
        from event_stream import EventStream
        host = self.base.replace("http://", "").split(":")[0]
        port = int(self.base.rsplit(":", 1)[1])
        return EventStream(host, port, self.token, timeout=timeout)

    def global_action(self, action: str) -> bool:
        return bool(self._json("/v1/global", "POST", {"action": action}).get("ok"))

    def app_start(self, package: str) -> bool:
        return bool(self._json("/v1/app/start", "POST", {"package": package}).get("ok"))

    def screenshot(self, path: str, selector: dict | None = None, padding: int = 0) -> str:
        """截图。传 selector 则裁剪该节点；不传为整屏。"""
        if selector:
            data = self._request("/v1/screenshot", "POST",
                                 {"selector": selector, "padding": padding})
        else:
            data = self._request("/v1/screenshot")
        with open(path, "wb") as f:
            f.write(data)
        return path

    def screenshot_raw(self, selector: dict | None = None,
                       padding: int = 0) -> tuple[int, int, bytes]:
        """原始 RGBA 像素：返回 (宽, 高, 字节)。用于像素级对比，不依赖图像库。"""
        import base64 as _b64

        payload = {"format": "raw"}
        if selector:
            payload["selector"] = selector
            payload["padding"] = padding
        r = self._json("/v1/screenshot", "POST", payload, timeout=40)
        if not r.get("ok"):
            raise EngineError(f"截图失败: {r.get('error')}")
        return int(r["width"]), int(r["height"]), _b64.b64decode(r["base64"])

    # ---------- shell（设备侧，需 Shizuku/root） ----------

    def shell(self, cmd: str, timeout: float = 30.0) -> dict:
        return self._json("/v1/shell", "POST", {"cmd": cmd, "timeoutMs": int(timeout * 1000)})


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 4:
        print("用法: python engine_client.py <host> <port> <token>")
        raise SystemExit(1)
    c = EngineClient(sys.argv[1], int(sys.argv[2]), sys.argv[3])
    print(json.dumps(c.ping(), ensure_ascii=False, indent=2))
