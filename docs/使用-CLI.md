# 使用：命令行（CLI）

> 适用版本：0.4.0 起
> 关联：[`设计-CLI.md`](./设计-CLI.md)（为什么这样设计）、[`接口文档.md`](./接口文档.md)（底层端点）
> 本文只讲**怎么用**，设计取舍不在这里重复。

---

## 1. 前置：先让引擎跑起来

1. 手机上打开 A11y Driver → ① 开启无障碍服务（按提示过系统弹窗）
2. ② 启动执行引擎（按钮会变成「停止执行引擎」）
3. 记下界面上的**令牌**（16 位十六进制）

两条连接方式，任选：

| 方式 | 适合 | 地址 |
|---|---|---|
| 服务端模式 | 同一局域网 / 模拟器 | 手机 IP:7912，或 `adb forward tcp:7912 tcp:7912` 后用 `127.0.0.1:7912` |
| 反连模式 | NAT、模拟器（推荐） | PC 上先跑 `python server/hub.py --token <令牌>`，然后脚本访问 `127.0.0.1:7912` |

反连模式不用关心手机 IP，PC 侧永远是 `127.0.0.1:7912`。

---

## 2. 两条环境变量，省掉每次敲参数

```bash
# Windows PowerShell
$env:A11Y_URL   = "http://127.0.0.1:7912"
$env:A11Y_TOKEN = "<令牌>"

# Linux / macOS
export A11Y_URL=http://127.0.0.1:7912
export A11Y_TOKEN=<令牌>
```

也可以每次显式传：`--url ... --token ...`。**不要把令牌写进脚本或提交到仓库。**

