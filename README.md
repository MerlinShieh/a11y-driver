# A11y Driver

[![CI](https://github.com/MerlinShieh/a11y-driver/actions/workflows/ci.yml/badge.svg)](https://github.com/MerlinShieh/a11y-driver/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

用 **Android 无障碍服务** 实现手机端自动化执行引擎：不做 AI Agent，而是提供一套类似 uiautomator2 的
**确定性命令接口**，让脚本 / CI 能驱动手机（真机或模拟器）做自动化测试与重复操作——**不依赖 ADB 也能跑**。

## 能力

- 节点树查询、语义点击、滑动、文本输入、截图（整屏 / 单控件）
- 批量查询 `findall`、等待（出现/消失/界面静止）、滚动查找
- 多指手势、拖拽、缩放；事件推送（窗口 / 通知 / Toast）
- 双通道：手机反连 PC（NAT 友好）或 PC 直连手机
- **多机**：一个 hub 挂多台设备，按地址 / `install_id` 寻址，同设备串行、跨设备并行，出设备矩阵报告
- **三种用法同一套工具定义**：Python 客户端、命令行 `a11y_cli`、MCP（stdio + Streamable HTTP）
- 日志体系：分级、落文件、可导出；崩溃兜底；引擎被杀后自动恢复

## 目录

```
engine/     Android 应用（Kotlin，无障碍执行引擎）
server/     PC 侧：hub（反连汇聚）、orchestrator（统一入口）、
            tools.py（工具注册表）、a11y_cli.py（命令行）、mcp_*.py（MCP）
client/     Python 客户端与用例框架
cases/      用例（含多机冒烟 multi_smoke.py）
docs/       规范、需求、接口、兼容性、设计、使用、审计
scripts/    构建、状态检查、脱敏检查、发版工具
```

## 下载

| 版本 | 说明 | 下载 |
|---|---|---|
| v0.4.9 | **最新**：第六次复核 R12–R18 收尾——慢命令超时口径统一、MCP 传输层防护、续传前缀校验、取消位引用计数 | [Releases](https://github.com/MerlinShieh/a11y-driver/releases/latest) |
| v0.4.8 | 界面 shell 控制台支持大输出限流、放大查看与中途停止（修复执行 `seq 1 400000` 崩溃） | [Releases](https://github.com/MerlinShieh/a11y-driver/releases/tag/v0.4.8) |
| v0.4.7 | 修复 Shizuku 通道下所有 shell 命令失败，设备侧 shell 端到端打通 | [Releases](https://github.com/MerlinShieh/a11y-driver/releases/tag/v0.4.7) |
| v0.4.6 | 统一全链路超时口径、大响应上限提到 64 MB、编译零告警 | [Releases](https://github.com/MerlinShieh/a11y-driver/releases/tag/v0.4.6) |
| v0.4.5 | 修复反连模式大响应被 64 KB 上限掐断（截图/大节点树不可用），全链路超时按 `timeoutMs` 推算 | [Releases](https://github.com/MerlinShieh/a11y-driver/releases/tag/v0.4.5) |
| v0.4.4 | 可用「仅本机」监听 + 明文传输警示，令牌强度校验，截图落盘不再互相覆盖 | [Releases](https://github.com/MerlinShieh/a11y-driver/releases/tag/v0.4.4) |
| v0.4.2 | 补丁版：取消请求不再被长任务堵住、MCP 保留结构化错误码、反连握手加防护、型号寻址歧义 | [Releases](https://github.com/MerlinShieh/a11y-driver/releases/tag/v0.4.2) |
| v0.4.1 | 补丁版：修复工具层拖拽/缩放/shell 发不出、截图能力缺失、GET 参数丢失、非法正则通配 | [Releases](https://github.com/MerlinShieh/a11y-driver/releases/tag/v0.4.1) |
| v0.4.0 | 多机、CLI、MCP、日志体系、崩溃兜底 | [Releases](https://github.com/MerlinShieh/a11y-driver/releases/tag/v0.4.0) |
| v0.3.1 | 单机稳定版（M1~M4） | [Releases](https://github.com/MerlinShieh/a11y-driver/releases/tag/v0.3.1) |

- 包名 `com.mobileappauto.engine`，minSdk 30（Android 11），targetSdk 34
- 使用独立密钥签名；SHA-256 见 Release 页面
- 首次安装需手动开启无障碍，注意 Android 13+ 的「受限设置」
- **升级**：0.3.x → 0.4.9 可直接覆盖；**0.2.0 及更早必须先卸载**（签名密钥变更）
- **验证范围**：目前仅在 Android 模拟器（Android 15 / Android 12）验证，**尚未在真机验证**，详见 [兼容性矩阵](docs/兼容性矩阵.md)

## 安全提示

引擎在手机上起的是**明文 HTTP** 服务，令牌、界面节点、截图都会以明文经过网络。它本质上是「把屏幕的读写能力开放出去」，因此：

- **只在受信网络使用**。咖啡馆、酒店、公司访客 WiFi 这类同网段环境，别人可以嗅探到令牌，进而点你的屏幕、读你的截屏。
- 手机侧监听地址可在界面上切成 **「仅本机」（127.0.0.1）**，此时局域网内任何人都连不上；PC 侧改为通过 ADB 转发访问：

  ```bash
  adb forward tcp:7912 tcp:7912
  # 引擎地址填 http://127.0.0.1:7912（令牌照旧）
  ```

- 令牌至少 16 位、只允许字母数字与 `-` `_`，且**不同字符至少 6 种**（长度不等于熵，`aaaaaaaaaaaaaaaa`<!-- desensitize:ignore --> 会被拒）——弱令牌在界面上会被直接拒绝、不会生效。最省事的做法是点「随机生成新令牌」。
- 需要跨不可信网络时，请套一层 TLS 隧道（如 `ssh -L`、`stunnel`），不要直接把 7912 暴露到公网。
- 鉴权本身是统一的：引擎、hub、CLI、MCP 全都用手机界面上那一个令牌（`X-Auth-Token` / `Authorization: Bearer`）。

> 本项目的定位是**局域网本地自用**的调试工具，因此不内置 TLS——证书与信任链会显著抬高上手成本。需要跨不可信网络时，请在外面套一层隧道；这是本项目明确接受的设计取舍。


## 快速开始

```bash
# 1. 编译（需 JDK 17 + Android SDK 34）
powershell -ExecutionPolicy Bypass -File scripts/build.ps1

# 2. 安装
adb install -r engine/app/build/outputs/apk/debug/app-debug.apk

# 3. 手机：开启无障碍 → 启动引擎（界面会显示 IP / 令牌）

# 4. PC 侧起 hub 与编排器
python server/hub.py --token <令牌>
python server/orchestrator.py --token <令牌> --port 7920

# 5. 验证
curl -H "X-Auth-Token: <令牌>" http://127.0.0.1:7920/v1/ping

# 6. 跑示例用例
python cases/demo_settings.py <令牌>
```

### 用命令行操作设备

```bash
set A11Y_URL=http://127.0.0.1:7912        # Windows: setx 或 $env:A11Y_URL
set A11Y_TOKEN=<令牌>

python server/a11y_cli.py list                      # 有哪些能力
python server/a11y_cli.py help android_click        # 某个能力要什么参数
python server/a11y_cli.py call android_click --selector-text 设置
python server/a11y_cli.py call android_screenshot --save shot.png
python server/a11y_cli.py devices
```

退出码：`0` 成功 / `1` 执行失败 / `2` 参数错误 / `3` 连不上引擎。完整说明见 [使用：CLI](docs/使用-CLI.md)。

### 接进 AI 客户端（MCP）

```bash
python server/mcp_stdio.py --token <令牌>                       # 本地客户端（stdio）
python server/mcp_http.py --token <MCP令牌> --device-token <令牌>   # 多客户端 / 远程
```

工具清单与上面 CLI 完全同源。配置方式见 [使用：MCP](docs/使用-MCP.md)。

### 多台设备

```bash
python cases/multi_smoke.py <令牌> 127.0.0.1:5555 127.0.0.1:5557   # 出设备矩阵报告
```

详见 [设计：多机管理](docs/设计-多机管理.md)。

## 文档

| 文档 | 内容 |
|---|---|
| [工程规范](docs/工程规范.md) | 9 条项目基线（需求追踪 / 接口契约 / 日志 / 中文 / 兼容 / 单测 / Git / 开源 / 脱敏） |
| [需求与计划](docs/需求与计划.md) | REQ 清单、里程碑、变更记录、技术债 |
| [接口文档](docs/接口文档.md) | 全部端点、选择器、错误码、反连协议 |
| [OpenAPI](docs/openapi.yaml) | 机器可读接口契约 |
| [兼容性矩阵](docs/兼容性矩阵.md) | Android 版本 / ROM / 权限差异 |
| [踩坑记录](docs/踩坑记录-无障碍与引擎启动.md) | 无障碍授权与引擎启动的 5 个坑 |
| [发布流程](docs/发布流程.md) | 标签触发自动发版、密钥管理、三道校验闸 |
| [设计：多机管理](docs/设计-多机管理.md) | 设备身份模型、路由与并发、分阶段计划（规划中） |
| [设计：MCP](docs/设计-MCP.md) | 面向 AI 工具链的协议适配、工具清单、大对象策略（规划中） |
| [设计：CLI 与工具层](docs/设计-CLI.md) | 命令行入口；与 MCP 共用同一份工具注册表（规划中） |
| [使用：CLI](docs/使用-CLI.md) | 命令、参数规则、退出码、错误码处置 |
| [使用：MCP](docs/使用-MCP.md) | 接进 AI 客户端、已实现方法、不装客户端怎么验证 |
| [日志与排障](docs/日志与排障.md) | 级别策略、日志文件位置与清理、覆盖审计、排障顺序 |
| [第三方依赖许可证](docs/第三方依赖许可证.md) | 运行时/构建期/测试依赖与许可证，合规义务 |
| [审计报告 0.4.0](docs/审计报告-0.4.0.md) | 发布前的脱敏、安全、代码审计结论与已知风险 |

## 排障

```powershell
powershell -ExecutionPolicy Bypass -File scripts/check-state.ps1 -Token <令牌>
```

一条命令输出无障碍三态、引擎状态、令牌一致性、反连通道，并直接给出该做什么。

## 许可证

[MIT](LICENSE) © 2026 MerlinShieh


