# 变更记录

遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格；版本号遵循语义化。

## [0.4.9] - 2026-12-11

第六次复核（`docs/复查报告-2026-12-09.md` §6.8）提出的 R12–R18 与「其他小项」全部收掉。这一批问题的共同点不是写错，
而是**同一个约定在两条通道上各写了一份**：超时、限流、拒绝时机、续传校验，每一处都只对其中一条通道成立。

### 修复

- **慢命令 60 秒的承诺对编排器与 CLI/MCP 不成立（R12）**。`timeout_for()` 只认裸路由名 `shell`，编排器传的是完整路径
  `/v1/shell`、CLI/MCP 传的是工具名 `android_shell`，都匹配不上，于是全都落到快命令的 25 秒。现在 `normalize_command()`
  统一归一化（去查询串、取路径末段、去 `android_` 前缀、查工具别名），五种写法都归到同一档。
- **MCP HTTP 先读 body 再判身份（R13）**。未认证对端也能让服务端预分配 8 MB；现在先做路径 / 令牌 / Origin 判定，
  未认证的请求体只按 1 MB 上限「读掉不缓存」，并给 body 读加 60 秒总时长上限（408 `TIMEOUT`）、并发 32 个上限
  （503 `TOO_MANY_REQUESTS`，不排队）。
- **`/v1/logcat` 缺参数校验（R15）**。`lines` 传 `abc` 或 `-1` 会直接抛异常变成 500；`maxBytes` 也不夹取。
  现在非法参数回 400 `BAD_ARGS`，`lines` 夹在 `0~100000`，`maxBytes` 走 `clamp_output_limit`，输出同样按字节截断并回写
  `truncated` / `stdoutBytes` / `maxBytes`。
- **日志流没有并发上限（小项）**。每条流占一个线程并持续拉起 `adb logcat`；现在最多 4 条，满了直接 503 `LOGCAT_BUSY`，
  不排队（排队只会让调用方以为「卡住了」）。
- **`level` 用子串判断（R16）**。`level=IE` 这类多字符值会被当成合法值拼进 filterspec；现在必须单字符。
- **`/v1/shell` 两条通道的限流口径不一致（R17）**。编排器只认 `maxBytes`，而设备侧只认 `maxChars`，同一个脚本换通道效果就变。
  现在两个都接受（`maxBytes` 优先），响应也补齐设备侧已有的 `cancelled` / `droppedChars`。
- **续传不校验远端前缀（小项）**。此前只比大小：设备上躺着一个「同样大小但内容不同」的文件，续传会拼出损坏文件且静默成功。
  现在 `prefixSha256` 可选：编排器用设备侧 `head -c <offset> | sha256sum` 比对，不一致回 409 `PREFIX_MISMATCH`，
  算不出摘要回 409 `PREFIX_UNVERIFIABLE`（算不出来就当校验失败，而不是放过）；CLI `push --offset` 自动带上本地前缀摘要。
- **取消位的两层注册（Android，小项）**。`OpRegistry.begin` 用 `putIfAbsent` 后，内层先结束会把外层还在用的取消位删掉；
  改为引用计数，最后一层结束才清理。
- **未闭合的 OSC 序列会被当成正文输出（Android，小项）**。流结束时 `AnsiFilter` 把残留内容吐了出来，OSC 承载的是窗口标题、
  超链接地址，不是可见文本；现在 `flush()` 直接丢弃未闭合部分并复位状态。

### 文档

- `docs/接口文档.md`：§2.2 补 `maxChars`/`cancelled`/`droppedChars` 与 `timeoutMs` 语义修正；§2.8 补 `LOGCAT_BUSY`；
  §2.9 补 `prefixSha256` 与两个 409 错误码。
- `docs/使用-CLI.md` / `docs/使用-MCP.md`：补 `PREFIX_MISMATCH` / `PREFIX_UNVERIFIABLE` / `LOGCAT_BUSY` / `408 TIMEOUT` / `503 TOO_MANY_REQUESTS`。
- `docs/openapi.yaml`：`/v1/shell` 补两个上限参数与 `cancelled`/`droppedChars` 响应字段、`kind` 枚举。

## [0.4.8] - 2026-12-10

界面上的 shell 控制台从「能跑」补到「能用」：大输出不再把 App 撑崩，长命令能中途停止，完整内容点开再看。

### 修复

- **【崩溃级】大量输出直接把 App 撑崩**。界面执行 `seq 1 400000`（2.7 MB / 40 万行）时
  `java.lang.OutOfMemoryError`，进程崩溃后靠自恢复才回来。根因是 `readText()` 全量读进内存再整段塞进 `TextView`，
  而 Android 的 `TextView` 对超长文本本身也不堪重负。现在读流即限流：默认每条流只留 64 KB（头 30% + 尾 70%），
  边读边丢中间部分，峰值内存与输出大小无关。
