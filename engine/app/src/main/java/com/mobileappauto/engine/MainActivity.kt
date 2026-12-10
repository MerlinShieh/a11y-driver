package com.mobileappauto.engine

import android.app.Activity
import android.content.Intent
import android.graphics.Color
import android.graphics.Typeface
import android.os.Bundle
import android.provider.Settings
import android.text.InputType
import android.view.Gravity
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import java.net.Inet4Address
import java.net.NetworkInterface

class MainActivity : Activity() {

    private lateinit var status: TextView
    private lateinit var address: TextView
    private lateinit var reverseInput: EditText
    private lateinit var modeHint: TextView
    private lateinit var a11yButton: Button
    private lateinit var engineButton: Button
    private lateinit var versionText: TextView
    private lateinit var logInfo: TextView
    private lateinit var logSwitch: android.widget.Switch

    /** 只在本次进程生命周期里尝试恢复一次，避免反复拉起 */
    private var restoreAttempted = false
    private lateinit var shellStatus: TextView
    private lateinit var shellInput: EditText
    private lateinit var shellOutput: TextView
    private lateinit var shellRunButton: Button
    private lateinit var shellStopButton: Button
    private lateinit var shellExpandButton: Button
    private lateinit var tokenInput: EditText
    private lateinit var bindLabel: TextView

    /** 最近一次 shell 的完整输出（已限流），放大窗口用 */
    private var lastShellText: String = ""
    private var lastShellTitle: String = ""
    private var shellRunning = false

