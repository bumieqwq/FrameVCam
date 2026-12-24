package com.vcam.android

import com.vcam.android.camera.CameraCapabilities
import com.vcam.android.net.AdaptiveBitrateController
import com.vcam.android.protocol.UdpPacketizer
import com.vcam.android.protocol.VcamProtocol
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class UdpAndAbrTest {

    @Test
    fun udpFragmentAndReassembleLargeKeyframe() {
        val original = ByteArray(15_432) { i -> (i * 31 + 7).toByte() }
        val flags = VcamProtocol.encodeRotationFlags(90, keyframe = true)
        val frags = UdpPacketizer.fragmentFrame(
            sessionId = 0x1A2B,
            frameSeq = 42,
            flags = flags,
            payload = original,
        )
        assertTrue(frags.size > 10)
        assertTrue(frags.all { it.size <= UdpPacketizer.HEADER_SIZE + UdpPacketizer.MAX_FRAGMENT_PAYLOAD })

        val reassembled = ByteArray(original.size)
        var offset = 0
        for ((idx, pkt) in frags.withIndex()) {
            val parsed = UdpPacketizer.parseDatagram(pkt)
            assertNotNull(parsed)
            assertEquals(0x1A2B, parsed!!.sessionId)
            assertEquals(42, parsed.frameSeq)
            assertEquals(idx, parsed.fragIdx)
            assertEquals(frags.size, parsed.fragCnt)
            assertEquals(flags, parsed.flags)
            System.arraycopy(parsed.payload, 0, reassembled, offset, parsed.payload.size)
            offset += parsed.payload.size
        }
        assertArrayEquals(original, reassembled)
    }

    @Test
    fun udpProbeRoundtripAndInvalidPacketRejected() {
        val probe = UdpPacketizer.packProbe(sessionId = 999, token = 123456)
        val parsed = UdpPacketizer.parseDatagram(probe)
        assertNotNull(parsed)
        assertTrue(parsed!!.isProbe)
        assertEquals(999, parsed.sessionId)
        assertEquals(123456, parsed.frameSeq)
        assertNull(UdpPacketizer.parseDatagram(byteArrayOf(0, 1, 2, 3)))
    }

    @Test
    fun abrReducesOnCongestionAndRecoversSmoothly() {
        val abr = AdaptiveBitrateController(minBitrateKbps = 1000, maxBitrateKbps = 6000, initialBitrateKbps = 6000)

        // Mild congestion drops bitrate immediately
        val dropped = abr.onMetrics(rttMs = 110, lossPct = 3.0, queueFillRatio = 0.2, nowMs = 2000L)
        assertNotNull(dropped)
        assertTrue(dropped!! < 6000)

        // Cooldown prevents oscillation inside 1.5s
        assertNull(abr.onMetrics(rttMs = 180, lossPct = 8.0, queueFillRatio = 0.9, nowMs = 2500L))

        // Severe congestion drops further
        val severe = abr.onMetrics(rttMs = 200, lossPct = 9.0, queueFillRatio = 0.85, nowMs = 4000L)
        assertNotNull(severe)
        assertTrue(severe!! < dropped)

        // Healthy ticks probe upward after 2 consecutive clean windows
        assertNull(abr.onMetrics(rttMs = 12, lossPct = 0.0, queueFillRatio = 0.05, nowMs = 6000L))
        val recovered = abr.onMetrics(rttMs = 12, lossPct = 0.0, queueFillRatio = 0.05, nowMs = 8000L)
        assertNotNull(recovered)
        assertTrue(recovered!! > severe)
    }

    @Test
    fun bitrateClampAcceptsFullStandardRangeIncluding40Mbps() {
        assertEquals(40000, CameraCapabilities.MAX_BITRATE_KBPS)
        for (option in CameraCapabilities.STANDARD_BITRATES_KBPS) {
            assertEquals(option, CameraCapabilities.clampBitrateKbps(option))
        }
        // Regression: 40M must not be clamped down to 30M
        assertEquals(40000, CameraCapabilities.clampBitrateKbps(40000))
        // Bounds enforcement
        assertEquals(CameraCapabilities.MIN_BITRATE_KBPS, CameraCapabilities.clampBitrateKbps(100))
        assertEquals(CameraCapabilities.MAX_BITRATE_KBPS, CameraCapabilities.clampBitrateKbps(100000))
    }

    @Test
    fun resolveBitrateOnSpecChangePreservesManual40MbpsAndAutoRecommends() {
        // Manual mode preserves 40M when switching resolution or FPS
        assertEquals(
            40000,
            CameraCapabilities.resolveBitrateOnSpecChange(
                bitrateMode = "manual",
                currentBitrateKbps = 40000,
                width = 3840,
                height = 2160,
                fps = 60,
            ),
        )
        assertEquals(
            40000,
            CameraCapabilities.resolveBitrateOnSpecChange(
                bitrateMode = "manual",
                currentBitrateKbps = 40000,
                width = 1920,
                height = 1080,
                fps = 30,
            ),
        )
        // Auto mode picks recommended bitrate for the new spec
        val rec4k60 = CameraCapabilities.recommendedBitrateKbps(3840, 2160, 60)
        assertEquals(
            rec4k60,
            CameraCapabilities.resolveBitrateOnSpecChange(
                bitrateMode = "auto",
                currentBitrateKbps = 40000,
                width = 3840,
                height = 2160,
                fps = 60,
            ),
        )
    }

    @Test
    fun abrSupports40MbpsCeilingAndRecoversPromptly() {
        val abr = AdaptiveBitrateController(minBitrateKbps = 4000, maxBitrateKbps = 40000, initialBitrateKbps = 40000)
        assertEquals(40000, abr.currentBitrateKbps)

        // Congestion drops bitrate below 40M
        val dropped = abr.onMetrics(rttMs = 180, lossPct = 6.0, queueFillRatio = 0.85, nowMs = 2000L)
        assertNotNull(dropped)
        assertTrue(dropped!! < 40000)

        // Repeated healthy ticks recover smoothly all the way back to 40M (never capped at 30M)
        var now = 4000L
        var stepCount = 0
        while (abr.currentBitrateKbps < 40000 && stepCount < 20) {
            abr.onMetrics(rttMs = 10, lossPct = 0.0, queueFillRatio = 0.02, nowMs = now)
            now += 2000L
            stepCount += 1
        }
        assertEquals(40000, abr.currentBitrateKbps)
        // Scaled step (up to 40000/8 = 5000 kbps per window) should recover well within 15 ticks
        assertTrue("Expected prompt recovery back to 40M, took $stepCount ticks", stepCount <= 15)
    }
}