- **长命令无法取消**。`/v1/shell` 此前不走 `OpRegistry`，界面执行 `sleep 60` 后既没有停止按钮，`/v1/cancel`
  也返回 `cancelled:0`。现在 shell 走 `withOp` 并在等待时分片轮询取消位，取消时 `destroy()` 进程——
  只放弃等待而不杀进程的话，占着 CPU 的命令会继续跑，用户以为停了其实没停。
- **界面「停止」按钮点了没反应**。界面路径不经过 HTTP 的 `withOp`，opId 只塞进了 `ShellOptions`，
  `OpRegistry.cancel` 找不到对应 id 直接返回 false。改由 `ProcessRunner.run` 自己注册/注销取消位，
  「只要传了 opId 就能取消」成为这条路径自身的保证。同时 `OpRegistry.begin` 改用 `putIfAbsent`，
  避免内外两层先后注册时把已置位的取消标志重置成 false。
- **动态命令（`top`、`watch`）无法正确展示**。这类命令不会自己结束，只能等超时；`top` 的 ANSI 控制码
  （光标定位、清屏、隐藏光标）混进输出后是一堆乱码。现在输出管线里加了 ANSI 过滤器（CSI / OSC / 单字符转义，
  跨 chunk 保持状态），界面看到的是纯文本；命令仍需自行加 `-n 1` 之类的参数才会退出。

### 新增

- **输出窗口三件套**：预览区固定显示前 2000 字符并提示「共 N 字符，点放大查看全文」；
  「放大」弹出可滚动的全屏对话框，带「复制全文」与「关闭」；「停止」按钮在命令运行期间亮起，
  与 HTTP `/v1/cancel` 走完全相同的取消通道。
- `/v1/shell` 新增 `maxChars` 参数（1024 ~ 4 MB，默认 64 KB），响应新增
  `truncated` / `stdoutBytes` / `stderrBytes` / `cancelled` / `droppedChars`——
  **`stdout` 只是展示文本，原始大小看 `stdoutBytes`**。
- 编排器 `/v1/shell` 同步新增 `maxBytes` 参数与相同的截断语义（头 30% + 尾 70%，中间注明省略多少字节）。
- `ShellManager.capabilities()` 回报 `maxOutputChars` / `maxOutputCharsLimit`。

### 变更

- 设备侧 shell 输出默认不再全量返回。此前 3 MB 的输出会原样穿过网络，PC 侧脚本拿到的是完整数据但也可能撑爆自己的内存；
  现在默认 64 KB 并明确标记 `truncated`，需要更多就显式传 `maxChars` / `maxBytes`。
- 两条 shell 通道（Shizuku / root）改为共用 `ProcessRunner`，避免两侧各写一份、其中一份忘了限流。

### 测试

- Android 新增 `OutputCollectorTest`（6 条）、`AnsiFilterTest`（6 条）、`ProcessRunnerCancelTest`（6 条）、
  `ShellWiringTest`（7 条），共 93 条全过。三处做了变异验证：去掉 `truncated` 计算、去掉 `OpRegistry.begin`、
  把 `begin` 改回覆盖写，都会让对应测试变红。
- Python 新增 `tests/test_shell_output.py`（6 条），247 条全过。
- 真机（Android 15 模拟器）实测：`seq 1 400000` 回 `truncated=True stdoutBytes=2688895`、回传 65573 字符；
  `maxChars=1024` 回传 1057 字符；`sleep 60` + `opId` 可被 `/v1/cancel` 在 1.2s 内中断；
  界面执行 `sleep 25` 后点「停止」，`sleep` 进程 2s 内消失、界面显示 `已取消`；预览框 2087 字符、
  放大窗口可选 65643 字符全文；全程 logcat 无 OOM / FATAL。

## [0.4.7] - 2026-12-10

设备侧 Shizuku 通道的端到端验证（此前一直是「已编译未验证」的技术债）。装上 Shizuku 后第一个命令就失败，暴露了一个只有真机才能发现的兼容问题。

### 修复

- **Shizuku 下任何 shell 命令都在 5ms 内失败**（`exit=-1 kind=shizuku`，stderr 只有 `java.lang.IllegalArgumentException: process hasn't exited`）。根因不在我们的代码：`rikka.shizuku.ShizukuRemoteProcess` 只重写了无参 `waitFor()`，**没有重写** `Process.waitFor(long, TimeUnit)`，于是落回 JDK 的默认实现——它轮询 `exitValue()` 并**只捕获 `IllegalThreadStateException`**，而 Shizuku 抛的是 `IllegalArgumentException`，异常直接穿透，命令一次都没真正执行过。现在优先反射调用 Shizuku 自带的 `waitForTimeout(long, TimeUnit)`；拿不到时退回轮询 `alive()`；最后才用标准 `waitFor`。
- 顺带修正读流顺序与异常路径：先起 stdout/stderr 读线程再等待退出（否则管道写满会让进程永不退），失败时保留已读到的输出而不是丢掉。

### 变更

- `docs/日志与排障.md` 新增「设备侧 shell 通道」一节：四条通道的 `kind` 对照、这个坑的症状与根因、Shizuku 身份取决于启动方式（无线调试 = shell/uid 2000，随 root 启动 = root/uid 0）、以及「装了 Shizuku 但 kind 仍是 none」的四步排查。
- REQ-008「设备侧 shell 通道」状态从「已完成（未端到端验证）」改为「已完成（0.4.7 端到端验证）」，技术债表对应条目结案。

