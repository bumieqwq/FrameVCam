package com.vcam.android.ui

import android.content.Context
import android.util.AttributeSet
import android.view.SurfaceView
import kotlin.math.roundToInt

/**
 * Aspect-ratio-preserving SurfaceView that centers the camera preview without stretching.
 */
class AutoFitSurfaceView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : SurfaceView(context, attrs, defStyleAttr) {

    private var ratioWidth = 9
    private var ratioHeight = 16

    /**
     * Set displayed upright aspect ratio (for portrait-locked Activity with 16:9 sensor, pass 9, 16).
     */
    fun setAspectRatio(width: Int, height: Int) {
        if (width <= 0 || height <= 0) return
        if (ratioWidth == width && ratioHeight == height) return
        ratioWidth = width
        ratioHeight = height
        requestLayout()
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        super.onMeasure(widthMeasureSpec, heightMeasureSpec)
        val availW = MeasureSpec.getSize(widthMeasureSpec)
        val availH = MeasureSpec.getSize(heightMeasureSpec)
        if (availW <= 0 || availH <= 0 || ratioWidth <= 0 || ratioHeight <= 0) {
            return
        }

        val targetRatio = ratioWidth.toFloat() / ratioHeight.toFloat()
        val availRatio = availW.toFloat() / availH.toFloat()

        val measuredW: Int
        val measuredH: Int
        if (availRatio > targetRatio) {
            measuredH = availH
            measuredW = (availH * targetRatio).roundToInt()
        } else {
            measuredW = availW
            measuredH = (availW / targetRatio).roundToInt()
        }
        setMeasuredDimension(measuredW, measuredH)
    }
}
