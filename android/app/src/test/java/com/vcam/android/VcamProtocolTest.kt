package com.vcam.android

import com.vcam.android.protocol.VcamProtocol
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayInputStream

class VcamProtocolTest {

    @Test
    fun packAndReadFrameRoundTrip() {
        val payload = VcamProtocol.buildHelloPayload("Pixel", 1280, 720, 30, 90)
        val flags = VcamProtocol.encodeRotationFlags(90, keyframe = true)
        val packed = VcamProtocol.packFrame(VcamProtocol.MSG_HELLO, payload, flags)

        assertEquals(VcamProtocol.HEADER_SIZE + payload.size, packed.size)
        val frame = VcamProtocol.readFrame(ByteArrayInputStream(packed))
        assertNotNull(frame)
        assertEquals(VcamProtocol.MSG_HELLO, frame!!.msgType)
        assertArrayEquals(payload, frame.payload)

        val (deg, keyframe) = VcamProtocol.decodeRotationFlags(frame.flags)
        assertEquals(90, deg)
        assertTrue(keyframe)
    }

    @Test
    fun parseConnectUriSupportsQrAndPlainHostPort() {
        assertEquals(
            "192.168.1.88" to 9000,
            VcamProtocol.parseConnectUri("vcam://connect?host=192.168.1.88&port=9000"),
        )
        assertEquals(
            "10.0.0.5" to 9123,
            VcamProtocol.parseConnectUri("10.0.0.5:9123"),
        )
        assertNull(VcamProtocol.parseConnectUri("invalid-qr-content"))
        assertNull(VcamProtocol.parseConnectUri("vcam://connect?host=192.168.1.1&port=99999"))
    }
}
