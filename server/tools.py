#!/usr/bin/env python3
"""工具注册表：MCP、CLI、Python 客户端共用的唯一事实来源（REQ-024）。

一条工具记录 = 名字 + 描述 + 入参 schema + 风险标注 + 对应的底层 REST 端点。
新增能力只写这一处，三个入口同时具备，不会出现「MCP 有、CLI 没有」。

约束由 `tests/test_tools.py` 校验：
  * 名字唯一、前缀 `android_`；
  * `input_schema` 必须是 object；
  * `annotations` 必须至少声明 readOnlyHint 或 destructiveHint；
  * 每条工具映射的路径都必须存在于 `docs/openapi.yaml`——
    这样「文档与实现不一致」会直接让 CI 红，而不是靠人记得。
"""

from __future__ import annotations

import os
import re

# ---------------------------------------------------------------- schema 片段


def _obj(properties: dict, required: list[str] | None = None, description: str = "") -> dict:
    schema: dict = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    if description:
        schema["description"] = description
    return schema


def strp(desc: str) -> dict:
    return {"type": "string", "description": desc}


def intp(desc: str, default: int | None = None) -> dict:
    prop: dict = {"type": "integer", "description": desc}
    if default is not None:
        prop["default"] = default
    return prop


def boolp(desc: str) -> dict:
    return {"type": "boolean", "description": desc}


#: 选择器：与 `Selector.kt` 的常用字段保持一致，冷门字段可用 `--selector '<json>'` 直传
SELECTOR = _obj(
    {
        "text": strp("精确文本"),
        "textContains": strp("文本包含"),
        "textMatches": strp("文本正则"),
        "textStartsWith": strp("文本前缀"),
        "desc": strp("精确 contentDescription"),
        "descContains": strp("描述包含"),
        "id": strp("viewIdResourceName"),
        "className": strp("完整类名（精确匹配，正则请用 classNameMatches）"),
        "classNameMatches": strp("类名正则"),
        "clickable": boolp("是否可点击"),
        "enabled": boolp("是否启用"),
        "scrollable": boolp("是否可滚动"),
        "index": intp("同组内第几个（从 0 开始）"),
    },
    description="节点选择器，字段取「与」关系",
)

#: 设备寻址：多机场景传地址（如 127.0.0.1:5557），单机可省略
DEVICE = strp("目标设备地址；只有一台在线时可省略")

COMMON = {"device": DEVICE, "opId": strp("操作 id，可用 android_cancel 中断")}


class Tool:
    """一条工具定义。字段刻意保持扁平，方便直接序列化成 MCP 的 tools/list。"""

    def __init__(self, name, description, method, path, schema, annotations,
                 *, no_a11y=False, build=None):
        self.name = name
        self.description = description
        self.method = method
        self.path = path
        self.input_schema = schema
        self.annotations = annotations
        #: True 表示不依赖无障碍，装机阶段也能用
        self.no_a11y = no_a11y
        #: 用户参数 → 引擎 body 的映射；None 表示同名直传
        self.build = build

    def payload_for(self, arguments: dict) -> dict:
        """把工具层参数翻译成引擎真正读取的字段。

        为什么要这层：工具的参数名是给人/给模型的（`fromX`、`startGap`、
        `command`），引擎和 orchestrator 认的是各自的既有契约（`from` 数组、
        `fromRadius`、`cmd`）。两边曾经各写一套，结果是「文档/工具说有，实际
        静默不生效」。映射只写在这一个地方，并由
        `tests/test_tool_contract.py` 对着引擎源码逐字段校验。
        """
        args = {key: value for key, value in (arguments or {}).items()
                if key not in LOCAL_ONLY}
        if self.build is None:
            return args
        return self.build(args)

    def __repr__(self) -> str:  # 便于调试
        return f"<Tool {self.name} {self.method} {self.path}>"


READ = {"readOnlyHint": True, "idempotentHint": True}
WRITE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False}


def _with_common(extra: dict | None = None, required: list[str] | None = None) -> dict:
    props = dict(COMMON)
    props.update(extra or {})
    return _obj(props, required)


#: 传输层字段：由 orchestrator / hub 消费，不透传给设备
TRANSPORT = ("device", "opId")

#: 只在本机生效的字段（MCP 的 inline 由分发层落盘/内联处理，引擎不认识）
LOCAL_ONLY = ("inline",)


def _carry(args: dict) -> dict:
    """只保留传输层字段，用于拼装最终 body。"""
    return {key: args[key] for key in TRANSPORT if key in args}


