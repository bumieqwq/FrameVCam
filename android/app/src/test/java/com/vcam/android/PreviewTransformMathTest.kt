package com.vcam.android

import com.vcam.android.ui.PreviewTransformMath
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Exhaustive zero-distortion regression tests for AutoFitTextureView math.
 * Verifies that effective rendered pixel aspect ratio == 1.000 (+/- 0.002) across all
 * resolutions, screen aspect ratios, and sensor orientations.
 */
class PreviewTransformMathTest {

    @Test
    fun pixelAspectInvariantAcrossAllCommonResolutionsAndScreens() {
        val buffers = listOf(
            848 to 480,    // 16-aligned 480p
            1280 to 720,   // 720p 16:9
            1920 to 1080,  // 1080p 16:9
            2560 to 1440,  // 2K 16:9
            3840 to 2160,  // 4K 16:9
            1440 to 1080,  // 4:3 OEM fallback preview
            720 to 480,    // 3:2 OEM preview
            640 to 480,    // VGA 4:3
        )
        val viewports = listOf(
            1080 to 2400,  // 20:9 modern flagship (Xiaomi / Pixel)
            1080 to 2340,  // 19.5:9
            1080 to 1920,  // 16:9 classic
            975 to 1733,   // emulator viewfinder stage
            1812 to 2176,  // foldable near-square inner screen
        )
        val orientations = listOf(0, 90, 180, 270)

        for ((bufW, bufH) in buffers) {
            for ((availW, availH) in viewports) {
                for (orient in orientations) {
                    val m = PreviewTransformMath.computeMeasureSize(availW, availH, 9, 16)
                    val tf = PreviewTransformMath.computeCenterCropScale(
                        viewW = m.width.toFloat(),
                        viewH = m.height.toFloat(),
                        bufferW = bufW,
                        bufferH = bufH,
                        sensorOrientationDeg = orient,
                    )
                    val effRatio = PreviewTransformMath.effectivePixelAspectRatio(
                        viewW = m.width.toFloat(),
                        viewH = m.height.toFloat(),
                        bufferW = bufW,
                        bufferH = bufH,
                        sensorOrientationDeg = orient,
                        transform = tf,
                    )
                    assertEquals(
                        "Distortion detected for buf=${bufW}x${bufH}, view=${m.width}x${m.height}, orient=$orient",
                        1.0f,
                        effRatio,
                        0.003f,
                    )
                    assertTrue("Center-crop scaleX must be >= 1.0", tf.scaleX >= 0.999f)
                    assertTrue("Center-crop scaleY must be >= 1.0", tf.scaleY >= 0.999f)
                }
            }
        }
    }

    @Test
    fun exact16x9PortraitBufferUsesIdentityScale() {
        val m = PreviewTransformMath.computeMeasureSize(1080, 2000, 9, 16)
        assertEquals(1080, m.width)
        assertEquals(1920, m.height)
        val tf = PreviewTransformMath.computeCenterCropScale(
            viewW = m.width.toFloat(),
            viewH = m.height.toFloat(),
            bufferW = 1920,
            bufferH = 1080,
            sensorOrientationDeg = 90,
        )
        assertEquals(1.0f, tf.scaleX, 0.001f)
        assertEquals(1.0f, tf.scaleY, 0.001f)
    }

    @Test
    fun sensor4x3BufferOn9x16ViewExpandsHorizontallyNotVertically() {
        val tf = PreviewTransformMath.computeCenterCropScale(
            viewW = 900f,
            viewH = 1600f,
            bufferW = 1440,
            bufferH = 1080,
            sensorOrientationDeg = 90,
        )
        // Upright 4:3 (0.75) is wider than 9:16 (0.5625) by 4/3 = 1.3333
        assertEquals(4f / 3f, tf.scaleX, 0.002f)
        assertEquals(1.0f, tf.scaleY, 0.001f)
    }

    @Test
    fun displayTransformPreservesPixelAspectAcrossAllFourDisplayRotations() {
        val buffers = listOf(
            1280 to 720,
            1920 to 1080,
            3840 to 2160,
            1440 to 1080,
        )
        val displayRotations = listOf(0, 90, 180, 270)
        val sensorOrientations = listOf(90, 270)

        for ((bufW, bufH) in buffers) {
            for (sensorOrient in sensorOrientations) {
                for (dispRot in displayRotations) {
                    val isLand = (dispRot == 90 || dispRot == 270)
                    val availW = if (isLand) 2400 else 1080
                    val availH = if (isLand) 1080 else 2400
                    val ratioW = if (isLand) 16 else 9
                    val ratioH = if (isLand) 9 else 16

                    val m = PreviewTransformMath.computeMeasureSize(availW, availH, ratioW, ratioH)
                    val tf = PreviewTransformMath.computeDisplayTransform(
                        viewW = m.width.toFloat(),
                        viewH = m.height.toFloat(),
                        bufferW = bufW,
                        bufferH = bufH,
                        sensorOrientationDeg = sensorOrient,
                        displayRotationDeg = dispRot,
                    )
                    val effRatio = PreviewTransformMath.effectiveDisplayPixelAspectRatio(
                        viewW = m.width.toFloat(),
                        viewH = m.height.toFloat(),
                        bufferW = bufW,
                        bufferH = bufH,
                        sensorOrientationDeg = sensorOrient,
                        displayRotationDeg = dispRot,
                        transform = tf,
                    )
                    assertEquals(
                        "Distortion for buf=${bufW}x${bufH} sensor=$sensorOrient dispRot=$dispRot view=${m.width}x${m.height}",
                        1.0f,
                        effRatio,
                        0.003f,
                    )
                    val expectedRot = when (dispRot) {
                        90 -> -90f
                        180 -> 180f
                        270 -> 90f
                        else -> 0f
                    }
                    assertEquals(expectedRot, tf.rotationDeg, 0.01f)
                }
            }
        }
    }
}
