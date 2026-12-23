package com.vcam.android.ui

import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Pure-Kotlin geometry and center-crop transform math for zero-distortion Camera2 TextureView previews.
 * Separated from Android View APIs so pixel-aspect-ratio invariants are exhaustively verified by JUnit tests.
 */
object PreviewTransformMath {

    data class MeasureResult(val width: Int, val height: Int)

    data class ScaleTransform(
        val scaleX: Float,
        val scaleY: Float,
        val pivotX: Float,
        val pivotY: Float,
    )

    fun computeMeasureSize(
        availW: Int,
        availH: Int,
        ratioW: Int,
        ratioH: Int,
    ): MeasureResult {
        if (availW <= 0 || availH <= 0 || ratioW <= 0 || ratioH <= 0) {
            return MeasureResult(availW.coerceAtLeast(0), availH.coerceAtLeast(0))
        }
        val targetRatio = ratioW.toFloat() / ratioH.toFloat()
        val availRatio = availW.toFloat() / availH.toFloat()
        return if (availRatio > targetRatio) {
            MeasureResult((availH * targetRatio).roundToInt().coerceAtLeast(1), availH)
        } else {
            MeasureResult(availW, (availW / targetRatio).roundToInt().coerceAtLeast(1))
        }
    }

    /**
     * Computes upright display dimensions of a Camera2 SurfaceTexture buffer in a portrait-locked Activity.
     * Sensors mounted at 90 or 270 degrees swap width and height relative to the portrait window.
     */
    fun computeDisplayedBufferSize(
        bufferW: Int,
        bufferH: Int,
        sensorOrientationDeg: Int,
    ): Pair<Float, Float> {
        val norm = ((sensorOrientationDeg % 360) + 360) % 360
        return if (norm == 90 || norm == 270) {
            bufferH.toFloat() to bufferW.toFloat()
        } else {
            bufferW.toFloat() to bufferH.toFloat()
        }
    }

    /**
     * Computes center-crop Matrix scale factors so every camera pixel renders with a 1:1 aspect ratio
     * and completely fills the TextureView without stretching or black gaps.
     */
    fun computeCenterCropScale(
        viewW: Float,
        viewH: Float,
        bufferW: Int,
        bufferH: Int,
        sensorOrientationDeg: Int = 90,
    ): ScaleTransform {
        if (viewW <= 0f || viewH <= 0f || bufferW <= 0 || bufferH <= 0) {
            return ScaleTransform(1f, 1f, viewW * 0.5f, viewH * 0.5f)
        }
        val (dispW, dispH) = computeDisplayedBufferSize(bufferW, bufferH, sensorOrientationDeg)
        val bufDisplayRatio = dispW / dispH
        val viewRatio = viewW / viewH

        if (abs(viewRatio - bufDisplayRatio) <= 0.002f) {
            return ScaleTransform(1f, 1f, viewW * 0.5f, viewH * 0.5f)
        }

        val scaleX: Float
        val scaleY: Float
        if (bufDisplayRatio > viewRatio) {
            scaleX = bufDisplayRatio / viewRatio
            scaleY = 1f
        } else {
            scaleX = 1f
            scaleY = viewRatio / bufDisplayRatio
        }
        return ScaleTransform(scaleX, scaleY, viewW * 0.5f, viewH * 0.5f)
    }

    /**
     * Diagnostic invariant: computes rendered horizontal-vs-vertical pixel size ratio.
     * Must be 1.0f (within floating-point tolerance) for zero preview distortion.
     */
    fun effectivePixelAspectRatio(
        viewW: Float,
        viewH: Float,
        bufferW: Int,
        bufferH: Int,
        sensorOrientationDeg: Int,
        transform: ScaleTransform,
    ): Float {
        val (dispW, dispH) = computeDisplayedBufferSize(bufferW, bufferH, sensorOrientationDeg)
        val pxW = (viewW * transform.scaleX) / dispW
        val pxH = (viewH * transform.scaleY) / dispH
        return pxW / pxH
    }
}
