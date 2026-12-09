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

```bash
python server/mcp_stdio.py --token <令牌> --url http://127.0.0.1:7912
```

| 参数 | 说明 |
|---|---|
| `--token` | 设备令牌（也可用环境变量 `A11Y_TOKEN`） |
| `--url` | 引擎或 hub 地址，默认 `http://127.0.0.1:7912` |
| `--allow-shell` | 额外注册 `android_shell`（默认不暴露；底层需 Shizuku/root） |
| `--log-level` | 日志级别，默认 `WARNING`；**日志只走 stderr**，不污染协议流 |

> stdio 模式下它是"被客户端拉起的子进程"，不要手动在终端里运行等输入——
> 手工验证请用第 5 节的管道方式。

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
| `ENGINE_UNREACHABLE` | 引擎没跑 / 地址不对 / 令牌不对 |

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
