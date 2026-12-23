package com.vcam.android.camera

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class HighSpeedFallbackProfileTest {

    @Test
    fun withoutHighSpeedStripsAbove60FpsAndPreservesRegularTiers() {
        val profile = CameraCapabilityProfile(
            resolutions = listOf(
                VideoResolution(1280, 720, "720p"),
                VideoResolution(1920, 1080, "1080p"),
                VideoResolution(3840, 2160, "4K"),
            ),
            fpsOptions = listOf(24, 30, 120, 240),
            fpsByResolution = mapOf(
                "1280x720" to listOf(24, 30, 120, 240),
                "1920x1080" to listOf(24, 30, 120, 240),
                "3840x2160" to listOf(24, 30),
            ),
            highSpeedFpsRangesByResolution = mapOf(
                "1280x720" to listOf(30 to 120, 120 to 120, 30 to 240, 240 to 240),
            ),
            bitrateKbpsOptions = listOf(2000, 4000, 6000, 10000),
            zoomMin = 0.6f,
            zoomMax = 10.0f,
            zoomPresets = listOf(0.6f, 1.0f, 2.0f, 3.0f),
            hasFlash = true,
            fpsRanges = emptyList(),
        )

        assertTrue(profile.requiresHighSpeedSession(1280, 720, 120))
        val downgraded = profile.withoutHighSpeed()
        assertEquals(listOf(24, 30), downgraded.fpsOptions)
        assertEquals(listOf(24, 30), downgraded.fpsForResolution(1280, 720))
        assertEquals(listOf(24, 30), downgraded.fpsForResolution(1920, 1080))
        assertTrue(downgraded.highSpeedFpsRangesByResolution.isEmpty())
        assertFalse(downgraded.requiresHighSpeedSession(1280, 720, 120))
    }

    @Test
    fun parsesExtendedRegularFpsTableFor60Fps() {
        val streamTable = intArrayOf(
            3840, 2160, 30, 60,
            3840, 2160, 60, 60,
            1920, 1080, 30, 60,
            1920, 1080, 60, 60,
            1280, 720, 60, 60,
        )
        val parsed = CameraCapabilities.parseExtendedRegularFpsTables(streamTable, null)
        assertEquals(listOf(30 to 60, 60 to 60), parsed["3840x2160"])
        assertEquals(listOf(60 to 60), parsed["1280x720"])

        val resList = listOf(
            VideoResolution(1280, 720, "720p"),
            VideoResolution(1920, 1080, "1080p"),
            VideoResolution(3840, 2160, "4K"),
        )
        val fpsMap = CameraCapabilities.buildPerResolutionFpsMap(
            resolutions = resList,
            regularAeRanges = listOf(24 to 24, 30 to 30),
            highSpeedRangesByRes = emptyMap(),
            vendorRegularRangesByRes = parsed,
            encoderMaxFpsForSize = { w, _ -> if (w >= 3840) 60 else 120 },
        )
        assertEquals(listOf(24, 30, 60), fpsMap["1280x720"])
        assertEquals(listOf(24, 30, 60), fpsMap["1920x1080"])
        assertEquals(listOf(24, 30, 60), fpsMap["3840x2160"])
    }
}
