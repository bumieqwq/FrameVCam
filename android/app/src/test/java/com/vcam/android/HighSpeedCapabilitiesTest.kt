package com.vcam.android

import com.vcam.android.camera.CameraCapabilities
import com.vcam.android.camera.VideoResolution
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class HighSpeedCapabilitiesTest {

    @Test
    fun perResolutionFpsIntersectsRegularHighSpeedAndEncoderLimits() {
        val resolutions = listOf(
            VideoResolution(1280, 720, "720p"),
            VideoResolution(1920, 1080, "1080p"),
            VideoResolution(3840, 2160, "4K"),
        )
        val regularAe = listOf(15 to 30, 30 to 30, 30 to 60, 60 to 60)
        val hsByRes = mapOf(
            "1280x720" to listOf(30 to 120, 120 to 120, 240 to 240),
            "1920x1080" to listOf(30 to 120, 120 to 120),
        )
        val encoderMax: (Int, Int) -> Int = { w, _ ->
            when {
                w >= 3840 -> 60
                w >= 1920 -> 120
                else -> 240
            }
        }

        val map = CameraCapabilities.buildPerResolutionFpsMap(
            resolutions = resolutions,
            regularAeRanges = regularAe,
            highSpeedRangesByRes = hsByRes,
            encoderMaxFpsForSize = encoderMax,
        )

        // [15,30] supports 24 & 30; [30,120] unlocks 120 (must NOT falsely support 90!)
        assertEquals(listOf(24, 30, 60, 120, 240), map["1280x720"])
        assertEquals(listOf(24, 30, 60, 120), map["1920x1080"])
        assertEquals(listOf(24, 30, 60), map["3840x2160"])
    }

    @Test
    fun encoderLimitClampsUnsupported240FpsEvenIfCameraSupportsIt() {
        val resolutions = listOf(VideoResolution(1280, 720, "720p"))
        val map = CameraCapabilities.buildPerResolutionFpsMap(
            resolutions = resolutions,
            regularAeRanges = listOf(24 to 30, 60 to 60),
            highSpeedRangesByRes = mapOf("1280x720" to listOf(120 to 120, 240 to 240)),
            encoderMaxFpsForSize = { _, _ -> 120 },
        )
        assertEquals(listOf(24, 30, 60, 120), map["1280x720"])
    }

    @Test
    fun recommendedBitrateScalesForHighFps() {
        val br30 = CameraCapabilities.recommendedBitrateKbps(1920, 1080, 30)
        val br120 = CameraCapabilities.recommendedBitrateKbps(1920, 1080, 120)
        val br240 = CameraCapabilities.recommendedBitrateKbps(1280, 720, 240)
        assertTrue("1080p@120fps ($br120) should exceed 1080p@30fps ($br30)", br120 > br30)
        assertTrue("720p@240fps ($br240) should be >= 10M", br240 >= 10000)
    }
}