### 测试

- 新增 `ShizukuAwaitExitTest`（7 条）：三条等待路径各自覆盖、超时返回 null 而非抛栈、非零退出码原样返回、`alive()` 永真时按超时收尾、负数超时不下传。已做变异验证——把反射方法名改错，3 条立刻失败。

## [Unreleased]

### 新增

- **实时日志流 `GET /v1/logcat/stream`（SSE）与 CLI `logcat-stream`**（Python 侧，无需更新 APK）。
  原 `/v1/logcat` 只能取一次快照；现在先补 `lines` 行历史（`backlog` 帧），再持续推送 `line` 帧，
  设备安静时每 15 秒发一条 `: ping` 注释保活，结束必发 `end` 帧（`reason` = `duration` / `max_lines` / `eof` / `error` / `client_closed`）。
  支持 `tag` / `level` / `filter` / `buffer` / `format` / `maxLines` / `durationMs`。
  实现上**没有**长驻 `logcat` 进程——它被块缓冲卡住（约 4 KB 一块），单行新日志 20 秒都推不出来；
  改为每 0.3 秒跑一次 `logcat -d -T 游标`，并用 `seen` 集合抵消 `-T` 边界不可靠造成的重复行。
  带 `tag` / `filter` 时尾部取满再在 PC 侧截回 `lines`（`-t N` 是「先取最后 N 行、**再**过滤」，一起用几乎取不到东西）。
  客户端断开时编排器会杀掉 adb 子进程，不会让设备空转。
- **文件传输三端点与 CLI `push` / `pull` / `stat`**（Python 侧，无需更新 APK）。
  `POST /v1/file/push`：请求体就是文件内容（不包 multipart），流式落本地临时文件后走 `adb push`（sync 协议，二进制安全），
  单次上限 512 MB；支持 `offset` 续传（设备侧 `truncate -s <offset> && cat part >> 目标`）、`mode`、`verify=1`（设备侧 sha256 核对）。
  `GET /v1/file/pull`：可按 `offset` / `length` 取片段，响应头带 `X-File-Size` / `X-File-Offset` / `X-File-Length`
  （**只放数字**，路径不进头——可能含中文）。
  `GET /v1/file/stat`：文件不存在返回 `exists:false` 而不是 404（查询语义就是「它在不在」），可选 `hash=1`。
- 这四个命令走 **PC 侧编排器**（`A11Y_PC_URL`，默认 `http://127.0.0.1:7920`），依赖 adb；
  编排器带 `--no-adb` 时回 `503 ADB_UNAVAILABLE` / `LOGCAT_UNAVAILABLE`。**手机端 APK 零改动。**
- 文档：接口文档新增 §2.8 ~ §2.11；`openapi.yaml` 升 v1.1 并补 4 条路径；
  新增 [`docs/踩坑记录-流式与文件传输.md`](docs/踩坑记录-流式与文件传输.md)（块缓冲、`-T` 边界、`-t` 语义、adb stdin 的 `0x1A` 截断、body 超时等 13 条）。

### 修复

- **MCP HTTP 提前拒绝（401 / 403 / 404）前先把请求体读完**。此前拒绝时不读请求体，两个后果：
  ① 连接关闭时接收缓冲里还留着数据，Windows 发 **RST** 而不是 FIN，客户端读响应时抛
  `ConnectionAbortedError`（实测 `test_恶意origin返回403` 随机失败）；
  ② HTTP/1.1 keep-alive 下残留字节被当成**下一个请求**的起始行，连接直接错位（实测第二个请求拿到 `414`）。
  现在请求体在鉴权之前读完（上限 8 MB，超限读掉 2 倍上限后回 `413 TOO_LARGE`；读不完回 `400 BAD_BODY`，
  两者都带 `Connection: close`）。已做变异验证：把「先读」去掉，5 条新测试中 2 条立刻失败。
- **声明了 `Content-Length` 却只发一半的请求不再挂死工作线程**。此前一个 10 字节的短 body 就能让请求挂到客户端自己超时。
  现在只在读写 body 的那一段临时给 socket 设 60 秒空闲超时，超时回 `408 BODY_TIMEOUT`（带 `expected` / `received`），
  读完恢复原值——不能给 Handler 设统一 `timeout`，否则会把正常的 SSE 流掐掉。
  读 body 改用 `read1`：普通 `read(n)` 会等凑满 n 字节才返回，超时那刻已到手的字节会被一起吞掉，导致 `received` 偏小。

