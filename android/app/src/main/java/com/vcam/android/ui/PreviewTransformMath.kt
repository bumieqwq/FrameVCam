package com.vcam.android.ui

import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Pure-Kotlin geometry and center-crop transform math for zero-distortion Camera2 TextureView previews.
 * Supports both portrait-locked mode (displayRotationDeg = 0) and dynamic window rotations (0/90/180/270)
 * used during upright landscape soft-keyboard input.
 */
object PreviewTransformMath {

    data class MeasureResult(val width: Int, val height: Int)

    data class ScaleTransform(
        val scaleX: Float,
        val scaleY: Float,
        val pivotX: Float,
        val pivotY: Float,
    )

    data class DisplayTransform(
        val scaleX: Float,
        val scaleY: Float,
        val rotationDeg: Float,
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
     * and completely fills the TextureView without stretching or black gaps (displayRotationDeg = 0).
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
     * Computes full TextureView transform (pre-rotation scale + counter-rotation) for any Activity
     * window rotation (0 / 90 / 180 / 270) so camera pixels remain upright and 1:1 undistorted.
     */
    fun computeDisplayTransform(
        viewW: Float,
        viewH: Float,
        bufferW: Int,
        bufferH: Int,
        sensorOrientationDeg: Int = 90,
        displayRotationDeg: Int = 0,
    ): DisplayTransform {
        val cx = viewW * 0.5f
        val cy = viewH * 0.5f
        if (viewW <= 0f || viewH <= 0f || bufferW <= 0 || bufferH <= 0) {
            return DisplayTransform(1f, 1f, 0f, cx, cy)
        }
        val dispRot = ((displayRotationDeg % 360) + 360) % 360
        if (dispRot == 0) {
            val st = computeCenterCropScale(viewW, viewH, bufferW, bufferH, sensorOrientationDeg)
            return DisplayTransform(st.scaleX, st.scaleY, 0f, st.pivotX, st.pivotY)
        }
        if (dispRot == 180) {
            val st = computeCenterCropScale(viewW, viewH, bufferW, bufferH, sensorOrientationDeg)
            return DisplayTransform(st.scaleX, st.scaleY, 180f, st.pivotX, st.pivotY)
        }

        // For 90 / 270 deg window rotations, TextureView pre-fills [0..viewW, 0..viewH] with the
        // natural-portrait image before applying our Matrix. Scale first into upright proportions,
        // then postRotate(-90) for ROTATION_90 or postRotate(+90) for ROTATION_270.
        val (baseDispW, baseDispH) = computeDisplayedBufferSize(bufferW, bufferH, sensorOrientationDeg)
        val rotDispW = baseDispH
        val rotDispH = baseDispW
        val coverScale = maxOf(viewW / rotDispW, viewH / rotDispH)
        val preScaleX = (rotDispH * coverScale) / viewW
        val preScaleY = (rotDispW * coverScale) / viewH
        val rotDeg = if (dispRot == 90) -90f else 90f
        return DisplayTransform(preScaleX, preScaleY, rotDeg, cx, cy)
    }

    /**
     * Diagnostic invariant: computes rendered horizontal-vs-vertical pixel size ratio (displayRotationDeg = 0).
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

    /**
     * Diagnostic invariant for arbitrary displayRotationDeg (0 / 90 / 180 / 270).
     */
    fun effectiveDisplayPixelAspectRatio(
        viewW: Float,
        viewH: Float,
        bufferW: Int,
        bufferH: Int,
        sensorOrientationDeg: Int,
        displayRotationDeg: Int,
        transform: DisplayTransform,
    ): Float {
        val (baseDispW, baseDispH) = computeDisplayedBufferSize(bufferW, bufferH, sensorOrientationDeg)
        val dispRot = ((displayRotationDeg % 360) + 360) % 360
        return if (dispRot == 90 || dispRot == 270) {
            val renderedW = viewH * transform.scaleY
            val renderedH = viewW * transform.scaleX
            val pxW = renderedW / baseDispH
            val pxH = renderedH / baseDispW
            pxW / pxH
        } else {
            val pxW = (viewW * transform.scaleX) / baseDispW
            val pxH = (viewH * transform.scaleY) / baseDispH
            pxW / pxH
        }
    }
}
