# 设计：MCP 接口（REQ-016）

> 状态：**规划中**，尚未实现
> 最后更新：2026-12-09
> 关联：`需求与计划.md` REQ-016、`接口文档.md`（现有 REST 契约）、`设计-多机管理.md`（REQ-015）

---

## 1. 背景与定位

现有三层已经能干活：手机端无障碍引擎（HTTP/反连）、`hub.py` 多路复用、`orchestrator.py` 双通道编排。缺的是**给 AI 工具链**的入口。

MCP（Model Context Protocol）不是第二套实现，而是**门面（facade）**：

```
   AI 客户端（Claude / IDE / 自研 agent）
        │  MCP：stdio 或 Streamable HTTP
        ▼
   server/mcp/          ← 本文档，只做协议适配：入参校验、错误映射、大对象降级
        │  内部 HTTP（复用现有客户端代码）
        ▼
   orchestrator :7920  /  hub :7912  →  手机引擎
```

**硬约束**（来自工程规范与既有实现）：
- PC 侧**纯标准库**，`tests/` 用 `unittest` 直跑，CI 不装依赖。引入官方 SDK 会带来 `pydantic` / `starlette` / `uvicorn` / `httpx` 等 20+ 传递依赖，与底线冲突。
- 必须支持 stdio（本地 IDE 场景）与 HTTP（远程/多客户端场景）。
- 截图是 MB 级对象，不能默认灌进模型上下文。

---

## 2. 规范选型：dual-era，现代优先

> 事实来源：[MCP 2026-07-28 Key Changes](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/docs/specification/2026-07-28/changelog.mdx)（已核对原文）

**当前稳定版是 `2026-07-28`，它把协议改成了无状态**，这与网上大量教程（面向 `2025-06-18`）差异极大：

| 维度 | ≤2025-11-25（legacy） | 2026-07-28（modern） |
|---|---|---|
| 握手 | `initialize` + `notifications/initialized` | **删除**；每请求自带版本与能力 |
| 版本/能力载体 | 握手结果 + `MCP-Protocol-Version` header | 请求体 `_meta`：`io.modelcontextprotocol/protocolVersion`、`clientCapabilities`、`clientInfo` |
| 会话 | `Mcp-Session-Id` | **删除**；需要跨调用状态就用显式句柄当普通参数传 |
| 能力探测 | 无 | `server/discover`（**服务端 MUST 实现**） |
| 长连接推送 | HTTP GET 流 + `resources/subscribe` | `subscriptions/listen`（单条长活 POST 响应流） |
| 结果信封 | 无 | `resultType` **必填**（`complete` / `input_required`） |
| 列表缓存 | 无 | `ttlMs` + `cacheScope` **必填** |
| HTTP header | `MCP-Protocol-Version` | 另加 `Mcp-Method`、`Mcp-Name` 必填，且**必须与 body 一致** |
| 已弃用 | — | Roots / Sampling / Logging / HTTP+SSE 传输 |

**结论：现代为一等公民，legacy 做最小垫片。**

- 只做 modern：现存客户端大多还在 legacy，会被判死（legacy 客户端没有向新版回退的机制）。
- 只做 legacy：立项即背弃用债，且 `ping` / `logging` / `roots` 已在弃用清单。
- dual-era 是官方明确支持的形态：**带现代 `_meta` 的请求走无状态语义；收到 `initialize` 就按协商出的 legacy 版本服务**，同一进程同一端口可并存。

### 2.1 探测与协商

```
stdio：客户端先发 server/discover
  → 正常 DiscoverResult        ⇒ modern
  → -32022 UnsupportedProtocolVersion ⇒ modern 但不支持该版本（不得回退 initialize）
  → 其他错误/超时               ⇒ legacy，客户端改用 initialize
HTTP：先发现代请求；400 且 body 是可识别的现代 JSON-RPC 错误 ⇒ 现代但版本不符；否则按 legacy 处理
```

我方作为服务端要做的：
- `server/discover` 返回 `supportedVersions: ["2026-07-28", "2025-11-25"]` + `capabilities` + `serverInfo` + `instructions` + `ttlMs` + `cacheScope`。
- 收到 `_meta` 版本不在支持列表 → `-32022`，`data.supported` 列出支持版本。HTTP 上同时 `400`。
- 收到 `initialize` → 走 legacy 分支，回自己支持的最高 legacy 版本。