- **Python 客户端不再用写死的 15s 掐断长等待**。`client/engine_client.py` 是第六处自己算传输超时的地方：`wait_for(timeout=20)` 实测在 **15.1s** 抛出客户端 `TimeoutError`，而引擎还在等服务端——调用方看到的是失败，实际是客户端没耐心。现在带 `timeoutMs` 的请求统一按 `server/timeout_policy.py` 推算（实测同一调用 20.1s 才由引擎正常返回 `等待出现超时`）。无需更新 APK。
- **CLI 的 `--timeout-ms` 现在真的生效**（Python 侧，无需更新 APK）。0.4.6 修 R7 时只让 `rest_call` 按 `timeoutMs` 推算超时，但 `a11y_cli.py` 的 `call` 子命令仍直连 `fetch()`，于是 `fetch` 的默认 60s 生效——实测 `--timeout-ms 70000` 在 60.6s 被自己掐断。改为统一走 `call_tool()` 后实测 70.5s。
- 补四条守卫测试：任何调用方绕过 `call_tool` 直连 `fetch(tool.*)`、或客户端退回写死超时，都会变红（已用变异验证过——把代码改回去，测试确实失败）。

### 测试

- 新增 `tests/test_stream_file.py`（101 条）：SSE 帧格式与事件统计（`end.lines` 只数 `line` 帧、`end.backlog` 只数 `backlog` 帧）、
  参数校验（非法 `level` / `format` / `buffer` 回 400 而不是静默按默认值跑）、续传与片段、下载短读判失败、
  `stat` 的 `exists:false` 语义、body 短读 `400 SHORT_BODY`、body 卡住 `408 BODY_TIMEOUT`、含 `;` 的路径不被当成命令执行。
  全量 376 条通过；模拟器上端到端复测 1 MiB 上传/核对/回读/续传/片段全部一致。
- `tests/test_mcp_http.py` 新增 `EarlyRejectBodyTest`（5 条）：大请求体被 403 / 401 / 404 拒绝仍能读到响应、
  keep-alive 连接不被残留请求体带偏、超限请求体回 `413` 且带 `Connection: close`。
  已做变异验证：把「先读请求体」去掉，5 条中 2 条立刻失败（一条 `ConnectionAbortedError`、一条拿到 `414`）。

### 决策

- **分块传输明确不做，`MAX_RESPONSE_BYTES` 保持 64 MB**。实测（模拟器 1440×2560）PNG 截图 295 KB、节点树 7.6 KB、raw RGBA 截图 **23.3 MB**（比 PNG 膨胀 80.8 倍）；4K raw 推算 42 MB。64 MB 是**护栏而非配额**（`_readline` 边读边累积，不预分配），日常用不到 1%。`format=raw` 只有 `screenshot_raw()` 一个消费者，为它改协议代价远大于收益。代价记入技术债：4K 下 `screenshot_raw()` 峰值约 176 MB，将来要优化应先降采样。
- 明确**不提供 TLS**：项目定位是局域网本地自用的调试工具，证书与信任链的上手成本高于收益；跨不可信网络请自套 `ssh -L` / `stunnel`。已提供「仅本机」监听作为收敛手段。

## [0.4.6] - 2026-12-10

三次复核（R7–R9）修复。三条都是「同一件事在多处各写一份」导致的偏差。

### 修复

- **超时口径统一**：新增 `server/timeout_policy.py` 作为唯一超时规则，`hub` / `orchestrator` / `rest_call`（CLI 与 MCP 共用）全部改为转调它。此前编排器写死 30s、CLI/MCP 默认 60s、hub 另有推算，同一个 `timeoutMs=120000` 请求会被上游通道先掐断，调用方只能拿到 `DEVICE_ERROR` 而引擎还在跑。
- **大响应上限提到 64 MB**：4K 设备的 raw 截图是 RGBA base64（3840×2160×4 约 33 MB，编码后约 44 MB），原先 32 MB 会挡住。
- **README 版本表同步**：下载表「最新」、升级说明目标版本此前仍停在 0.4.4。

### 变更

- 编排器现在会从 body 与查询串读取 `timeoutMs` 推算上游超时；取不到或非法时按快/慢命令分别给 25s / 60s，并保证不低于引擎侧上限 + 余量。
- 清理 3 条 Kotlin 编译告警（`Commands.kt` 变量遮蔽、`Engine.waitFor` 未用赋值、`AutoAccessibilityService.kt` 多余安全调用），`compileDebugKotlin` 现为零告警。

### 测试

- 新增 `tests/test_timeout_policy.py`（15 条）。除数值外，重点钉死「单源」：四个入口任一出现第二份超时常量、编排器再出现 `urlopen(req, timeout=30)`、README「最新」版本与 `build.gradle.kts` 不一致，都会让测试变红。

## [0.4.5] - 2026-12-10

### 修复

- **【阻塞级】反连模式下的大响应不再被掐断**：0.4.2 为防内存攻击加的 64 KB 单行上限被误用到所有响应，导致反连通道的截图（base64 几百 KB ~ 数 MB）、大节点树、长 `shell` 输出一律报「单行消息超过 65536 字节」并断连。现在上限按用途分开：握手仍 64 KB，响应侧 32 MB。
- hub 超时按请求的 `timeoutMs` 推算（+5s 余量，上限 310s），不再固定 60s 而比引擎的 300s 先崩。
- 未认证的连接断开不再发布 `device.offline` 事件，避免伪造握手刷满事件缓冲。
- 界面切换监听地址时，引擎没运行就只保存配置，不再把已停止的引擎意外拉起。
- 令牌校验加「不同字符至少 6 种」，挡住 `aaaaaaaaaaaaaaaa` 这类长度够但无熵的值。<!-- desensitize:ignore -->