    private val pollHandler = android.os.Handler(android.os.Looper.getMainLooper())
    private var pollCount = 0
    private val pollTask = object : Runnable {
        override fun run() {
            refresh()
            val st = A11yState.state(this@MainActivity)
            if (st != A11yState.State.BOUND && pollCount < 20) {
                pollCount++
                pollHandler.postDelayed(this, 500)
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        DeviceInfo.init(applicationContext)
        Logx.init(applicationContext)
        Logx.i("UI", "界面启动，版本 ${versionLabel()}")

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 64, 48, 48)
        }

        root.addView(TextView(this).apply {
            text = "A11y Driver 执行引擎"
            textSize = 22f
            setTypeface(null, Typeface.BOLD)
        })

        // 版本号：报问题时第一句话就得说清是哪个版本
        versionText = TextView(this).apply {
            text = versionLabel()
            textSize = 13f
            setTextColor(Color.GRAY)
            setPadding(0, 4, 0, 0)
        }
        root.addView(versionText)

        status = TextView(this).apply {
            textSize = 15f
            setPadding(0, 32, 0, 12)
            // 状态行数会变（1~3 行），下面的按钮跟着上下跳，手指容易点偏；
            // 固定预留 5 行，按钮位置就稳定了
            setMinLines(5)
        }
        root.addView(status)

        address = TextView(this).apply {
            textSize = 14f
            setPadding(0, 4, 0, 12)
            setTextIsSelectable(true)
        }
        root.addView(address)

        modeHint = TextView(this).apply {
            textSize = 13f
            setPadding(0, 0, 0, 16)
            setTextColor(Color.DKGRAY)
        }
        root.addView(modeHint)

        a11yButton = button("① 开启无障碍服务") { openA11ySettings() }
        root.addView(a11yButton)

        // 启停是同一个动作的两个状态，就该是同一个按钮：
        // 两个按钮并排会出现「引擎没跑也能点停止」这种无意义操作
        engineButton = button("② 启动执行引擎") { toggleEngine() }
        root.addView(engineButton)

        // ---------- 令牌 ----------
        root.addView(TextView(this).apply {
            text = "访问令牌（引擎运行中不可修改）"
            textSize = 13f
            setPadding(0, 28, 0, 4)
            setTextColor(Color.DKGRAY)
        })

        tokenInput = EditText(this).apply {
            setText(EngineService.token(this@MainActivity))
            inputType = InputType.TYPE_CLASS_TEXT
            textSize = 15f
            hint = "至少 16 位；留空则自动生成"
        }
        root.addView(tokenInput)

        root.addView(button("随机生成新令牌") {
            if (EngineService.running) {
                android.widget.Toast.makeText(
                    this, "请先停止执行引擎再修改令牌", android.widget.Toast.LENGTH_SHORT
                ).show()
            } else {
                tokenInput.setText(EngineService.randomToken())
                Logx.i("UI", "已重新生成令牌")
            }
        })

        root.addView(TextView(this).apply {
            text = "反连地址（手机主动连 PC，NAT/模拟器用这个）"
            textSize = 13f
            setPadding(0, 28, 0, 4)
            setTextColor(Color.DKGRAY)
        })

        reverseInput = EditText(this).apply {
            setText(EngineService.reverseAddress(this@MainActivity))
            inputType = InputType.TYPE_CLASS_TEXT
            textSize = 15f
            hint = "host:port，模拟器填 10.0.2.2:7913"
        }
        root.addView(reverseInput)

        val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        row.addView(button("反连模式") {
            Logx.i("UI", "切换模式：反连")
            EngineService.saveConfig(this, EngineService.MODE_REVERSE, reverseInput.text.toString().trim())
            restartEngine()
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        row.addView(button("服务端模式") {
            Logx.i("UI", "切换模式：服务端")
            EngineService.saveConfig(this, EngineService.MODE_SERVER, reverseInput.text.toString().trim())
            restartEngine()
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        root.addView(row)

        // ---------- 监听地址（仅服务端模式） ----------
        root.addView(TextView(this).apply {
            text = "监听地址（服务端模式；改动会重启引擎）"
            textSize = 13f
            setPadding(0, 28, 0, 4)
            setTextColor(Color.DKGRAY)
        })

        bindLabel = TextView(this).apply {
            text = "当前：${BindPolicy.describe(EngineService.bindAddr(this@MainActivity))}"
            textSize = 14f
        }
        root.addView(bindLabel)

        val bindRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        bindRow.addView(button("全部网络") { switchBind(BindPolicy.ALL) },
            LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        bindRow.addView(button("仅本机") { switchBind(BindPolicy.LOOPBACK) },
            LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        root.addView(bindRow)

        root.addView(TextView(this).apply {
            text = "⚠️ 明文 HTTP：令牌、界面节点、截图都能被同网段嗅探。仅在受信网络使用；" +
                "跨不可信网络时请选「仅本机」，PC 侧用 adb forward 转发。"
            textSize = 12f
            setPadding(0, 8, 0, 0)
            setTextColor(Color.parseColor("#B00020"))
        })

        // ---------- Shell 控制台 ----------
        root.addView(TextView(this).apply {
            text = "Shell 控制台（设备侧）"
            textSize = 16f
            setTypeface(null, Typeface.BOLD)
            setPadding(0, 40, 0, 8)
        })

        shellStatus = TextView(this).apply {
            textSize = 13f
            setTextColor(Color.DKGRAY)
        }
        root.addView(shellStatus)

        shellInput = EditText(this).apply {
            hint = "例如：pm list packages -3"
            textSize = 14f
            inputType = InputType.TYPE_CLASS_TEXT
        }
        root.addView(shellInput)

        val shellRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        shellRunButton = button("执行") { runShellCommand() }
        shellRow.addView(shellRunButton,
            LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        shellStopButton = button("停止") { stopShellCommand() }
        shellStopButton.isEnabled = false
        shellRow.addView(shellStopButton,
            LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        shellRow.addView(button("申请 Shizuku") { requestShizuku() },
            LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        root.addView(shellRow)

        // root 探测会弹超级用户授权框，所以必须是用户主动点的一条命令，
        // 不能跟「启动引擎」绑在一起
        root.addView(button("检测 root（会弹授权框）") { probeRoot() })

        val outHeader = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, 20, 0, 0)
        }
        outHeader.addView(TextView(this).apply {
            text = "输出"
            textSize = 14f
            setTypeface(null, Typeface.BOLD)
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        shellExpandButton = button("放大") { showShellOutputDialog() }
        shellExpandButton.isEnabled = false
        outHeader.addView(shellExpandButton, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        root.addView(outHeader)

        // 只渲染预览：完整内容留在 lastShellText 里由放大窗口呈现。
        // 直接把几十万字符塞进这个 TextView 会 OOM（0.4.7 实测崩过一次）。
        shellOutput = TextView(this).apply {
            textSize = 12f
            setPadding(0, 8, 0, 0)
            setTextIsSelectable(true)
            text = "（输出会显示在这里；内容较多时点右上角「放大」查看全文）"
        }
        root.addView(shellOutput)

        // ---------- 日志管理 ----------
        root.addView(TextView(this).apply {
            text = "日志"
            textSize = 15f
            setTypeface(null, Typeface.BOLD)
            setPadding(0, 40, 0, 4)
        })

        logInfo = TextView(this).apply {
            textSize = 12f
            setTextColor(Color.DKGRAY)
            setTextIsSelectable(true)
        }
        root.addView(logInfo)

        val logRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }

        logSwitch = android.widget.Switch(this).apply {
            text = "详细日志"
            textSize = 14f
            isChecked = Logx.verbose
            setOnCheckedChangeListener { _, checked ->
                Logx.setVerbose(this@MainActivity, checked)
                refreshLogInfo()
            }
        }
        logRow.addView(logSwitch,
            LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))

        logRow.addView(button("清空日志") {
            val removed = Logx.clearLogs(this)
            android.widget.Toast.makeText(
                this, "已删除 $removed 个日志文件", android.widget.Toast.LENGTH_SHORT
            ).show()
            refreshLogInfo()
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))

        root.addView(logRow)

        root.addView(button("导出日志（下载/A11yDriver）") { exportLogs() })

        root.addView(TextView(this).apply {
            textSize = 12f
            setPadding(0, 32, 0, 0)
            setTextColor(Color.DKGRAY)
            text = """
                server 模式：手机监听端口，PC 直连（需同一局域网，或 adb forward）
                reverse 模式：手机连 PC 上的 hub，PC 端脚本访问 127.0.0.1:7912

                参考命令：
                python server/hub.py --token <令牌> --http-port 7912 --device-port 7913
            """.trimIndent()
        })

        val scroll = ScrollView(this)
        scroll.addView(root, ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        setContentView(scroll)
    }

    override fun onResume() {
        super.onResume()
        pollCount = 0
        pollHandler.removeCallbacks(pollTask)
        pollHandler.post(pollTask)
        maybeRestoreEngine()
    }

    /**
     * 崩溃或被系统杀掉后，进程重启时服务不会自己回来（START_STICKY 在 12+ 不可靠）。
     * 只要上次是"用户希望运行"，打开界面就自动拉起一次，避免 PC 侧莫名其妙全是 503。
     */
    private fun maybeRestoreEngine() {
        if (EngineService.running || !EngineService.wantedRunning(this)) return
        if (restoreAttempted) return
        restoreAttempted = true
        Logx.i("UI", "检测到上次引擎应处于运行状态，自动恢复")
        pollHandler.postDelayed({
            EngineService.start(this)
            pollHandler.postDelayed({ refresh() }, 800)
        }, 300)
    }

    override fun onPause() {
        pollHandler.removeCallbacks(pollTask)
        super.onPause()
    }

    private fun restartEngine() {
        EngineService.stop(this)
        pollHandler.postDelayed({
            EngineService.start(this)
            pollHandler.postDelayed({ refresh() }, 800)
        }, 400)
    }

    /**
     * 启停按钮的唯一入口：按当前运行状态决定这次是启动还是停止。
     *
     * 之前是两个独立按钮，引擎没跑时"停止"也能点（点了没反应），
     * 状态和操作对不上，属于界面逻辑错误。
     */
    private fun toggleEngine() {
        if (EngineService.running) {
            Logx.i("UI", "用户停止引擎")
            EngineService.stop(this)
            pollHandler.postDelayed({ refresh() }, 500)
        } else {
            val typed = tokenInput.text.toString()
            val problem = TokenPolicy.validate(typed)
            if (problem != null) {
                android.widget.Toast.makeText(this, problem, android.widget.Toast.LENGTH_LONG).show()
                return
            }
            Logx.i("UI", "用户启动引擎（模式 ${EngineService.mode(this)}）")
            EngineService.setToken(this, typed)
            pollCount = 0
            EngineService.start(this)
            pollHandler.postDelayed(pollTask, 500)
        }
    }

    /**
     * 切换监听地址：值真的变了才动，且只有引擎在运行时才重启让它立刻生效。
     *
     * 引擎没运行时只保存配置（下次启动生效）——在这里重启会把它意外拉起来（复查 R3）。
     */
    private fun switchBind(addr: String) {
        val target = BindPolicy.normalize(addr)
        val current = EngineService.bindAddr(this)
        if (current == target) return
        val running = EngineService.running
        Logx.i("UI", "监听地址 → ${BindPolicy.describe(target)}" +
            if (running) "（运行中，重启生效）" else "（引擎未运行，下次启动生效）")
        EngineService.setBind(this, target)
        bindLabel.text = "当前：${BindPolicy.describe(target)}"
        if (BindPolicy.shouldRestart(running, current, target)) restartEngine() else refresh()
        android.widget.Toast.makeText(
            this, "已改为${BindPolicy.describe(target)}", android.widget.Toast.LENGTH_SHORT
        ).show()
    }

    /** 界面上显示的版本号；报问题时先看这一行。 */
    private fun versionLabel(): String = try {
        val info = packageManager.getPackageInfo(packageName, 0)
        val code = if (android.os.Build.VERSION.SDK_INT >= 28) {
            info.longVersionCode
        } else {
            @Suppress("DEPRECATION")
            info.versionCode.toLong()
        }
        "v${info.versionName}（build $code）"
    } catch (t: Throwable) {
        "版本未知"
    }

    private fun refreshLogInfo() {
        val (files, bytes) = Logx.stats(this)
        logInfo.text = buildString {
            append("文件：$files 个 / ${formatSize(bytes)}\n")
            append("目录：${Logx.logDir(this@MainActivity).absolutePath}\n")
            append(
                if (Logx.verbose) "级别：DEBUG 及以上（含详细日志）"
                else "级别：INFO 及以上"
            )
        }
        if (logSwitch.isChecked != Logx.verbose) logSwitch.isChecked = Logx.verbose
    }

    /** 导出日志到「下载/A11yDriver」并拉起系统分享面板。 */
    private fun exportLogs() {
        Thread {
            val result = LogExport.export(this)
            runOnUiThread {
                if (!result.ok) {
                    android.widget.Toast.makeText(
                        this, "导出失败：${result.error}", android.widget.Toast.LENGTH_LONG
                    ).show()
                    return@runOnUiThread
                }
                android.widget.Toast.makeText(
                    this, "已导出到 ${result.path}", android.widget.Toast.LENGTH_LONG
                ).show()
                LogExport.shareIntent(result)?.let { intent ->
                    try {
                        startActivity(Intent.createChooser(intent, "分享日志"))
                    } catch (t: Throwable) {
                        Logx.w("UI", "拉起分享失败：${t.message}")
                    }
                }
                refreshLogInfo()
            }
        }.start()
    }

    private fun formatSize(bytes: Long): String = when {
        bytes >= 1024 * 1024 -> "%.1f MB".format(bytes / 1024.0 / 1024.0)
        bytes >= 1024 -> "%.0f KB".format(bytes / 1024.0)
        else -> "$bytes B"
    }

    /** 预览区最多显示多少字符：再多既看不清也没必要，完整内容在放大窗口里 */
    private companion object {
        const val PREVIEW_CHARS = 2_000
        const val SHELL_TIMEOUT_MS = 30_000L
    }

    private fun runShellCommand() {
        if (shellRunning) return
        val cmd = shellInput.text.toString().trim()
        if (cmd.isEmpty()) {
            shellOutput.text = "请输入命令"
            return
        }

        val opId = "ui-shell-${System.currentTimeMillis()}"
        currentOpId = opId
        setShellRunning(true, "执行中…  $cmd")

        Thread {
            val r = com.mobileappauto.engine.shell.ShellManager.exec(
                cmd,
                com.mobileappauto.engine.shell.ShellOptions(
                    timeoutMs = SHELL_TIMEOUT_MS,
                    opId = opId
                )
            )
            runOnUiThread {
                setShellRunning(false, null)
                renderShellResult(cmd, r)
            }
        }.start()
    }

    /** 停止：走和 HTTP /v1/cancel 完全相同的取消通道，保证行为一致 */
    private fun stopShellCommand() {
        if (!shellRunning) return
        val opId = currentOpId ?: return
        OpRegistry.cancel(opId)
        shellStatus.text = "正在停止…"
    }

    private var currentOpId: String? = null

    private fun setShellRunning(running: Boolean, status: String?) {
        shellRunning = running
        if (!running) currentOpId = null
        shellRunButton.isEnabled = !running
        shellStopButton.isEnabled = running
        shellInput.isEnabled = !running
        if (status != null) shellStatus.text = status
    }

    private fun renderShellResult(cmd: String, r: com.mobileappauto.engine.shell.ShellResult) {
        val head = buildString {
            append("exit=").append(r.exitCode)
            append("  kind=").append(r.kind)
            append("  ").append(r.elapsedMs).append("ms")
            if (r.cancelled) append("  已取消")
            else if (!r.ok) append("  失败")
            append('\n')
            if (r.stdoutBytes >= 0) {
                append("输出 ").append(formatSize(r.stdoutBytes))
                if (r.truncated) append("（已截断，省略 ").append(r.droppedChars).append(" 字符）")
                append('\n')
            }
        }

        val body = buildString {
            if (r.stdout.isNotBlank()) append(r.stdout.trim()) else append("（无输出）")
            if (r.stderr.isNotBlank()) append("\n[stderr] ").append(r.stderr.trim())
        }

        lastShellTitle = "$cmd\n$head"
        lastShellText = body
        shellExpandButton.isEnabled = true

        // 预览只取头部：用户点「放大」才看全文
        shellOutput.text = if (body.length <= PREVIEW_CHARS) {
            head + body
        } else {
            head + body.substring(0, PREVIEW_CHARS) +
                "\n…… 预览已截断，共 " + body.length + " 字符，点「放大」查看全文"
        }
    }

    /** 放大窗口：整屏显示，自带滚动与「复制全文」 */
    private fun showShellOutputDialog() {
        if (lastShellText.isEmpty()) return
        val ctx = this
        val scroll = ScrollView(ctx)
        val tv = TextView(ctx).apply {
            text = lastShellTitle + "\n" + lastShellText
            textSize = 12f
            setPadding(24, 24, 24, 24)
            setTextIsSelectable(true)
            typeface = Typeface.MONOSPACE
        }
        scroll.addView(tv)
        android.app.AlertDialog.Builder(ctx)
            .setTitle("输出详情")
            .setView(scroll)
            .setPositiveButton("关闭", null)
            .setNeutralButton("复制全文") { _, _ ->
                val cm = getSystemService(CLIPBOARD_SERVICE) as android.content.ClipboardManager
                cm.setPrimaryClip(
                    android.content.ClipData.newPlainText("shell output", lastShellTitle + "\n" + lastShellText)
                )
                toast("已复制")
            }
            .show()
    }

    private fun toast(msg: String) {
        android.widget.Toast.makeText(this, msg, android.widget.Toast.LENGTH_SHORT).show()
    }

    private fun requestShizuku() {
        shellStatus.text = "正在请求 Shizuku 授权…"
        com.mobileappauto.engine.shell.ShizukuShell.requestPermission(1001) { granted ->
            Thread {
                com.mobileappauto.engine.shell.ShellManager.init(applicationContext)
                runOnUiThread {
                    shellStatus.text = if (granted) {
                        "Shizuku 已授权，shell 通道：" + com.mobileappauto.engine.shell.ShellManager.kind()
                    } else {
                        "Shizuku 未授权或未安装（可改用 PC 侧 ADB 通道）"
                    }
                }
            }.start()
        }
    }

    /** 用户主动检测 root：会弹超级用户授权框，所以放在按钮里而不是启动流程里 */
    private fun probeRoot() {
        shellStatus.text = "正在检测 root…（如弹出授权框请选择）"
        Thread {
            val kind = com.mobileappauto.engine.shell.ShellManager.probeRoot(applicationContext)
            runOnUiThread {
                shellStatus.text = if (kind == "root") {
                    "已获得 root，shell 通道：root"
                } else {
                    "未获得 root（被拒绝、无 su 或已超时）；可改用 PC 侧 ADB 通道"
                }
            }
        }.start()
    }

    /** 能直达服务详情页就直达，直达不了再退回无障碍总列表 */
    private fun openA11ySettings() {
        if (A11yState.componentListed(this)) {
            try {
                val detail = Intent("android.settings.ACCESSIBILITY_DETAILS_SETTINGS")
                detail.putExtra(
                    "android.provider.extra.ENABLED_ACCESSIBILITY_SERVICE_COMPONENT_NAME",
                    A11yState.serviceId(this)
                )
                startActivity(detail)
                return
            } catch (t: Throwable) {
                // 退回总列表
            }
        }
        startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
    }

    private fun refresh() {
        val st = A11yState.state(this)
        val token = EngineService.token(this)
        val port = EngineService.port(this)
        val mode = EngineService.mode(this)

        status.text = buildString {
            when (st) {
                A11yState.State.BOUND -> append("✅ 无障碍服务：已就绪\n")
                A11yState.State.NOT_LISTED -> append("❌ 无障碍服务：未授权\n")
                A11yState.State.MASTER_OFF ->
                    append("🟠 无障碍总开关被系统关闭\n     （服务仍在列表里，所以设置页看起来是「已开启」）\n")
                A11yState.State.LISTED_NOT_BOUND ->
                    append("🟡 无障碍：已授权但系统未绑定\n")
            }
            append(if (EngineService.running) "✅ 执行引擎：运行中\n" else "❌ 执行引擎：未启动\n")
            if (EngineService.running) append("🔗 ${EngineService.linkState}\n")
            EngineService.lastError?.let { append("⚠️ $it\n") }

            when (st) {
                A11yState.State.MASTER_OFF ->
                    append("\n这是 MIUI/HyperOS 与部分模拟器镜像的开机行为：重启后系统会关掉无障碍总开关，" +
                        "组件列表却保持不变。点上面的按钮进入服务详情页，把开关重新打开即可。\n")
                A11yState.State.LISTED_NOT_BOUND ->
                    append("\n系统已记录本服务，但还没完成绑定。若 10 秒内没自动恢复，" +
                        "请进详情页关掉再打开一次（部分 ROM 需要过一遍系统确认弹窗）。\n")
                else -> Unit
            }
            append("\n当前前台应用：${AutoAccessibilityService.currentPackage.ifEmpty { "-" }}")
        }

        a11yButton.text = when (st) {
            A11yState.State.BOUND -> "① 无障碍已开启（点此查看）"
            A11yState.State.NOT_LISTED -> "① 去开启无障碍服务"
            else -> "① 去重新打开无障碍开关"
        }

        engineButton.text =
            if (EngineService.running) "② 停止执行引擎" else "② 启动执行引擎"

        refreshLogInfo()

        val ip = localIpv4()
        address.text = if (mode == EngineService.MODE_REVERSE) {
            "模式：反连 → ${EngineService.reverseAddress(this)}\n令牌：$token"
        } else {
            "模式：服务端（${BindPolicy.describe(EngineService.bindAddr(this))}）\n地址：http://$ip:$port\n令牌：$token"
        }

        modeHint.text = if (mode == EngineService.MODE_REVERSE) {
            "反连模式下，PC 端脚本访问 127.0.0.1:7912（由 hub 转给手机）"
        } else {
            "服务端模式下 PC 访问手机 IP:$port；选「仅本机」时改用 adb forward tcp:$port tcp:$port"
        }

        val shellKind = com.mobileappauto.engine.shell.ShellManager.kind()
        shellStatus.text = if (shellKind == "none") {
            "shell 通道：不可用（未装 Shizuku、无 root）。PC 有 ADB 时用编排器的 /v1/shell"
        } else {
            "shell 通道：$shellKind（设备侧）"
        }

        // 令牌：运行中锁定并展示实际生效值，停止后才允许修改
        val engineRunning = EngineService.running
        tokenInput.isEnabled = !engineRunning
        tokenInput.alpha = if (engineRunning) 0.5f else 1.0f
        if (engineRunning) {
            tokenInput.setText(EngineService.token(this))
        } else if (tokenInput.text.isNullOrBlank()) {
            tokenInput.setText(EngineService.token(this))
        }
    }

    private fun button(label: String, onClick: () -> Unit): Button =
        Button(this).apply {
            text = label
            gravity = Gravity.CENTER
            setOnClickListener { onClick() }
        }

    private fun localIpv4(): String {
        return try {
            NetworkInterface.getNetworkInterfaces().toList()
                .filter { it.isUp && !it.isLoopback }
                .flatMap { it.inetAddresses.toList() }
                .filterIsInstance<Inet4Address>()
                .firstOrNull { it.isSiteLocalAddress }
                ?.hostAddress ?: "127.0.0.1"
        } catch (t: Throwable) {
            "127.0.0.1"
        }
    }
}

