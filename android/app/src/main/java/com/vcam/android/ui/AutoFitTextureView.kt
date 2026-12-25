package com.vcam.android.ui

import android.content.Context
import android.graphics.Matrix
import android.util.AttributeSet
import android.view.TextureView

/**
 * Aspect-ratio-preserving TextureView backed by PreviewTransformMath.
 * Re-asserts SurfaceTexture.setDefaultBufferSize() on every size/layout change so Android's
 * TextureView framework cannot clobber the Camera2 landscape buffer geometry into portrait stretching.
 * Also compensates for Activity display rotation (0/90/180/270) during landscape keyboard editing.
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
    private var sensorOrientationDeg = 90
    private var displayRotationDeg = 0

    fun setAspectRatio(width: Int, height: Int) {
        if (width <= 0 || height <= 0) return
        if (ratioWidth == width && ratioHeight == height) return
        ratioWidth = width
        ratioHeight = height
        requestLayout()
    }

    fun setSensorOrientation(orientationDeg: Int) {
        val norm = ((orientationDeg % 360) + 360) % 360
        if (sensorOrientationDeg != norm) {
            sensorOrientationDeg = norm
            applyBufferTransform()
        }
    }

    fun setDisplayRotation(rotationDeg: Int) {
        val norm = ((rotationDeg % 360) + 360) % 360
        if (displayRotationDeg != norm) {
            displayRotationDeg = norm
            applyBufferTransform()
        }
    }

    fun setBufferSize(bufW: Int, bufH: Int) {
        if (bufW <= 0 || bufH <= 0) return
        bufferWidth = bufW
        bufferHeight = bufH
        enforceSurfaceBufferSize()
        applyBufferTransform()
    }

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        super.onSizeChanged(w, h, oldw, oldh)
        // Re-assert camera buffer geometry immediately after TextureView updates its hardware layer
        enforceSurfaceBufferSize()
        applyBufferTransform()
    }

    fun enforceSurfaceBufferSize() {
        if (bufferWidth > 0 && bufferHeight > 0) {
            try {
                surfaceTexture?.setDefaultBufferSize(bufferWidth, bufferHeight)
            } catch (_: Exception) {
            }
        }
    }

    fun applyBufferTransform() {
        val vw = width.toFloat()
        val vh = height.toFloat()
        if (vw <= 0f || vh <= 0f || bufferWidth <= 0 || bufferHeight <= 0) return

        val tf = PreviewTransformMath.computeDisplayTransform(
            viewW = vw,
            viewH = vh,
            bufferW = bufferWidth,
            bufferH = bufferHeight,
            sensorOrientationDeg = sensorOrientationDeg,
            displayRotationDeg = displayRotationDeg,
        )
        val matrix = Matrix()
        if (tf.scaleX != 1f || tf.scaleY != 1f) {
            matrix.setScale(tf.scaleX, tf.scaleY, tf.pivotX, tf.pivotY)
        }
        if (tf.rotationDeg != 0f) {
            matrix.postRotate(tf.rotationDeg, tf.pivotX, tf.pivotY)
        }
        setTransform(matrix)
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        super.onMeasure(widthMeasureSpec, heightMeasureSpec)
        val availW = MeasureSpec.getSize(widthMeasureSpec)
        val availH = MeasureSpec.getSize(heightMeasureSpec)
        if (availW <= 0 || availH <= 0 || ratioWidth <= 0 || ratioHeight <= 0) return

        val m = PreviewTransformMath.computeMeasureSize(availW, availH, ratioWidth, ratioHeight)
        setMeasuredDimension(m.width, m.height)
    }
}