### 文档

- `docs/接口文档.md`：截图接口的 GET 标为「仅内部兼容、不在 openapi 声明」，对外统一 POST；补充编排器的超时语义。

### 测试

- Python 221 条（新增 11 条：大响应可读、握手上限仍生效、超时推算、未登记连接事件抑制）。
- Android 63 条（新增 `BindPolicy.shouldRestart` 3 条、令牌熵 1 条）。

> 发布后补记：本 tag 里的 `test_认证后的大响应必须能读出来` 用同步 `sendall` 喂 300 KB，
> 在 Linux 的 socketpair（缓冲约 200 KB）上会与读端互等，导致 CI 的 Python 单测 job 挂死。
> 该用例已在 main 的 `9ab6be7` 改为异步发送——**属测试缺陷，不影响 APK 行为**，因此没有重发版本。

## [0.4.4] - 2026-12-10

### 新增

- **手机侧可选「仅本机」监听**：服务端模式新增切换（配置键 `bind`），切到 `127.0.0.1` 后局域网内无法直连，PC 侧改用 `adb forward tcp:7912 tcp:7912` 访问；切换会重启引擎。
- 界面新增明文传输红色警示，README 新增「安全提示」章节（受信网络、`adb forward` 用法、跨不可信网络用 `ssh -L` / `stunnel` 套隧道）。
- `docs/接口文档.md` / `docs/使用-CLI.md` 补充监听地址与转发说明。

### 修复

- MCP 截图落盘名在「纳秒时间戳」之外再加进程内自增序号：虚拟机里 `time.time_ns()` 精度可能只有毫秒级，连拍两张会拿到同一时间戳而互相覆盖（0.4.3 的 F5 修复在 VM 上不彻底）。

### 说明

- **默认监听仍是 `0.0.0.0`**，以免打断既有直连流程；需要收敛时请手动切成「仅本机」。
- 未提供 TLS：证书配置与 PC 侧信任链成本较高，且多数场景是本地同机或受信局域网。
- 令牌鉴权本就统一（引擎 / hub / CLI / MCP 共用界面令牌），未额外引入请求签名——签名挡不住同网段嗅探屏幕内容，TLS 才是解法。

### 测试

- `BindPolicyTest`（3 条：非法值回落、精确匹配、文案不误报）、Python 210 条、Android 63 条全过。
- 真机（Android 15 模拟器）实测：`bind=127.0.0.1` 时设备内连 `10.0.2.15:7912` 被拒（`rc=1`）、连 `127.0.0.1:7912` 通（`rc=0`），`adb forward` 后 PC 请求成功。

## [0.4.3] - 2026-12-10

> 复查报告**批次三**（F5 + D1–D3 + S2 + S5），并收尾 0.4.2 之后的文档对齐。
> 接口无变化，可直接覆盖安装。

### 安全
- **令牌强度不校验**：界面原本允许把令牌改成 `1`、`abc`，而 server 模式监听 `0.0.0.0`，同网段枚举几次就能拿到屏幕读写。新增 `TokenPolicy`：至少 16 位、最多 64 位、只允许字母数字与 `-_`，界面保存与 `EngineService.setToken()` 共用同一份校验，弱令牌不落盘并弹出原因。留空仍表示"恢复随机令牌"（64 位安全随机）。
- **权限过度声明**：删除 `WAKE_LOCK`、`ACCESS_NETWORK_STATE`、`ACCESS_WIFI_STATE`（代码未使用）；`QUERY_ALL_PACKAGES` 换成 `<queries>` 的 MAIN/LAUNCHER intent，仍能枚举与启动有入口的应用。

### 修复
- **MCP 截图落盘文件名碰撞**：`mcp-{pid}-{字节数}.png` 在同进程连拍同尺寸截图时会互相覆盖，把矩阵/报告里不同步骤的证据图串掉。改为 `mcp-{pid}-{纳秒时间戳}-{字节数}.png`，时间戳保留可排序性。

### 文档
- `需求与计划.md`：REQ-016（MCP）、REQ-024（CLI）状态由「进行中」改为「已完成」（0.4.1 修掉工具层契约后，drag / pinch / shell 经 CLI / MCP 真的可用）。
- `设计-多机管理.md`：`DEVICE_OFFLINE` 的 HTTP 状态由 `409` 改为实现与接口文档一致的 `503`；串行锁说明改为「普通 `threading.Lock`，**不是** FIFO」，与实现一致。

### 验证
- Android 单测新增 `TokenPolicyTest`（6 条，默认令牌必合法 / 弱令牌拒绝 / 长度边界 / 字符集 / 空白裁剪）。
- Python 单测新增截图落盘唯一性用例；全量 210 条通过。

## [0.4.2] - 2026-12-10

