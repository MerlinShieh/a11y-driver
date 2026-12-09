# 设计：CLI 与工具层（REQ-024）

> 状态：**规划中**（MCP 工具层先行，CLI 与 MCP 共用同一份注册表）
> 最后更新：2026-12-09
> 关联：`设计-MCP.md`（协议适配）、`接口文档.md`（底层 REST）、`需求与计划.md` REQ-016 / REQ-024

---

## 1. 为什么要 CLI

MCP 协议本身不复杂，难的是**它把"一次操作"包装成了协议协商、能力声明、版本匹配、结果信封**这一整套。如果把这套复杂度铺到每个使用场景上，人会很难用得顺手：

- 想验证"点一下这个按钮有没有效"，却要写 MCP 客户端；
- 排查问题时，日志里只有 `tools/call` 的入参与结果，看不到中间那层；
- CI 想跑一条冒烟，得额外装 MCP 客户端。

所以拆成两层：

```
        ┌──────────── 工具层（纯数据 + 纯函数）─────────────┐
        │  tools.py：名字、描述、参数 schema、annotations、 │
        │            「映射到哪个 REST 端点 / 引擎命令」     │
        └───────┬──────────────┬──────────────┬────────────┘
                │              │              │
            MCP 适配        CLI 驱动       Python 客户端
        （协议/传输/信封）  （参数解析/输出）  （runner / cases）
```

**工具层是唯一事实来源**：新增一个能力只写一遍，三个入口同时具备；不存在"MCP 有、CLI 没有"这种漂移。

---

## 2. CLI 形态

命令名直接沿用 `android_*`（与 MCP 工具同名，不需要第二套记忆）：

```bash
# 列出全部工具（含一行摘要）——数据来自注册表，不是手写帮助
python server/a11y_cli.py list

# 看某个工具的参数（由 schema 渲染，不会与实现脱节）
python server/a11y_cli.py help android_click

# 调用
python server/a11y_cli.py call android_click --selector-text 登录 --device 127.0.0.1:5557

# 万能逃生口（调试时用，不参与 MCP）
python server/a11y_cli.py raw GET /v1/hierarchy

# 设备列表
python server/a11y_cli.py devices
```

> 入口就是 `server/a11y_cli.py`，与 `server/hub.py`、`server/orchestrator.py` 同级，
> 不额外做包安装，也不依赖第三方库。

约定：

| 项 | 规则 |
|---|---|
| 参数名 | schema 里的 `text` / `timeoutMs` → `--text` / `--timeout-ms`（自动 camelCase → kebab-case） |
| 嵌套对象 | `selector.text` → `--selector-text`，与参数名同规则；也可 `--selector '{"text":"登录"}'` 直传 JSON |
| 输出 | 默认人类可读；`--json` 输出原始 JSON，**可写在命令任意位置** |
| 退出码 | `0` 成功；`1` 执行失败（`isError`）；`2` 参数错误；`3` 连不上引擎 |
| 令牌 | 环境变量 `A11Y_TOKEN`，或 `--token`；不写进命令行历史则由 `--token-stdin` 读入 |
| 地址 | `A11Y_DEVICE` 环境变量或 `--device`，与多机管理的地址一致 |

---

## 3. 工具注册表（tools.py）

```python
TOOLS = [
    Tool(
        name="android_click",
        description="按选择器点击控件",
        input_schema={"type": "object", "properties": {...}, "required": ["selector"]},
        annotations={"destructiveHint": True, "idempotentHint": False},
        target=Route("POST", "/v1/click"),     # 映射到底层 REST
        envelope=Envelope.MUTATION,            # 结果如何包装成 MCP 的 result
    ),
    ...
]
```

约束（每条都能用单测钉住）：

