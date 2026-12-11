# 使用：MCP

> 状态：**stdio 传输已可用**；Streamable HTTP 传输未实现（见 [`设计-MCP.md`](./设计-MCP.md) §3.2）
> 适用版本：0.4.0 起
> 关联：[`设计-MCP.md`](./设计-MCP.md)（协议选型）、[`使用-CLI.md`](./使用-CLI.md)（同一批工具的另一种用法）

---

## 1. 它是什么

把本项目的工具（`server/tools.py` 里的 23 个 `android_*`）暴露给支持 MCP 的 AI 客户端。
客户端通过 stdio 与它对话，它再通过 HTTP 指挥手机上的引擎。

```
AI 客户端  ──stdio(JSON-RPC)──▶  server/mcp_stdio.py  ──HTTP──▶  手机引擎 / hub
```

---

## 2. 启动

### 2.1 stdio（本地客户端拉起）

```bash
python server/mcp_stdio.py --token <设备令牌> --url http://127.0.0.1:7912
```

### 2.2 Streamable HTTP（多客户端共享 / 远程）

```bash
python server/mcp_http.py --token <MCP访问令牌> --device-token <设备令牌> --port 8931
```

| 参数 | 说明 |
|---|---|
| `--token` | **MCP 层**的访问令牌（`Authorization: Bearer`）；与设备令牌是两件事 |
| `--device-token` | 设备 / hub 的令牌 |
| `--url` | 设备引擎或 hub 地址，默认 `http://127.0.0.1:7912` |
| `--bind` | 默认 `127.0.0.1`；对外暴露请务必设令牌 |
| `--path` | 端点路径，默认 `/mcp` |
| `--allow-shell` | 额外注册 `android_shell` |
| `--allow-origin` | 额外放行的浏览器 Origin，可重复 |

客户端就是 POST 到 `http://127.0.0.1:8931/mcp`，必须带这几个 header：

```
Authorization: Bearer <MCP访问令牌>
MCP-Protocol-Version: 2026-07-28
Mcp-Method: tools/list                  ← 必须等于 body 的 method
Mcp-Name: android_device                ← 仅 tools/call / resources/read / prompts/get
Content-Type: application/json
```

手工验证：

```bash
curl -s http://127.0.0.1:8931/mcp \
  -H "Authorization: Bearer <MCP访问令牌>" \
  -H "MCP-Protocol-Version: 2026-07-28" \
  -H "Mcp-Method: tools/call" \
  -H "Mcp-Name: android_device" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28"},"name":"android_device","arguments":{}}}'
```

响应二选一：`Accept` 里含 `text/event-stream` 就回该请求作用域的 SSE 流，否则回 JSON。

> 规范强制项：header 与 body 不一致会被拒（`400` + `-32020`）；未知方法回 `404` + `-32601`；
> 协议版本不支持回 `400` + `-32022`；通知（无 `id`）回 `202` 且无 body。

---

## 3. 接进客户端

在客户端的 MCP 配置里加一项（各客户端字段名略有差异，下面给常见写法）：

```json
{
  "mcpServers": {
    "a11y-driver": {
      "command": "python",
      "args": [
        "D:/path/to/a11y-driver/server/mcp_stdio.py",
        "--token", "<令牌>",
        "--url", "http://127.0.0.1:7912"
      ]
    }
  }
}
```

要点：

- `command` 用**绝对路径**的 python（客户端不一定继承你的 PATH）；
- 路径写成绝对路径，或保证客户端的工作目录在仓库根目录；
- 令牌不要写进会提交到仓库的配置里，可用环境变量 `A11Y_TOKEN` 代替 `--token`。

---

## 4. 已实现的方法

| 方法 | 状态 | 说明 |
|---|---|---|
| `server/discover` | ✅ | 返回支持的协议版本、能力、身份、使用提示 |
| `tools/list` | ✅ | 来自注册表，与 `a11y_cli.py list` 完全同源 |
| `tools/call` | ✅ | 参数校验 → 调引擎 → 结果映射 |
| `initialize` | ✅ | 老客户端垫片（协商到 `2025-11-25`） |
| `notifications/initialized` | ✅ | 忽略（无回包） |
| `ping` / `logging/setLevel` | ✅ | 老协议兼容，直接应答 |
| `resources/*`、`prompts/*` | ❌ | 暂不声明也不实现，见设计文档 §11 |

传输：**stdio 与 Streamable HTTP 均已实现**。
协议版本：同时支持 `2026-07-28`（无状态，`server/discover` + `_meta`）与 `2025-11-25`（`initialize` 握手）。

---

## 5. 不装客户端也能验证

一条命令把请求打进 stdio，看回包：