> 复查报告**批次二**（P1）：取消可达性、MCP 错误码、反连握手防护、型号寻址歧义。
> 协议与工具清单不变，0.4.1 用户覆盖安装即可。

### 修复
- **`/v1/cancel` 在长任务占满线程池时打不进去**：引擎反连通道把 `cancel` / `ops` / `ping` 一起丢进 4 线程的固定池，4 个 `wait`/`scroll`/`shell` 就能让取消请求排队到任务结束。现在这三个命令在收包线程内联执行，实测 4 个 20s 的 `wait` 占满池时 `ping`/`ops`/`cancel` 仍 0.00s 返回，取消在 1.5s 内中断全部 4 个任务（原先要等 20s 超时）。
- **MCP 把 HTTP 错误统一报成"引擎不可达"**：`mcp_dispatch._call_tool` 的 `except Exception` 把 `urllib.error.HTTPError` 也吞了，设备离线（`503 DEVICE_OFFLINE`）、令牌错误（`401`）都显示成"无法连接到设备引擎"，模型无法据此区分该重试还是该换设备。现在先捕获 `HTTPError`、复用 `_json_result` 的 `isError` 通道，只有连接层异常才是 `ENGINE_UNREACHABLE`。
- **同型号多台设备时静默取第一台**：`hub.resolve()` 的候选集合含 `model`，设备农场里两台同型号会命中字典序第一台，与该函数"匹配不到不猜"的原则相悖。命中多台时改回 `400 DEVICE_AMBIGUOUS` 并列出 `matched`，提示改用地址或 `install_id`。

### 安全
- **反连通道无长度/并发上限**：`hub.py` 在认证前 `_readline(10.0)` 且缓冲区无上限、每连接一线程。现在单行超过 64 KB 直接断开，同时处于未认证握手状态的连接最多 16 个，多余的连接被立即拒绝并记日志。

### 变更
- `timeoutMs` 统一夹到 `[0, 300000]`（5 分钟上限），避免一个脚本 bug 把线程长期占住；所有命令的 `timeoutMs` 读取都走 `Commands.timeoutOf()`。
- 文档补充：`/v1/cancel` 的可达性保证与 `timeoutMs` 上限、`device` 型号歧义行为、反连协议防护上限、MCP 常见执行错误码表（`DEVICE_OFFLINE` / `DEVICE_AMBIGUOUS` / `HTTP_5xx`）。

## [0.4.1] - 2026-12-10

> **这一版只修 0.4.0 的对外契约问题，不改协议语义。** 升级建议：0.4.0 用户覆盖安装即可（证书指纹一致）。

### 修复
- **拖拽 / 双指缩放 / shell 在工具层根本发不出去**：`tools.py` 的 `build` 函数只填充了请求体，而 `a11y_cli.py` 与 `mcp_dispatch.py` 发的是原始参数 → 引擎收到的是扁平 `fromX/fromY`、`startGap/endGap`、`command`，分别回 `BAD_ARGS` 与 `EMPTY_CMD`。现在工具层统一产出 `payload_for(arguments)`，两个入口都改用它。
- **截图工具声明与实际能力不符**：`android_screenshot` 原为 `GET` 且只暴露 `padding`，节点裁剪与原始像素无法使用。改为 `POST` 并补齐 `selector` / `padding` / `format` / `timeoutMs`。
- **引擎丢掉 GET 查询串**：`ApiServer` 只从 POST body 取参数，`?maxDepth=0` 之类一律失效。新增 `payloadOf()`，body 与 query 合并、body 优先。
- **非法正则会静默变成"匹配一切"**：`Selector.matchesValues` 里 `Regex(...)` 抛异常被吞，`textMatches: "猎物*("` 这种会匹配所有节点，`click` 可能点到任意按钮。现在选择器校验正则，非法时返回 `BAD_ARGS` + `field`，绝不匹配任何节点。
- **`maxDepth: 0` 的实际语义与文档相反**：文档说"不限制"，实现里 `depth < maxDepth` 让 0 变成"只导出根节点"。现在 0 表示不限制，并新增 `truncated` 字段回报是否被上限截断。

### 变更
- `check-state.ps1` 不再明文打印设备令牌，改为首尾各 2 位的脱敏形式
- 脱敏扫描新增规则：PowerShell 直接打印令牌视同泄露，直接 BLOCK
- 新增契约测试（`tests/test_tool_contract.py`）：工具 schema ↔ 引擎字段名逐条比对，同时静态校验引擎侧关键写法，防止两侧再次漂移

## [0.4.0] - 2026-12-09

> **验证范围：仅 Android 模拟器（Android 15 / Android 12），未在真机验证。**
> 详见 [`docs/兼容性矩阵.md`](docs/兼容性矩阵.md) 与 [`docs/审计报告-0.4.0.md`](docs/审计报告-0.4.0.md)。

### 升级须知
- 0.3.0 / 0.3.1 → 0.4.0 **可直接覆盖升级**（证书指纹一致）
- 从 0.2.0 及更早升级仍需**先卸载**（0.3.0 起换过签名密钥）
- 0.4.0 起 **`install_id`** 随安装生成：这是设备身份，卸载/清数据后才会变

