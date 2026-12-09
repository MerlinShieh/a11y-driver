package com.mobileappauto.engine

import android.app.Application

/**
 * 应用入口：只做两件"必须最早执行"的事。
 *
 * 1. 初始化日志（越早越好，之后任何组件出问题都能落盘）；
 * 2. 装上未捕获异常处理器——否则崩溃时日志里一个字都没有，
 *    用户只能报"闪退了"，我们什么也查不到。
 */
class EngineApp : Application() {

    override fun onCreate() {
        super.onCreate()
        Logx.init(this)
        DeviceInfo.init(this)
        installCrashHandler()
        Logx.i("App", "进程启动 pid=${android.os.Process.myPid()}")
    }

    private fun installCrashHandler() {
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, throwable ->
            // 注意：这里不能再抛异常，否则会二次崩溃
            try {
                Logx.formatCrash(thread.name ?: "unknown", throwable).forEach { line ->
                    Logx.e("Crash", line)
                }
            } catch (t: Throwable) {
                // 写日志失败也不能挡住系统原有的崩溃流程
            }
            previous?.uncaughtException(thread, throwable)
        }
    }
}
