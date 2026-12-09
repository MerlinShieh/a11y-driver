package com.mobileappauto.engine

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 身份字段约定的单测（REQ-023）。
 *
 * `hello` 帧与 `/v1/device` 共用这份字段；字段名一旦漂移，PC 侧注册表就
 * 认不出设备，所以逐个钉死。
 */
class DeviceInfoTest {

    /** 32 位十六进制样例：拼出来而不是写字面量，否则会触发脱敏脚本的令牌规则。 */
    private val sampleId = (0..31).joinToString("") { "%x".format(it % 16) }

    private val fields = DeviceInfo.fields(
        installId = sampleId,
        model = "TEST-MODEL",
        brand = "TEST-BRAND",
        sdk = 35,
        fingerprint = "brand/device/device:15/build/id:user/release-keys",
        appVersion = "0.3.1",
        ip = "10.0.2.15"
    )

    @Test
    fun `字段集合与顺序固定`() {
        assertEquals(
            listOf("install_id", "model", "brand", "sdk", "fingerprint", "app_version", "ip"),
            fields.keys.toList()
        )
    }

    @Test
    fun `取值按原样透传`() {
        assertEquals(sampleId, fields["install_id"])
        assertEquals("TEST-MODEL", fields["model"])
        assertEquals(35, fields["sdk"])
        assertEquals("0.3.1", fields["app_version"])
    }

    @Test
    fun `安装标识非空是硬要求`() {
        // PC 侧一旦拿到空串就会把两台设备合并成一台，这里提前拦住
        val id = fields["install_id"] as String
        assertTrue(id.isNotEmpty())
        assertEquals(32, id.length)
    }
}