---

## 3. 传输层

### 3.1 stdio

- 一行一条 JSON，`json.dumps(..., ensure_ascii=False)`；**禁止消息内出现裸换行**（截图 base64 不含换行，天然安全，但要防自定义 tool 返回值里带换行）。
- **stdout 只允许协议消息**，所有日志走 stderr（`logging` 默认就是 stderr，无需改动）。
- 单行可能很长（内联截图），读端用 `sys.stdin.buffer.readline()` 并设**单行上限**（默认 8 MB，`--max-line-bytes`），超限回 `-32600` 而不是 OOM。
- 取消：`notifications/cancelled` → 映射到现有 `/v1/cancel`（引擎侧本来就有 cancel token，正好对上）。
- 关闭：stdin EOF 即退出。

### 3.2 Streamable HTTP

**已实现**（`server/mcp_http.py`）。要点与实测：

- 单端点 `POST /mcp`；`GET` / `DELETE` 打到这里回 `405`（规范已删除 GET 流端点）。
- 响应二选一：`Accept` 含 `text/event-stream` → 该请求作用域的 SSE 流（一条 `event: message` 后结束）；否则 JSON。
- 强制校验（表驱动，`verify_headers()`）：
  - `MCP-Protocol-Version` 必填且与 `_meta` 一致；
  - `Mcp-Method` 必填且等于 body 的 `method`；
  - `Mcp-Name` 在 `tools/call` / `resources/read` / `prompts/get` 必填且等于 `params.name`；
  - 不一致 → `400` + `-32020`。
- `Origin` 校验：缺省放行（非浏览器），有则必须是 `localhost` / `127.0.0.1`（或 `--allow-origin` 白名单），否则 `403`。
- 鉴权：`Authorization: Bearer <MCP 令牌>`；与设备令牌分离（`--token` vs `--device-token`）。
- 错误码 → HTTP 状态：参数/版本/header 类 `400`，方法不存在 `404`，内部错误 `500`。
- 不做 SSE 断点续传（规范已删 `Last-Event-ID`）、不做会话（`Mcp-Session-Id` 已删）。

- 单端点 `POST /mcp`，`Accept` 必须同时含 `application/json` 与 `text/event-stream`。
- 响应二选一：短操作直接 `application/json`；**长操作（`android_run_flow`、`android_scroll_to`）改用 `text/event-stream`**，先推 `notifications/progress`（受 `_meta.progressToken` 控制），最后一条是 response 并结束流。
- 通知（notification）请求回 `202 Accepted` 无 body。
- 强制校验（写死成一张表驱动，见 §3.3）：
  - `Origin` 白名单，非法 → `403`（防 DNS rebinding）；
  - `Mcp-Method` 必须等于 body 的 `method`；
  - `Mcp-Name` 在 `tools/call` / `resources/read` / `prompts/get` 必填且等于 `params.name` / `params.uri`；
  - `MCP-Protocol-Version` 必须等于 `_meta` 里的版本；
  - 不一致 → `400` + `-32020 HeaderMismatch`。
- 默认只绑 `127.0.0.1`；`--bind 0.0.0.0` 必须显式指定，且此时**强制要求令牌**。
- 不做 SSE 断点续传（规范已删 `Last-Event-ID`）：流断了由客户端用新 id 重发。

### 3.3 强制项清单（实现时逐条打勾）

| # | 要求 | 违反后果 |
|---|---|---|
| 1 | `server/discover` 必实现 | 现代客户端无法探测 |
| 2 | 所有 result 带 `resultType` | 客户端解析失败 |
| 3 | 列表类结果带 `ttlMs` + `cacheScope` | 违反 MUST |
| 4 | `tools/list` 顺序确定 | 破坏 prompt cache 命中率（SHOULD） |
| 5 | header ↔ body 一致性 | `-32020` |
| 6 | 未声明能力却被调用 → `-32601` | 客户端误判 |
| 7 | 工具执行失败用 `isError: true`，不用协议 error | 模型无法自我纠正 |
| 8 | `inputSchema` 不得为 null（无参用 `{"type":"object","additionalProperties":false}`） | 客户端校验失败 |
| 9 | stdio stdout 纯净 | 客户端解析崩溃 |
| 10 | `Origin` 校验 | 安全缺陷 |