### 新增
- 日志导出：一键合并 `log/` 下所有文件到 `Download/A11yDriver/`，并拉起系统分享面板（无需存储权限）
- 崩溃兜底：`EngineApp` 安装未捕获异常处理器，崩溃时先把 `E Crash` + 完整栈写进日志再交给系统
- 引擎自恢复：进程被杀后若系统没能拉起，下次打开界面会检测"上次应运行"并自动恢复（日志有 `I UI 检测到上次引擎应处于运行状态，自动恢复`）
- MCP Streamable HTTP 传输（`server/mcp_http.py`）：单端点 `POST /mcp`，JSON 与单请求 SSE 双模式，强制 header ↔ body 一致性校验、`Origin` 校验、Bearer 鉴权；错误码映射 HTTP 状态
- 界面显示版本号（`v0.4.0（build 5）`），报问题先看这一行
- 日志管理：界面「详细日志」开关（开则额外记录 DEBUG）与「清空日志」按钮；日志落应用私有目录 `log/`，按天分文件、单文件 1 MB 轮转、最多留 5 个
- 补齐日志覆盖：`ApiServer`（请求/拒绝/异常）、`Commands`（命令名与参数键、异常栈）、`MainActivity`（启停引擎、切模式、换令牌）
- 多机支持：hub 由单连接改为设备注册表，新增 `GET /v1/devices`、`device` 寻址（install_id / 地址 / 型号）
- 同设备界面类命令在 hub 侧串行（`click` / `input` / `swipe` / `gesture` …），跨设备并行；只读命令不排队
- 同一 `install_id` 重复接入时顶掉旧连接，避免两路命令打到同一台机器
- hub 支持多次 `--token`（多台设备令牌各不相同时）
- `POST /v1/devices/bind`：给设备绑别名（如 `127.0.0.1:5557`），持久化到 `state/devices.json`；反连模式下 hub 看不到 ADB 地址，靠它把「用户眼里的地址」和 `install_id` 对上
- 多机用例矩阵：`client/runner.py` 新增 `run_matrix` / `save_matrix`（跨设备并行、设备内串行），`EngineClient` 支持 `device` 与 `for_device()`；`cases/multi_smoke.py` 可直接跑
- 矩阵报告：行=用例、列=设备、格子=通过率与耗时，JSON 里逐格标注 `device`
- 设备上下线事件 `device.online` / `device.offline`，事件统一补注 `install_id`
- `GET /v1/device`：设备身份（`install_id` / 型号 / 系统版本 / 指纹），**不依赖无障碍**，供装机阶段与多机绑定使用
- 引擎首启生成 32 位十六进制 `install_id`，随反连 `hello` 帧上报；两台模拟器（Android 15 / Android 12）实测互不相同，同设备换端口与重启后不变
- `server/tools.py`：工具注册表，MCP / CLI / Python 客户端共用的唯一来源（23 个工具）
- `server/a11y_cli.py`：命令行入口 `list` / `help` / `call` / `devices` / `raw`，参数由 schema 推导
- `server/mcp_stdio.py`：MCP 服务（stdio），支持 `server/discover` / `tools/list` / `tools/call`，并兼容老客户端的 `initialize` 握手
- `server/rest_call.py`：HTTP 传输唯一出口，MCP 与 CLI 共用，避免两边各写一套
- `docs/使用-CLI.md`、`docs/使用-MCP.md`：可照着操作的使用文档（此前只有设计文档）
- `docs/设计-CLI.md`：CLI 与工具层设计，含文档同步的可执行检查

### 修复
- **安全**：编排器启动时把设备令牌全文打进日志 → 改为只露首尾 2 位
- **安全**：`allowBackup` 由 true 改为 false（避免令牌随备份外流）
- **安全**：`BootReceiver` 由 `exported="true"` 改为 `"false"`
- 令牌生成改用 `SecureRandom`（8 字节 / 64 位十六进制），语义上不再暗示与 UUID 有关
- 脱敏脚本新增「日志打印令牌」BLOCK 规则，CI 阈值收紧为 `--fail-on warn`
- 启动/停止引擎改为**同一个按钮的两种状态**（原先是两个按钮，引擎没跑时"停止"也能点，状态与操作对不上）
- root 探测移出启动路径：此前每次启动引擎都会弹超级用户授权框，现改为界面上「检测 root」按钮主动触发
- `scripts/desensitize.py`、`scripts/changelog_notes.py` 在非 UTF-8 控制台（Windows 默认 GBK）下打印中文会崩溃

### 文档
- 新增 `docs/使用-CLI.md`、`docs/使用-MCP.md`、`docs/日志与排障.md`
- 新增 `docs/第三方依赖许可证.md`（按实际依赖解析结果登记）
- 新增 `docs/审计报告-0.4.0.md`：脱敏、安全、代码三项审计结论与已知风险
- `docs/兼容性矩阵.md` 新增「验证环境」，明确标注当前**没有真机验证**

