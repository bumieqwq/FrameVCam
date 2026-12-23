package com.vcam.android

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
}