---

## 4. 工具清单（26 个，前缀 `android_`）

命名与粒度**对齐生态主流做法**（细粒度 + 统一前缀，见 §7）。全部工具带 `device` 可选参数（多机场景，缺省取唯一在线设备；多台在线且未指定 → `isError` 并列出候选，见 `设计-多机管理.md`）。

### 4.1 观测类（`readOnlyHint: true`）

| 工具 | 映射 | 说明 |
|---|---|---|
| `android_ping` | `GET /v1/ping` | 存活 + 版本 + 当前设备 |
| `android_capabilities` | `GET /v1/capabilities` | 能力清单（含是否有 shell / 截图） |
| `android_dump_hierarchy` | `GET /v1/hierarchy` | 节点树；`max_depth`、`include_invisible` 压缩体积 |
| `android_find` | `POST /v1/find` | 单个节点 |
| `android_find_all` | `POST /v1/findall` | 批量节点 |
| `android_wait_for` | `POST /v1/wait` | 出现/消失 |
| `android_wait_stable` | `POST /v1/waitstable` | 界面静止 |
| `android_screenshot` | `GET /v1/screenshot` | 整屏/区域；见 §5 |
| `android_screenshot_node` | `GET /v1/screenshot`（selector） | 控件级截图 |
| `android_app_current` | `GET /v1/app/current` | 前台包名/Activity |
| `android_list_devices` | 新增 `GET /v1/devices` | REQ-015 |
| `android_events_since` | `GET /v1/events/recent` | 最近事件（通知/toast/窗口变化） |
| `android_list_ops` | `GET /v1/ops` | 在途操作（排查卡死） |

### 4.2 交互类（默认 `destructiveHint: true` 或缺省即最坏假设）

| 工具 | 映射 | annotations 要点 |
|---|---|---|
| `android_click` | `POST /v1/click` | `idempotentHint: false` |
| `android_long_click` | `POST /v1/longclick` | — |
| `android_set_text` | `POST /v1/input` | `destructiveHint: true`（会覆盖已有内容） |
| `android_swipe` | `POST /v1/swipe` | `idempotentHint: false` |
| `android_scroll_to` | `POST /v1/scroll` | 会滚动界面 |
| `android_gesture` | `POST /v1/gesture` | 多指/多段 |
| `android_drag` | `POST /v1/drag` | — |
| `android_pinch` | `POST /v1/pinch` | — |
| `android_global_action` | `POST /v1/global` | back/home/recents/notifications |
| `android_app_start` | `POST /v1/app/start` | `openWorldHint: true` |
| `android_app_stop` | `POST /v1/app/stop`（新增） | `destructiveHint: true` |

### 4.3 编排类

| 工具 | 说明 |
|---|---|
| `android_run_flow` | **一次调用跑多步**（`steps[]`，每步是工具名 + 参数），终结 N 次往返；返回每步结果摘要，可带 `stop_on_error`；长任务用 SSE 推进度 |
| `android_cancel` | 取消在途操作（`POST /v1/cancel`） |
| `android_shell` | 设备侧 shell，**默认不注册**；需 `--allow-shell` 且底层有 Shizuku/root 才出现在 `tools/list` |

**为什么不做「一个万能 `android_execute`」**：模型对每个工具的参数 schema 有强依赖，细粒度 schema 能显著降低错参率；同时 `annotations` 只能按工具声明，粒度太粗就无法区分只读与破坏性操作。逃生口交给 `android_run_flow`。

`android_run_flow` 用 **显式 flow 句柄**承载状态（`flow_id` 由服务端铸造，后续 `android_list_ops` / `android_cancel` 用它），不依赖连接身份——这正是 2026-07-28 删除会话后的官方建议做法。

---

## 5. 大对象策略（截图）

MB 级 base64 灌进上下文会直接毁掉可用性。三档降级，默认最省：

| 模式 | 触发 | 返回 |
|---|---|---|
| 落盘 + 链接（**默认**） | 不传 `inline` | `content`: 一条 `text`（宽高、文件路径、字节数）+ 一条 `resource_link`（`file://` URI） |
| 内联 | `inline: true` | `content`: `image`（base64）+ 摘要；**超过 `--max-inline-bytes`（默认 2 MB）则改为落盘并 `isError: true`**，文案给出降级原因与建议参数 |
| 裁剪/缩放 | `region` / `max_width` / `format: png\|raw` | 先压到预算内再编码 |

