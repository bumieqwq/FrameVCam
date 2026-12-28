package com.vcam.android

import com.vcam.android.camera.CameraCapabilities
import com.vcam.android.camera.CameraCapabilityProfile
import com.vcam.android.camera.DeviceOrientationTracker
import com.vcam.android.camera.H264Encoder
import com.vcam.android.camera.VideoResolution
import com.vcam.android.net.StreamClient
import com.vcam.android.protocol.VcamProtocol
import com.vcam.android.ui.ZoomArcDialView
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayInputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.charset.StandardCharsets

class VcamProtocolTest {

    @Test
    fun packAndReadFrameRoundTripWithCapabilities() {
        val profile = CameraCapabilityProfile(
            resolutions = listOf(
                VideoResolution(1280, 720, "720p"),
                VideoResolution(1920, 1080, "1080p"),
                VideoResolution(3840, 2160, "4K"),
            ),
            fpsOptions = listOf(24, 30, 60),
            bitrateKbpsOptions = listOf(4000, 10000, 20000),
            zoomMin = 0.6f,
            zoomMax = 10.0f,
            zoomPresets = listOf(0.6f, 1.0f, 2.0f, 3.0f),
            hasFlash = true,
            fpsRanges = emptyList(),
        )
        val payload = VcamProtocol.buildHelloPayload(
            device = "Android Phone",
            width = 1920,
            height = 1080,
            fps = 60,
            bitrateKbps = 10000,
            rotation = 90,
            rotationMode = "auto",
            facing = "back",
            torch = false,
            zoom = 0.6f,
            capabilities = profile,
        )
        val jsonStr = String(payload, StandardCharsets.UTF_8)
        assertTrue(jsonStr.contains("\"capabilities\""))
        assertTrue(jsonStr.contains("[3840,2160]"))
        assertTrue(jsonStr.contains("\"rotation_mode\":\"auto\""))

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

    @Test
    fun orientationHysteresisAndAutoStreamRotationMath() {
        // Hysteresis prevents jitter near 45 degrees (threshold 45 + 8 = 53 deg)
        assertEquals(0, DeviceOrientationTracker.quantizeWithHysteresis(50, previousBucket = 0))
        assertEquals(90, DeviceOrientationTracker.quantizeWithHysteresis(65, previousBucket = 0))
        assertEquals(270, DeviceOrientationTracker.quantizeWithHysteresis(285, previousBucket = 0))

        // Direct gravity vector detection works even when phone is tilted nearly flat (desk angle)
        assertEquals(0, DeviceOrientationTracker.computeBucketFromGravity(0f, 9.8f, 0))
        assertEquals(270, DeviceOrientationTracker.computeBucketFromGravity(9.8f, 0f, 0))
        assertEquals(270, DeviceOrientationTracker.computeBucketFromGravity(4.5f, 0f, 0)) // desk-tilted!
        assertEquals(90, DeviceOrientationTracker.computeBucketFromGravity(-9.8f, 0f, 0))
        assertNull(DeviceOrientationTracker.computeBucketFromGravity(0.5f, 0.5f, 0)) // completely flat

        // Back camera (sensor 90): portrait -> 90 CW, landscape-left (tilt 270) -> 0 CW
        assertEquals(90, DeviceOrientationTracker.computeAutoStreamRotation(90, 0, isFrontCamera = false))
        assertEquals(0, DeviceOrientationTracker.computeAutoStreamRotation(90, 270, isFrontCamera = false))
        assertEquals(180, DeviceOrientationTracker.computeAutoStreamRotation(90, 90, isFrontCamera = false))

        // Front camera (sensor 270): portrait -> 270 CW, landscape-left (tilt 270) -> 0 CW
        assertEquals(270, DeviceOrientationTracker.computeAutoStreamRotation(270, 0, isFrontCamera = true))
        assertEquals(0, DeviceOrientationTracker.computeAutoStreamRotation(270, 270, isFrontCamera = true))

        // UI icon rotation
        assertEquals(90f, DeviceOrientationTracker.computeUiIconRotation(270), 0.01f)
        assertEquals(270f, DeviceOrientationTracker.computeUiIconRotation(90), 0.01f)
    }

    @Test
    fun capabilitiesSelectsHighFpsAndUltraWideZoom() {
        val fps = CameraCapabilities.selectSupportedFps(listOf(15 to 30, 30 to 30, 30 to 60, 60 to 60))
        assertEquals(listOf(24, 30, 60), fps)

        val zoomPresets = CameraCapabilities.buildZoomPresets(0.6f, 10.0f)
        assertEquals(listOf(0.6f, 1.0f, 2.0f, 3.0f), zoomPresets)

        assertEquals(16000, CameraCapabilities.recommendedBitrateKbps(3840, 2160, 30))
        assertEquals(10000, CameraCapabilities.recommendedBitrateKbps(1920, 1080, 60))
    }

    @Test
    fun protocolResyncsAfterGarbageBytesAndFragmentedStream() {
        val valid = VcamProtocol.packFrame(
            VcamProtocol.MSG_CONTROL,
            """{"cmd":"set_zoom","ratio":4.8}""".toByteArray(StandardCharsets.UTF_8),
        )
        val corruptedPrefix = byteArrayOf(0x11, 0x22, 'V'.code.toByte(), 0x33, 0x44)
        val combined = corruptedPrefix + valid

        // Feed 3 bytes at a time via StreamFrameReader (simulates TCP fragmentation + timeouts)
        val reader = VcamProtocol.StreamFrameReader()
        val parsed = mutableListOf<VcamProtocol.Frame>()
        var offset = 0
        while (offset < combined.size) {
            val end = minOf(offset + 3, combined.size)
            parsed.addAll(reader.feed(combined.copyOfRange(offset, end)))
            offset = end
        }
        assertEquals(1, parsed.size)
        assertEquals(VcamProtocol.MSG_CONTROL, parsed[0].msgType)

        // Logarithmic zoom mapping roundtrip across 0.6x..70x
        for (z in listOf(0.6f, 1.0f, 2.0f, 4.8f, 12.8f, 70.0f)) {
            val norm = ZoomArcDialView.zoomToNormalized(z, 0.6f, 70.0f)
            val back = ZoomArcDialView.normalizedToZoom(norm, 0.6f, 70.0f)
            assertEquals(z, back, 0.08f)
        }

        // Heartbeat 8-byte timestamp RTT roundtrip + STATUS rtt_ms / loss_pct serialization
        val ts = 1798012345678L
        val hb = VcamProtocol.packHeartbeat(ts)
        val hbFrame = VcamProtocol.readFrame(ByteArrayInputStream(hb))
        assertNotNull(hbFrame)
        assertEquals(VcamProtocol.MSG_HEARTBEAT, hbFrame!!.msgType)
        assertEquals(ts, VcamProtocol.parseHeartbeatTimestamp(hbFrame.payload))

        val stJson = String(
            VcamProtocol.buildStatusPayload(
                fps = 29.5,
                targetFps = 30,
                bitrateKbps = 6000,
                facing = "back",
                torch = false,
                zoom = 2.0f,
                rotationMode = "auto",
                rotation = 90,
                width = 1920,
                height = 1080,
                rttMs = 15,
                lossPct = 0.5,
            ),
            StandardCharsets.UTF_8,
        )
        assertTrue(stJson.contains("\"rtt_ms\":15"))
        assertTrue(stJson.contains("\"loss_pct\":0.5"))
    }

    @Test
    fun v1xHeartbeatEchoTelemetryAndLoopbackAndKeyPrefixHelpers() {
        val ts = 1798012345678L
        val legacy8 = ByteBuffer.allocate(8).order(ByteOrder.BIG_ENDIAN).putLong(ts).array()
        val legacyEcho = VcamProtocol.parseHeartbeatEcho(legacy8)
        assertNotNull(legacyEcho)
        assertEquals(ts, legacyEcho!!.sentTimestampMs)
        assertNull(legacyEcho.rxLossPct)
        assertNull(legacyEcho.rxFps)

        val extended12 = ByteBuffer.allocate(12).order(ByteOrder.BIG_ENDIAN)
            .putLong(ts)
            .putShort(42) // 4.2% loss
            .putShort(599) // 59.9 fps
            .array()
        val extEcho = VcamProtocol.parseHeartbeatEcho(extended12)
        assertNotNull(extEcho)
        assertEquals(ts, extEcho!!.sentTimestampMs)
        assertEquals(4.2, extEcho.rxLossPct!!, 0.01)
        assertEquals(59.9, extEcho.rxFps!!, 0.01)

        assertTrue(StreamClient.isLoopbackHost("127.0.0.1"))
        assertTrue(StreamClient.isLoopbackHost("localhost"))
        assertFalse(StreamClient.isLoopbackHost("192.168.1.50"))

        val sps = byteArrayOf(0, 0, 0, 1, 0x67, 0x42)
        val idrWithSps = sps + byteArrayOf(0, 0, 0, 1, 0x65, 0x01)
        val idrOnly = byteArrayOf(0, 0, 0, 1, 0x65, 0x01)
        assertTrue(H264Encoder.startsWithBytes(idrWithSps, sps))
        assertFalse(H264Encoder.startsWithBytes(idrOnly, sps))
    }

    @Test
    fun parseConnectTargetSupportsIpv6AndV2SecurityParams() {
        val ipv6Plain = VcamProtocol.parseConnectTarget("[fd7a:115c:a1e0::10]:9000")
        assertNotNull(ipv6Plain)
        assertEquals("fd7a:115c:a1e0::10", ipv6Plain!!.host)
        assertEquals(9000, ipv6Plain.port)
        assertEquals(1, ipv6Plain.version)

        assertNull(VcamProtocol.parseConnectTarget("fd7a:115c:a1e0::10"))

        val v2Qr = VcamProtocol.parseConnectTarget(
            "vcam://connect?v=2&host=fd7a%3A115c%3Aa1e0%3A%3A10&port=9443&fp=FpHash_12345&tok=PairTok_9876",
        )
        assertNotNull(v2Qr)
        assertEquals("fd7a:115c:a1e0::10", v2Qr!!.host)
        assertEquals(9443, v2Qr.port)
        assertEquals(2, v2Qr.version)
        assertEquals("FpHash_12345", v2Qr.fingerprint)
        assertEquals("PairTok_9876", v2Qr.token)

        assertTrue(StreamClient.isLoopbackHost("::1"))
        assertTrue(StreamClient.isLoopbackHost("[::1]"))
    }
}
