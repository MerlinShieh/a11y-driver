package com.mobileappauto.engine

import org.junit.Assert.assertEquals
import org.junit.Test

/** 监听地址收敛（复查报告 S3）：只允许"全部网卡"与"仅本机"两种取值。 */
class BindPolicyTest {

    @Test
    fun `默认与未知取值都回落到全部网卡`() {
        assertEquals(BindPolicy.ALL, BindPolicy.normalize(null))
        assertEquals(BindPolicy.ALL, BindPolicy.normalize(""))
        assertEquals(BindPolicy.ALL, BindPolicy.normalize("   "))
        assertEquals(BindPolicy.ALL, BindPolicy.normalize("0.0.0.0"))
        assertEquals(BindPolicy.ALL, BindPolicy.normalize("192.0.2.10"))
        assertEquals(BindPolicy.ALL, BindPolicy.normalize("localhost"))
        assertEquals(BindPolicy.ALL, BindPolicy.normalize("::1"))
    }

    @Test
    fun `只有精确的本机回环才收紧监听`() {
        assertEquals(BindPolicy.LOOPBACK, BindPolicy.normalize("127.0.0.1"))
        assertEquals(BindPolicy.LOOPBACK, BindPolicy.normalize(" 127.0.0.1 "))
        // 容易看错的近似值不能放过
        assertEquals(BindPolicy.ALL, BindPolicy.normalize("127.0.0.10"))
        assertEquals(BindPolicy.ALL, BindPolicy.normalize("127.1"))
    }

    @Test
    fun `引擎没运行时改监听地址不会重启它`() {
        // 二次复核 R3：曾出现"点 仅本机 就把已停止的引擎拉起来"
        assertEquals(false, BindPolicy.shouldRestart(false, BindPolicy.ALL, BindPolicy.LOOPBACK))
        assertEquals(false, BindPolicy.shouldRestart(false, BindPolicy.LOOPBACK, BindPolicy.ALL))
    }

    @Test
    fun `值没变时不重启免得白断一次`() {
        assertEquals(false, BindPolicy.shouldRestart(true, BindPolicy.LOOPBACK, BindPolicy.LOOPBACK))
        assertEquals(false, BindPolicy.shouldRestart(true, BindPolicy.ALL, "0.0.0.0"))
    }

    @Test
    fun `运行中切换才真的重启`() {
        assertEquals(true, BindPolicy.shouldRestart(true, BindPolicy.ALL, BindPolicy.LOOPBACK))
        assertEquals(true, BindPolicy.shouldRestart(true, BindPolicy.LOOPBACK, BindPolicy.ALL))
        // 非法值等价于"全部网络"，从仅本机切过去也算一次真实变更
        assertEquals(true, BindPolicy.shouldRestart(true, BindPolicy.LOOPBACK, "192.0.2.10"))
    }

    @Test
    fun `界面说明随取值变化`() {
        assertEquals("全部网络（局域网可访问）", BindPolicy.describe(BindPolicy.ALL))
        assertEquals("仅本机（用 adb forward 访问）", BindPolicy.describe(BindPolicy.LOOPBACK))
        // 非法值不显示成"仅本机"，避免误导
        assertEquals("全部网络（局域网可访问）", BindPolicy.describe("198.51.100.7"))
    }
}