def _drag_body(args: dict) -> dict:
    body = {
        "from": [args["fromX"], args["fromY"]],
        "to": [args["toX"], args["toY"]],
        "holdMs": args.get("holdMs", 500),
        "durationMs": args.get("durationMs", 400),
    }
    body.update(_carry(args))
    return body


def _pinch_body(args: dict) -> dict:
    body = {
        "center": [args["centerX"], args["centerY"]],
        "fromRadius": args["startGap"],
        "toRadius": args["endGap"],
        "durationMs": args.get("durationMs", 400),
    }
    body.update(_carry(args))
    return body


def _shell_body(args: dict) -> dict:
    body = {"cmd": args["command"], "timeoutMs": args.get("timeoutMs", 30000)}
    # 不传就不写：让服务端用自己的默认值，
    # 避免客户端与服务端各写一份默认上限又漂移
    # R17：两个上限都要转发——引擎按 maxChars 截、走 ADB 时编排器按 maxBytes 截，
    # 只发 maxChars 的话经编排器转发会被静默丢掉。
    if args.get("maxChars") is not None:
        body["maxChars"] = args["maxChars"]
    if args.get("maxBytes") is not None:
        body["maxBytes"] = args["maxBytes"]
    body.update(_carry(args))
    return body


TOOLS: list[Tool] = [
    # ---------------- 观测 ----------------
    Tool("android_ping", "引擎存活与无障碍状态", "GET", "/v1/ping",
         _with_common(), {"readOnlyHint": True}, no_a11y=True),
    Tool("android_device", "设备身份（install_id / 型号 / 系统版本）", "GET", "/v1/device",
         _with_common(), {"readOnlyHint": True}, no_a11y=True),
    Tool("android_capabilities", "能力清单（是否支持截图 / shell）", "GET", "/v1/capabilities",
         _with_common(), {"readOnlyHint": True}, no_a11y=True),
    Tool("android_dump_hierarchy", "导出当前界面节点树（超限时 data.truncated 为 true）", "GET", "/v1/hierarchy",
         _with_common({"maxDepth": intp("最大深度，0 表示不限制（默认 64）", 64),
                       "maxNodes": intp("最多导出多少个节点，0 表示不限制（默认 4000）", 4000),
                       "includeInvisible": boolp("是否包含不可见节点")}), READ),
    Tool("android_app_current", "当前前台应用", "GET", "/v1/app/current",
         _with_common(), READ),
    Tool("android_screenshot", "整屏或区域截图", "POST", "/v1/screenshot",
         _with_common({"selector": SELECTOR,
                       "padding": intp("在节点边界外扩的像素", 0),
                       "format": strp("png 或 raw"),
                       "timeoutMs": intp("等待节点出现的超时", 3000),
                       "inline": boolp("MCP 专用：是否内联返回图像（不改动发给引擎的请求）")}), READ),
    Tool("android_list_ops", "在途操作列表", "GET", "/v1/ops",
         _with_common(), {"readOnlyHint": True}, no_a11y=True),

    # ---------------- 查询 ----------------
    Tool("android_find", "查找单个节点", "POST", "/v1/find",
         _with_common({"selector": SELECTOR, "timeoutMs": intp("等待超时", 0)}, ["selector"]), READ),
    Tool("android_find_all", "批量查找节点", "POST", "/v1/findall",
         _with_common({"selector": SELECTOR, "limit": intp("上限", 200)}, ["selector"]), READ),
    Tool("android_wait_for", "等待节点出现/消失", "POST", "/v1/wait",
         _with_common({"selector": SELECTOR,
                       "state": strp("appear 或 gone"),
                       "timeoutMs": intp("超时", 10000)}, ["selector"]), READ),
    Tool("android_wait_stable", "等待界面静止", "POST", "/v1/waitstable",
         _with_common({"timeoutMs": intp("超时", 10000)}), READ),

    # ---------------- 交互 ----------------
    Tool("android_click", "按选择器点击控件", "POST", "/v1/click",
         _with_common({"selector": SELECTOR, "timeoutMs": intp("等待超时", 0)}, ["selector"]), WRITE),
    Tool("android_long_click", "按选择器长按控件", "POST", "/v1/longclick",
         _with_common({"selector": SELECTOR, "timeoutMs": intp("等待超时", 0)}, ["selector"]), WRITE),
    Tool("android_set_text", "向输入框写入文本（覆盖原内容）", "POST", "/v1/input",
         _with_common({"selector": SELECTOR, "text": strp("要写入的文本")},
                      ["selector", "text"]), WRITE),
    Tool("android_swipe", "坐标滑动", "POST", "/v1/swipe",
         _with_common({"x1": intp("起点 x"), "y1": intp("起点 y"),
                       "x2": intp("终点 x"), "y2": intp("终点 y"),
                       "durationMs": intp("时长", 300)}, ["x1", "y1", "x2", "y2"]), WRITE),
    Tool("android_scroll_to", "滚动直到目标节点可见", "POST", "/v1/scroll",
         _with_common({"selector": SELECTOR,
                       "maxSwipes": intp("最多滑动次数", 10),
                       "timeoutMs": intp("超时", 15000)}, ["selector"]), WRITE),
    Tool("android_gesture", "多指 / 多段手势", "POST", "/v1/gesture",
         _with_common({"strokes": {"type": "array", "items": {"type": "object"},
                                   "description": "每条笔画是一串点"}}, ["strokes"]), WRITE),
    Tool("android_drag", "按住拖拽", "POST", "/v1/drag",
         _with_common({"fromX": intp("起点 x"), "fromY": intp("起点 y"),
                       "toX": intp("终点 x"), "toY": intp("终点 y"),
                       "holdMs": intp("按住时长", 500),
                       "durationMs": intp("拖动时长", 400)},
                      ["fromX", "fromY", "toX", "toY"]), WRITE,
         build=_drag_body),
    Tool("android_pinch", "双指缩放（地图/图片）", "POST", "/v1/pinch",
         _with_common({"centerX": intp("中心 x"), "centerY": intp("中心 y"),
                       "startGap": intp("起始两指间距"), "endGap": intp("结束两指间距"),
                       "durationMs": intp("时长", 400)},
                      ["centerX", "centerY", "startGap", "endGap"]), WRITE,
         build=_pinch_body),
    Tool("android_global_action", "全局动作（back / home / recents / notifications）", "POST", "/v1/global",
         _with_common({"action": strp("动作名")}, ["action"]), WRITE),
    Tool("android_app_start", "拉起应用", "POST", "/v1/app/start",
         _with_common({"package": strp("包名")}, ["package"]),
         {"readOnlyHint": False, "openWorldHint": True}),
    Tool("android_cancel", "取消在途操作", "POST", "/v1/cancel",
         _with_common({"all": boolp("取消全部")}), {"destructiveHint": True}, no_a11y=True),

    # ---------------- 需额外权限，默认不暴露 ----------------
    Tool("android_shell", "设备侧 shell（需 Shizuku 或 root）", "POST", "/v1/shell",
         _with_common({"command": strp("要执行的命令"),
                       "timeoutMs": intp("超时", 30000),
                       "maxChars": intp("最多保留多少字符（默认 65536，上限 4194304）"),
                       "maxBytes": intp("最多保留多少字节（走 ADB 时生效；默认 65536，上限 4194304）")},
                      ["command"]),
         {"destructiveHint": True, "openWorldHint": True}, no_a11y=True,
         build=_shell_body),
]