```bash
# 1) 写请求（一行一条）
cat > req.jsonl <<'EOF'
{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28"}}}
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28"},"name":"android_device","arguments":{}}}
EOF

# 2) 打进去
python server/mcp_stdio.py --token <令牌> < req.jsonl
```

预期：

```json
{"jsonrpc":"2.0","id":1,"result":{"resultType":"complete","supportedVersions":["2026-07-28","2025-11-25"], ...}}
{"jsonrpc":"2.0","id":2,"result":{"resultType":"complete","content":[{"type":"text","text":"{\"ok\": true, \"install_id\": \"...\" ...}"}], ...}}
```

Windows PowerShell 里构造多行 JSON 容易出错，可以直接用 CLI 验证同一个工具：

```bash
python server/a11y_cli.py call android_device --json
```

两者走的是**同一份工具定义**，CLI 通说明 MCP 那一段也通。

---

## 6. 错误怎么读

分两层，很重要：

| 类型 | 表现 | 含义 |
|---|---|---|
| 协议错误 | `error: {code, message}` | 你请求写错了：工具名不存在（`-32601`）、缺必填参数（`-32602`）、协议版本不支持（`-32022`） |
| 执行错误 | `result.isError: true` | 请求没错，是设备侧失败：找不到控件、无障碍未授权、超时。`structuredContent.code` 给出具体码 |

模型能看懂执行错误并自我纠正，所以这类**不**用协议错误——这是规范要求，也是实践里更好用的做法。

常见执行错误：

| code | 处置 |
|---|---|
| `ACCESSIBILITY_NOT_READY` | 手机上先开启无障碍 |
| `NOT_FOUND` | 先 `android_dump_hierarchy` 看实际文本 |
| `SCROLL_TIMEOUT` | 加大 `maxSwipes`，或先 `android_wait_stable` |
| `DEVICE_OFFLINE` | hub 在线但没有设备连上（与"连不上 hub"是两件事） |
| `DEVICE_AMBIGUOUS` | 多台设备同名/同型号，改用 `install_id` 或地址 |
| `HTTP_502` / `HTTP_503` | hub 或引擎侧网关错误，看 `structuredContent.message` |
| `ENGINE_UNREACHABLE` | 只有**连接层**失败（拒绝连接 / DNS / 超时）才出现 |

传输层的两个状态码（不是工具错误，客户端自己就能看到）：

| 状态码 | `error` | 含义 |
|---|---|---|
| `413` | `TOO_LARGE` | 请求体超过 8 MB；响应带 `Connection: close` |
| `408` | `TIMEOUT` | 请求体总时长超过 60 秒（慢速灌包）；响应带 `Connection: close` |
| `400` | `BAD_BODY` | 请求体读不完（长度非法 / 单次 30 秒无进展 / 对端断开）；响应带 `Connection: close` |
| `503` | `TOO_MANY_REQUESTS` | 同时处理的请求已达 32 个；直接拒绝，不排队 |

服务端会**先做拒绝判定（路径 / 令牌 / Origin）再读请求体**：未认证的请求体只按 1 MB 上限「读掉不缓存」，
大请求体不会被预先灌进内存（0.4.9 起）；被判 401 / 403 / 404 的请求照样能读到响应，
keep-alive 连接不会因为残留请求体而错位（0.4.8 起）。

---

## 7. 截图怎么回

默认**不内联**：图片落到 `reports/shots/`，返回 `text` + `resource_link`，并在
`structuredContent` 里给出路径与字节数。

要让模型直接看图，传 `inline: true`；超过 2 MB 会自动退回落盘并说明原因——
把几 MB 的 base64 灌进上下文，除了烧 token 没有别的效果。

---

## 8. 与 CLI 的分工

| 场景 | 用哪个 |
|---|---|
| 让 AI 客户端自己操作手机 | MCP |
| 人手调试 / CI 冒烟 / 排查是引擎问题还是协议问题 | CLI |

CLI 的 `list` 与 MCP 的 `tools/list` 输出同一批工具、同一份顺序，这一点由
`tests/test_tools.py` 与 `tests/test_mcp.py` 各自钉住。

> **实时日志流与文件传输只有 CLI / REST，没有 MCP 工具。** `logcat-stream`、`push`、`pull`、`stat`
> 走 PC 侧编排器（依赖 adb），其中日志流是 SSE 长连接、文件是二进制 body——都不适合塞进 MCP 的
> `tools/call`（一次请求一次 JSON 响应）。需要时用 CLI 或直接打 `http://127.0.0.1:7920/v1/...`，
> 见 [使用-CLI](./使用-CLI.md) 与 [接口文档](./接口文档.md) §2.8 ~ §2.11。
