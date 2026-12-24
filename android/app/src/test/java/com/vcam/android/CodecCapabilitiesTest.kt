package com.vcam.android

import com.vcam.android.camera.CameraCapabilityProfile
import com.vcam.android.camera.CodecCapabilities
import com.vcam.android.camera.HardwareCodecInfo
import com.vcam.android.camera.RawEncoderEntry
import com.vcam.android.camera.VideoResolution
import com.vcam.android.protocol.VcamProtocol
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.charset.StandardCharsets

class CodecCapabilitiesTest {

    @Test
    fun filtersOutSoftwareEncodersAndKeepsHardwareCodecs() {
        val entries = listOf(
            RawEncoderEntry("c2.android.avc.encoder", "video/avc", false, true, 1920, 1080, false),
            RawEncoderEntry("c2.qti.avc.encoder", "video/avc", true, false, 3840, 2160, true),
            RawEncoderEntry("c2.android.hevc.encoder", "video/hevc", false, true, 1920, 1080, false),
            RawEncoderEntry("c2.qti.hevc.encoder", "video/hevc", true, false, 3840, 2160, true),
            RawEncoderEntry("c2.android.av1.encoder", "video/av01", false, true, 1920, 1080, false),
        )
        val result = CodecCapabilities.evaluateEncoderEntries(entries)
        assertEquals(listOf("h264", "hevc"), result.map { it.name })
        assertTrue(result.all { it.hwEncode && it.lowLatency })
        assertEquals(3840, result[1].maxWidth)

        // Software AV1 encoder must NEVER be promoted to hardware list
        assertFalse(result.any { it.name == "av1" })
    }

    @Test
    fun includesAv1OnlyWhenRealHardwareEncoderExists() {
        val entries = listOf(
            RawEncoderEntry("c2.vendor.avc.encoder", "video/avc", true, false, 3840, 2160, true),
            RawEncoderEntry("c2.vendor.av1.encoder", "video/av01", true, false, 3840, 2160, true),
        )
        val result = CodecCapabilities.evaluateEncoderEntries(entries)
        assertEquals(listOf("h264", "av1"), result.map { it.name })
    }

    @Test
    fun helloAndStatusSerializeCodecCapabilitiesAndMode() {
        val profile = CameraCapabilityProfile(
            resolutions = listOf(VideoResolution(1920, 1080, "1080p")),
            fpsOptions = listOf(30, 60),
            bitrateKbpsOptions = listOf(6000, 10000),
            zoomMin = 1.0f,
            zoomMax = 4.0f,
            zoomPresets = listOf(1.0f, 2.0f),
            hasFlash = true,
            fpsRanges = emptyList(),
            codecs = listOf(
                HardwareCodecInfo("h264", true, 3840, 2160, true),
                HardwareCodecInfo("hevc", true, 3840, 2160, true),
            ),
        )
        val helloJson = String(
            VcamProtocol.buildHelloPayload(
                device = "DemoPhone",
                width = 1920,
                height = 1080,
                fps = 60,
                capabilities = profile,
                codec = "hevc",
                codecMode = "manual",
            ),
            StandardCharsets.UTF_8,
        )
        assertTrue(helloJson.contains("\"codec\":\"hevc\""))
        assertTrue(helloJson.contains("\"codec_mode\":\"manual\""))
        assertTrue(helloJson.contains("\"codecs\":[{\"name\":\"h264\""))
        assertTrue(helloJson.contains("{\"name\":\"hevc\",\"hw_encode\":true"))

        val statusJson = String(
            VcamProtocol.buildStatusPayload(
                fps = 60.0,
                targetFps = 60,
                bitrateKbps = 6000,
                facing = "back",
                torch = false,
                codec = "hevc",
                codecMode = "auto",
            ),
            StandardCharsets.UTF_8,
        )
        assertTrue(statusJson.contains("\"codec\":\"hevc\""))
        assertTrue(statusJson.contains("\"codec_mode\":\"auto\""))
    }

    @Test
    fun decidesIdempotentAndBitrateOnlyStreamReconfig() {
        assertEquals(
            com.vcam.android.camera.CameraCapabilities.StreamReconfigAction.NO_OP,
            com.vcam.android.camera.CameraCapabilities.decideStreamReconfig(
                isStreaming = true,
                curWidth = 1920,
                curHeight = 1080,
                curFps = 60,
                curBitrateKbps = 12000,
                newWidth = 1920,
                newHeight = 1080,
                newFps = 60,
                newBitrateKbps = 12000,
            ),
        )
        assertEquals(
            com.vcam.android.camera.CameraCapabilities.StreamReconfigAction.BITRATE_ONLY,
            com.vcam.android.camera.CameraCapabilities.decideStreamReconfig(
                isStreaming = true,
                curWidth = 1920,
                curHeight = 1080,
                curFps = 60,
                curBitrateKbps = 12000,
                newWidth = 1920,
                newHeight = 1080,
                newFps = 60,
                newBitrateKbps = 16000,
            ),
        )
        assertEquals(
            com.vcam.android.camera.CameraCapabilities.StreamReconfigAction.FULL_RECONFIG,
            com.vcam.android.camera.CameraCapabilities.decideStreamReconfig(
                isStreaming = true,
                curWidth = 1920,
                curHeight = 1080,
                curFps = 60,
                curBitrateKbps = 12000,
                newWidth = 3840,
                newHeight = 2160,
                newFps = 60,
                newBitrateKbps = 24000,
            ),
        )
        assertEquals(
            com.vcam.android.camera.CameraCapabilities.StreamReconfigAction.FULL_RECONFIG,
            com.vcam.android.camera.CameraCapabilities.decideStreamReconfig(
                isStreaming = false,
                curWidth = 1920,
                curHeight = 1080,
                curFps = 60,
                curBitrateKbps = 12000,
                newWidth = 1920,
                newHeight = 1080,
                newFps = 60,
                newBitrateKbps = 12000,
            ),
        )
    }
}