- 不传 `filename` 时自动落到 `reports/shots/mcp-<时间戳>-<uuid>.png`（该目录已 gitignore）。
- `isError: true` 的执行错误里必须**说人话**："截图 3.4 MB 超过 2 MB 上限，已保存到 …，或传 `region` / `max_width` 缩小"。
- 参考了 playwright-mcp 的成熟约定（给文件名就落盘、不给才回内容），见 §7。

---

## 6. 错误映射

引擎已有结构化错误码（`NOT_FOUND` / `ACTION_FAILED` / `CANCELLED` / `TIMEOUT` / `SCROLL_TIMEOUT` / `BAD_ARGS` / `NODE_NOT_FOUND` / `SCREENSHOT_FAILED`）。映射规则：

| 情况 | MCP 层表现 |
|---|---|
| 引擎返回业务错误（找不到节点、点击失败、超时） | `result` + `isError: true`，`content[0]` 是 `text`，`structuredContent` 带 `{code, message, detail}` |
| 工具名不存在、参数不合法（schema 校验失败） | JSON-RPC `error`，`-32602` / `-32601` |
| 未声明的能力被调用 | `-32601` |
| 设备离线、多机歧义 | `isError: true`，`code: DEVICE_OFFLINE` / `DEVICE_AMBIGUOUS` |
| 内部异常 | JSON-RPC `error`，`-32603` |

有 `outputSchema` 的工具必须同时返回 `structuredContent` **和**一条等价的 `TextContent`（向后兼容要求）。

---

## 7. 与同类项目的对比（吸收了什么）