#: MCP 里默认不注册的工具（需要显式开关）
GATED = {"android_shell"}

_BY_NAME = {tool.name: tool for tool in TOOLS}


def get(name: str) -> Tool | None:
    return _BY_NAME.get(name)


def names() -> list[str]:
    return [tool.name for tool in TOOLS]


def by_name() -> dict[str, Tool]:
    return dict(_BY_NAME)


# ---------------------------------------------------------------- 参数名转换

_KEBAB = re.compile(r"-([a-z])")


def kebab(name: str) -> str:
    """camelCase → kebab-case：`maxDepth` → `max-depth`。"""
    return re.sub(r"(?<!^)(?=[A-Z])", "-", name).lower()


def camel(flag: str) -> str:
    """kebab-case → camelCase：`max-depth` → `maxDepth`。"""
    return _KEBAB.sub(lambda m: m.group(1).upper(), flag)


def openapi_paths(yaml_path: str) -> set[str]:
    """从 openapi.yaml 里抽出全部路径。

    不引入 PyYAML：本项目 PC 侧坚持零第三方依赖，而 openapi 的路径行格式
    是稳定的（两个空格缩进 + `/` 开头 + 冒号），正则足够。
    """
    paths: set[str] = set()
    if not os.path.isfile(yaml_path):
        return paths
    with open(yaml_path, encoding="utf-8") as handle:
        for line in handle:
            match = re.match(r"^  (/\S+):\s*$", line)
            if match:
                paths.add(match.group(1))
    return paths