1. `name` 全项目唯一，前缀 `android_`，`[A-Za-z0-9_-]`，≤64 字符；
2. `input_schema` 不为 `None`，且是 object；
3. 每个工具都写 `annotations`，至少给出 `readOnlyHint` 或 `destructiveHint`（缺省等于"最坏假设"，写清楚才能让客户端提示风险）；
4. `target` 只能是 `接口文档.md` 里存在的路径——**由单测读取 `openapi.yaml` 的路径集合来校验**，这样"文档与实现不一致"会直接让 CI 红；
5. 有 `outputSchema` 的工具必须同时给 `structuredContent` 与等价 `TextContent`（MCP 向后兼容要求）。

第 4 条是这份设计的关键：**把"文档同步"变成可执行检查**，而不是靠人记得。

---

## 4. 三个入口的职责边界

| 入口 | 负责 | 不负责 |
|---|---|---|
| 工具层 `tools.py` | 名称、schema、annotations、REST 映射 | 传输、鉴权、输出格式 |
| CLI `a11y_cli` | 参数解析、调用、结果渲染、退出码 | 协议协商 |
| MCP `server/mcp` | JSON-RPC、版本协商、header 校验、`isError` 映射、大对象降级 | 业务语义（那在工具层） |
| 客户端 `client/` | 用例编排、断言、报告 | 重复定义工具 |

---

## 5. 与 MCP 的关系：CLI 是 MCP 的对照实现

同一份注册表带出一个免费的好处：**CLI 的每次调用，都是 MCP `tools/call` 的一次离线验证**。CI 里不需要装 MCP 客户端就能覆盖"工具 schema → REST 请求"这一段；MCP 层只需要单独测"协议信封 ↔ 工具层"的转换。

因此测试分工：

- `tests/test_tools.py`：注册表自身（唯一性、schema 合法、路径存在、annotations 齐全）；
- `tests/test_cli.py`：参数解析（camelCase → kebab、嵌套、必填缺失）、退出码、`--json` 输出；
- `tests/test_mcp_*.py`：协议层（见 `设计-MCP.md` §9）。

---

## 6. 文档同步规则（硬要求）

用户明确要求「与产品文档时刻保持同步」，落地成三条可检查的约定：

| 变更 | 必须同步 | 检查手段 |
|---|---|---|
| 新增/修改工具 | `docs/接口文档.md`、`docs/openapi.yaml`、本文件 §2 示例 | `tests/test_tools.py` 校验 target 路径存在于 `openapi.yaml` |
| 新增/修改 CLI 参数或退出码 | `docs/设计-CLI.md` §2 | 人工评审（约定：改参数必须改表格） |
| 修改用户可见行为（按钮、提示语） | `CHANGELOG.md`、相关设计文档 | 人工评审 |

**提交信息里必须写明改了哪份文档**，例如：

```
feat(cli): 新增 list/help/call 子命令 (REQ-024)
docs: 同步 设计-CLI.md §2 与 接口文档 §1.23
```

---

## 7. 分阶段

| 阶段 | 内容 | 验收 |
|---|---|---|
| C1 | `server/tools.py` 注册表（先覆盖已实现的 20 个端点）+ `tests/test_tools.py` | 注册表校验全绿；`openapi.yaml` 路径比对通过 |
| C2 | `a11y_cli`：`list` / `help` / `call` / `devices` / `raw` | 在设备上跑通点击、截图、层级 dump（当前为模拟器）；退出码符合 §2 |
| C3 | MCP 侧改为从同一注册表取工具（替代手写清单） | MCP `tools/list` 的输出与 `cli list` 完全一致（用同一份 JSON 断言） |

C3 是"不漂移"的最终保证：**两个入口的工具清单来自同一个 Python 对象**，不可能不一致。

---

## 8. 未决

1. CLI 是否内置"录制"（把一串操作导成 `cases/` 用例）？倾向：先不做，`cases/` 手写已经够用。
2. `raw` 子命令要不要在 MCP 里也暴露等价工具？倾向：不暴露，MCP 侧只给结构化工具。