| 项目 | 值得吸收的点 | 我们的取舍 |
|---|---|---|
| [mobile-next/mobile-mcp](https://github.com/mobile-next/mobile-mcp) | 细粒度 + 统一前缀（`mobile_*`）；`mobile_batch_commands` 把多次往返压成一次；截图可选 clip | 采纳：前缀 `android_*` + `android_run_flow` + `region` 裁剪 |
| [microsoft/playwright-mcp](https://github.com/microsoft/playwright-mcp) | 「给 `filename` 就落盘、不给才回内容」；`--image-responses allow\|omit\|only`；快照有 `depth` 截断 | 采纳落盘默认 + `max_depth`；`--image-responses` 简化为 `inline` 参数（少一个全局开关） |
| [ghost-in-the-droid/android-agent](https://github.com/ghost-in-the-droid/android-agent) | 66 个工具按「看/触/应用/理解/设备/批处理/诊断」分类；`run_flow` 把确定性流程移到服务端，0 次 LLM 调用 | 采纳分类思路（本文件 §4 的三组即按此划分）；流程配方留到 M6（用例体系 `cases/` 已有基础） |

**我们额外有的**：多设备寻址（`device` 参数）、事件流工具（`android_events_since`，同类项目基本没有）、取消与在途操作查询（`android_cancel` / `android_list_ops`）。

---

## 8. 安全设计

| 项 | 默认 | 说明 |
|---|---|---|
| 监听地址 | `127.0.0.1` | 与既有 `hub` 一致；`0.0.0.0` 需显式加 `--bind` |
| 令牌 | HTTP 传输必填（复用引擎令牌） | `Authorization: Bearer <token>`；**不做 OAuth**（见下） |
| `Origin` 校验 | 开启 | 白名单 + 拒绝 `Origin` 缺失的非本地请求 |
| `android_shell` | 不注册 | 需 `--allow-shell`；未带 Shizuku/root 时返回 `isError` 说明原因 |
| 审计日志 | 每次 `tools/call` 一行 | `模块=mae.mcp`，记录工具名、`device`、耗时、结果码；**不记文本内容与截图** |
| 破坏性工具 | `destructiveHint: true` | 让客户端有机会弹确认 |

**不做 OAuth 2.1 的理由**：规范的授权体系面向「多用户、第三方授权服务器」的远程服务；本项目是**单用户、本机、单租户**的工具，静态令牌 + 回环绑定是等价防护。这是一处**有意的规范偏差**，必须写进 README 与本文档，避免使用者误以为可以公网暴露。
另外 `sampling` / `roots` / `logging` 三个能力**故意不实现**（规范已弃用，新实现不应采纳）。

---

## 9. 代码结构与测试

```
server/
    tools.py        # ★ 工具注册表的唯一来源（schema + annotations + REST 映射）
                    #   MCP / CLI / 客户端共用，见 设计-CLI.md
    rest_call.py    # HTTP 传输唯一出口（fetch / request / call_tool），MCP 与 CLI 共用
    mcp_protocol.py # 消息信封、错误码、_meta 校验、discover 结果
    mcp_dispatch.py # 方法分发 + 工具层桥接 + 二进制落盘策略
    mcp_stdio.py    # stdio 传输与入口（python server/mcp_stdio.py）
    a11y_cli.py     # CLI 驱动（list / help / call / devices / raw）
tests/
    test_tools.py   # 注册表自身：唯一性、schema、路径存在于 openapi.yaml、annotations
    test_cli.py     # 参数解析、退出码、--json
    test_mcp.py     # 协议：_meta 校验、版本协商、resultType、错误映射、stdio 分帧
```

> 采用**平铺**而非 `server/mcp/` 子包：与既有的 `hub.py` / `orchestrator.py` 保持同构，
> 避免子包内的相对导入把 `sys.path` 搞复杂（现有脚本都是"直接运行"的形态）。
> HTTP 传输待实现时另开 `mcp_http.py`。

**测试策略**：运行时零依赖，**CI 里另起一个 job 用官方 `mcp` SDK 当客户端做合规回归**（`pip install mcp` 只存在于 CI 的 dev extra，不进发布物）。这是「手写协议」路线唯一的兜底手段——否则规范一改，我们自己测不出偏差。

单测必须覆盖（对应规范第 6 条）：
1. 现代请求缺 `_meta` → `-32602`；
2. 版本不支持 → `-32022` 且 `data.supported` 完整；
3. `Mcp-Method` 与 body 不一致 → `-32020`；
4. legacy `initialize` → 协商出 `2025-11-25`，之后请求可正常服务；
5. 工具执行错误 → `isError: true`（不是协议 error）；
6. 截图超限 → 落盘 + `isError: true` + 可读文案；
7. 超大单行 stdio → `-32600` 且进程不崩；
8. `tools/list` 两次调用顺序一致。

---

## 10. 分阶段

| 阶段 | 交付 | 验收 |
|---|---|---|
| M5.4 | `protocol.py` + `dispatch.py` + stdio 传输 + 观测类工具（13 个） | 官方 SDK 客户端能 `server/discover` → `tools/list` → `tools/call(android_dump_hierarchy)`；单测 1~4、8 绿 |
| M5.5 | HTTP 传输（含 SSE 进度）+ 交互类工具 + `android_run_flow` + 截图降级 | 单测 5~7 绿；CI 合规回归 job 绿；README 给出 Claude Desktop / IDE 配置示例 |
| M5.6 | `android_shell`（门禁）、审计日志打磨、`--image-responses` 等开关 | 冒烟脚本跑通一条完整用例 |

---

## 11. 已定结论（2026-12-09）

原先的四个未决问题已拍板，实现按此执行：

| 问题 | 结论 | 理由 |
|---|---|---|
| legacy 垫片做到什么程度 | **只做 `tools`**，`resources` / `prompts` 暂不声明也不实现 | 目前没有真实资源可暴露；声明了却调不通比不声明更糟。将来有截图库/报告文件再补，属纯增量 |
| `android_run_flow` 的步骤表达 | **内嵌工具名 + 参数**，不引入 DSL | 靠 `inputSchema` 约束结构，报错能定位到"第 N 步的某字段"；自创语法会显著提高模型的幻觉率 |
| MCP 层令牌 | **独立**（`--token`，默认随机生成并打印），不复用手机令牌 | 复用在多设备场景下根本不成立（每台设备令牌不同）；独立后泄露面也更小 |
| CI 合规回归的 SDK 版本 | **`mcp>=2,<3`**，且该 job 先设 `continue-on-error`，稳定一段时间后转强制 | 官方 SDK 大版本有断裂史（1.x `FastMCP` → 2.x `MCPServer`）；不钉会随机红，钉太死拿不到修复 |

补充：工具清单与 schema **不再手写**，改为由 `server/tools.py` 统一提供，CLI 与 MCP 共用，见 [`设计-CLI.md`](./设计-CLI.md)。