## [0.3.1] - 2026-12-09

> **功能与 0.3.0 完全相同，可不升级。** 升级的价值在于拿到由 CI 构建、可核验来源的安装包。

### 升级须知
- **从 0.2.0 及更早版本升级必须先卸载**：0.3.0 起改用独立发布密钥签名，系统会拒绝覆盖安装（`INSTALL_FAILED_UPDATE_INCOMPATIBLE`，已实测）。卸载会清掉令牌与无障碍授权，需重新开启。
- 0.3.0 → 0.3.1 可直接覆盖升级（证书指纹一致）。

### 新增
- 发版流水线（REQ-022）：`v*` 标签触发，自动跑单测门禁 → 签名构建 → 证书指纹校验 → 计算摘要 → 创建/更新 Release
- 发版流水线三道校验：标签 ↔ `versionName`、证书指纹、APK 内 `versionName`，任一不过即拒绝发布
- `scripts/changelog_notes.py`：发布说明从 `CHANGELOG.md` 提取，杜绝两处漂移
- `scripts/push-secrets.py`：签名密钥写入 GitHub Secrets 的可重复工具（幂等、带重试与回读校验）
- `docs/发布流程.md`：三道闸、密钥备份要求、手动预演与故障处置

### 变更
- APK 改为由 GitHub Actions 构建并签名（0.3.0 是本地构建、手工上传），Release 页附带 SHA-256
- 发布说明改由 `CHANGELOG.md` 提取，不再手工复制，避免两处漂移
- 签名密钥同时存放于本地与 GitHub Secrets，换取可重复、可审计的构建

### 计划
- M5 设计已就绪：[多机管理](docs/设计-多机管理.md)、[MCP 接口](docs/设计-MCP.md)，尚未实现

## [0.3.0] - 2026-11-20

### 发布物
- `app-release.apk`（v0.3.0，versionCode 3，minSdk 30，独立密钥签名）
- SHA-256：`369d606bff7ba2c8304754095a2fcee324b56dbaa11caec79788ca77a19423c0`


### 新增
- 工程规范体系：需求追踪、接口契约、脱敏检查、兼容性矩阵
- 统一日志入口 `Logx`（Android）与 `logging_setup`（PC）
- 单元测试基础设施
- GitHub Actions CI：Python 单测、脱敏检查、Android 构建与单测
- Gradle Wrapper（CI 与本地构建一致）
- 脱敏检查 Python 实现，跨平台可进 CI
- 任务取消与重试：`/v1/cancel`、`/v1/ops`、`retries` 参数
- 事件推送：WebSocket `/v1/events`、`/v1/events/recent`，覆盖 window / notification / toast
- 心跳：hub 每 10s 探测，30s 无响应判定离线
- 手势：`/v1/gesture`（多指/多段）、`/v1/drag`（按住拖拽）、`/v1/pinch`（双指缩放）
- 截图增强：节点级裁剪（selector + padding）、原始 RGBA 输出、截图失败退避重试
- 视觉对比：`client/visual.py` 像素级 diff + 基线管理，`Case.assert_visual()`
- 结构化错误码：`ACTION_FAILED` / `CANCELLED` / `TIMEOUT` / `SCROLL_TIMEOUT` / `BAD_ARGS`

### 修复
- 反连通道改为并发：此前一条长任务会占死连接，导致 `/v1/cancel` 无法送达
- `scroll` 超时不再静默返回空，改为带 `SCROLL_TIMEOUT` 与 `swipes`
- 无障碍事件经主线程直写 Socket 触发 `NetworkOnMainThreadException`，改为独立线程发送
- 调研报告移出版本库，仅保留在本地

### 变更
- 项目更名为 **A11y Driver**，仓库迁移至 `MerlinShieh/a11y-driver`（应用包名 `com.mobileappauto.engine` 暂未改动）

## [0.2.0] - 2026-11-19

### 新增
- `findall` 批量查询；选择器扩展至 22 个字段（正则、状态谓词、`index`）
- 等待语义：`wait`（出现/消失）、`waitstable`（界面静止）、`scroll`（滚动查找）
- PC 侧编排器：UI 代理 + ADB `shell` / `logcat` 双通道
- 设备侧 shell 抽象：`ShizukuShell` / `RootShell` / `NoShell`
- 用例框架 `runner.py`：步骤计时、断言、失败截图、HTML/JSON 报告
- 令牌支持手动输入，运行时锁定

### 修复
- 输入法窗口导致 `rootInActiveWindow` 取错树，改为按 `TYPE_APPLICATION` 选择窗口
- `hierarchy.package` 改为取根节点包名，不再用事件缓存

## [0.1.0] - 2026-11-19

### 新增
- 无障碍执行引擎骨架：节点树 dump、选择器、点击/滑动/输入/全局动作/截图
- HTTP 服务端模式（7912）与反连模式（7913）
- 三态无障碍诊断（已绑定 / 已授权未绑定 / 总开关关闭）
- 开机自启

### 修复
- 重启后误报"未开启"：补齐 `onRebind`，`onUnbind` 不再清空实例

