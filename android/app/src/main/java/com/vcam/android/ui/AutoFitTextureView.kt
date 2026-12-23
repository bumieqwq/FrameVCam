package com.vcam.android.ui

import android.content.Context
import android.graphics.Matrix
import android.util.AttributeSet
import android.view.TextureView
import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Aspect-ratio-preserving TextureView with explicit center-crop Matrix transform.
 * Eliminates SurfaceView setFixedSize async races and guarantees zero stretching at any resolution.
 */
class AutoFitTextureView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : TextureView(context, attrs, defStyleAttr) {

    private var ratioWidth = 9
    private var ratioHeight = 16
    private var bufferWidth = 0
    private var bufferHeight = 0

    /**
     * Set displayed upright aspect ratio (for portrait-locked Activity with 16:9 stream, pass 9, 16).
     */
    fun setAspectRatio(width: Int, height: Int) {
        if (width <= 0 || height <= 0) return
        if (ratioWidth == width && ratioHeight == height) return
        ratioWidth = width
        ratioHeight = height
        requestLayout()
    }

    /**
     * Records the exact landscape buffer size configured on SurfaceTexture (e.g. 1920x1080 or 1440x1080)
     * and applies a mathematically exact center-crop Matrix so preview pixels are never stretched.
     */
    fun setBufferSize(bufW: Int, bufH: Int) {
        if (bufW <= 0 || bufH <= 0) return
        bufferWidth = bufW
        bufferHeight = bufH
        applyBufferTransform()
    }

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        super.onSizeChanged(w, h, oldw, oldh)
        applyBufferTransform()
    }

    fun applyBufferTransform() {
        val vw = width.toFloat()
        val vh = height.toFloat()
        if (vw <= 0f || vh <= 0f || bufferWidth <= 0 || bufferHeight <= 0) return

        // On a portrait-locked Activity with a 90/270-degree camera sensor, SurfaceTexture automatically
        // rotates the landscape buffer (bufferWidth > bufferHeight) to upright (dispW = bufferHeight, dispH = bufferWidth).
        val dispW = minOf(bufferWidth, bufferHeight).toFloat()
        val dispH = maxOf(bufferWidth, bufferHeight).toFloat()
        val bufDisplayRatio = dispW / dispH
        val viewRatio = vw / vh

        val matrix = Matrix()
        if (abs(viewRatio - bufDisplayRatio) > 0.005f) {
            val scaleX: Float
            val scaleY: Float
            if (bufDisplayRatio > viewRatio) {
                scaleX = bufDisplayRatio / viewRatio
                scaleY = 1f
            } else {
                scaleX = 1f
                scaleY = viewRatio / bufDisplayRatio
            }
            matrix.setScale(scaleX, scaleY, vw * 0.5f, vh * 0.5f)
        }
        setTransform(matrix)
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