> **地址填哪个？** 手机界面上把监听地址切成「仅本机」时，局域网 IP 就连不上了，需要先 `adb forward tcp:7912 tcp:7912`，然后用 `http://127.0.0.1:7912`（令牌不变）。默认「全部网络」时直连手机 IP 即可，但明文 HTTP 意味着同网段可以嗅探令牌与截图，见 [README 安全提示](../README.md#安全提示)。

---

## 3. 五个子命令

### `list` — 看有哪些工具

```bash
python server/a11y_cli.py list
```

```
android_ping            只读  引擎存活与无障碍状态
android_click           写   按选择器点击控件
...
```

数据直接来自 `server/tools.py`，不是手写帮助。所以列出来的就是**实际能调的**。

### `help` — 看某个工具要什么参数

```bash
python server/a11y_cli.py help android_click
```

```
android_click — 按选择器点击控件
  映射：POST /v1/click
  风险：{'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': False}
  参数：
    --device                     string   目标设备地址；只有一台在线时可省略
    --selector                   object   节点选择器，字段取「与」关系（必填）
      嵌套可用：--selector-text, --selector-text-contains, --selector-id, ...
    --timeout-ms                 integer  等待超时
```

### `call` — 调一个工具

```bash
# 按文本点击
python server/a11y_cli.py call android_click --selector-text 登录

# 等待某个节点出现，最多等 5 秒
python server/a11y_cli.py call android_wait_for --selector-text 首页 --state appear --timeout-ms 5000

# 往输入框写内容（会覆盖原内容）
python server/a11y_cli.py call android_set_text --selector-id com.example:id/search --text 天气

# 截图存文件（二进制响应会自动落盘）
python server/a11y_cli.py call android_screenshot --save shot.png

# 拿到原始 JSON，方便 jq / 断言
python server/a11y_cli.py call android_find_all --selector-clickable=true --json
```

### `devices` — 看当前设备

```bash
python server/a11y_cli.py devices
```

多机注册表（`/v1/devices`）尚未实现前，会退回单机的 `/v1/device` 并给出提示。

### `raw` — 逃生口

```bash
python server/a11y_cli.py raw GET /v1/hierarchy
python server/a11y_cli.py raw POST /v1/global --action back
```

不校验 schema，直接打到 REST 端点。**只用于调试**：它绕过了工具层的约束，正式流程请用 `call`。

---

## 4. 参数规则（照这个写就不会错）

| 想传的 | 命令行写法 |
|---|---|
| `text` | `--text 登录` |
| `timeoutMs` | `--timeout-ms 5000`（驼峰自动转中划线） |
| `selector.text` | `--selector-text 登录`（嵌套对象按层级拼） |
| `selector.textContains` | `--selector-text-contains 登录` |
| 布尔 `inline=true` | `--inline`（可省略取值）或 `--inline=false` |
| 整个对象直传 | `--selector '{"text":"登录"}'` |
| JSON 输出 | `--json`（可写在命令任意位置） |
| 保存二进制 | `--save 路径`（截图类端点） |

写错参数名不会静默忽略，会直接报出可用参数列表：

```
参数错误：未知参数 --nope；可用：--device, --op-id, --selector, --timeout-ms
```

---

## 5. 退出码（脚本与 CI 用这个判断）

| 退出码 | 含义 |
|---|---|
| `0` | 成功 |
| `1` | 执行失败（引擎返回 `ok:false`，例如 `NOT_FOUND`） |
| `2` | 参数错误（拼错、缺必填、类型不对） |
| `3` | 连不上引擎（地址/令牌/网络问题） |

```powershell
python server/a11y_cli.py call android_find --selector-text 设置
if ($LASTEXITCODE -ne 0) { Write-Host "控件没找到，退出码 $LASTEXITCODE" }
```

---

## 6. 常见错误码与处置

| 错误码 | 含义 | 怎么办 |
|---|---|---|
| `ACCESSIBILITY_NOT_READY` | 无障碍没绑定 | 去手机界面点 ①；重启后 MIUI 可能关了总开关 |
| `NOT_FOUND` | 选择器没命中 | `android_dump_hierarchy` 看实际文本；或加 `--selector-text-contains` 放宽 |
| `UNAUTHORIZED` | 令牌不对 | 核对界面上的令牌 |
| `SCROLL_TIMEOUT` | 滚动到底也没找到 | 加大 `--max-swipes`，或先 `android_wait_stable` |
| `TIMEOUT` | 等待超时 | 加大 `--timeout-ms` |

连不上时先测最轻的：

```bash
python server/a11y_cli.py call android_ping
```

返回 `{"ok": true, "accessibility": true}` 说明链路通、无障碍也正常。

---

## 7. 多台设备

hub 同时挂着多台设备时，所有 UI 类命令都可以用 `--device` 指定目标：

```bash
# 看有哪些设备（含别名）
python server/a11y_cli.py devices

# 指定设备
python server/a11y_cli.py call android_click --selector-text 设置 --device 127.0.0.1:5557
```

`--device` 的取值（精确匹配）：

- **别名**，例如 `127.0.0.1:5557`（反连模式下先用 `/v1/devices/bind` 绑一次，之后一直有效）
- `install_id`（32 位十六进制，最稳）
- 设备型号（同型号多台时会命中第一台，不推荐）

不传 `--device` 时：只有一台在线就走它；多台在线会明确报错而不是随便挑：

```
{"ok": false, "error": "DEVICE_AMBIGUOUS", "online": [两台设备的完整信息]}
```

第一次用反连模式接两台设备时，通常先绑一次别名：

```bash
curl -X POST http://127.0.0.1:7912/v1/devices/bind \
     -H "X-Auth-Token: <令牌>" -H "Content-Type: application/json" \
     -d '{"alias":"127.0.0.1:5557","device":"<install_id 或型号>"}'
```

多机并发跑用例用现成入口：

```bash
python cases/multi_smoke.py <令牌> 127.0.0.1:5555 127.0.0.1:5557
```

产出 `reports/matrix-<时间>.html`：行=用例、列=设备、格子=通过率与耗时。

---

## 8. 与 MCP 的关系

CLI 与 MCP 用**同一份工具定义**（`server/tools.py`），所以：

- 用 CLI 跑通的命令，改写成 MCP 的 `tools/call` 一定也是通的；
- 新增能力只改 `tools.py` 一处，两边同时生效；
- 反过来，MCP 侧出问题时，可以先用 CLI 调同一个工具，快速判断是**引擎的问题**还是**协议层的问题**。

这条对应关系是刻意设计的，见 [`设计-CLI.md`](./设计-CLI.md) §4。
