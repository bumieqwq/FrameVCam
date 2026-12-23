package com.vcam.android.ui

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.util.AttributeSet
import android.view.View
import android.view.animation.DecelerateInterpolator

/**
 * Minimal system-camera style corner brackets and animated yellow tap-to-focus reticle.
 */
class ViewfinderOverlayView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : View(context, attrs, defStyleAttr) {

    private val density = resources.displayMetrics.density

    private val bracketPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(120, 255, 255, 255)
        strokeWidth = 1.5f * density
        style = Paint.Style.STROKE
    }

    private val focusPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#FACC15")
        strokeWidth = 2f * density
        style = Paint.Style.STROKE
    }

    private var focusX = -1f
    private var focusY = -1f
    private var focusAlpha = 0f
    private var focusScale = 1f
    private var focusAnim: ValueAnimator? = null

    fun showFocusAt(x: Float, y: Float) {
        focusX = x
        focusY = y
        focusAnim?.cancel()
        focusAnim = ValueAnimator.ofFloat(0f, 1f).apply {
            duration = 900L
            interpolator = DecelerateInterpolator()
            addUpdateListener { anim ->
                val t = anim.animatedValue as Float
                focusScale = if (t < 0.25f) 1.35f - (t / 0.25f) * 0.35f else 1.0f
                focusAlpha = when {
                    t < 0.15f -> t / 0.15f
                    t < 0.75f -> 1f
                    else -> (1f - t) / 0.25f
                }
                invalidate()
            }
            start()
        }
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return

        // Subtle L-corner framing brackets (system camera look)
        val pad = 6f * density
        val len = 14f * density
        // TL
        canvas.drawLine(pad, pad, pad + len, pad, bracketPaint)
        canvas.drawLine(pad, pad, pad, pad + len, bracketPaint)
        // TR
        canvas.drawLine(w - pad, pad, w - pad - len, pad, bracketPaint)
        canvas.drawLine(w - pad, pad, w - pad, pad + len, bracketPaint)
        // BL
        canvas.drawLine(pad, h - pad, pad + len, h - pad, bracketPaint)
        canvas.drawLine(pad, h - pad, pad, h - pad - len, bracketPaint)
        // BR
        canvas.drawLine(w - pad, h - pad, w - pad - len, h - pad, bracketPaint)
        canvas.drawLine(w - pad, h - pad, w - pad, h - pad - len, bracketPaint)

        // Tap-to-focus yellow reticle with corner ticks
        if (focusAlpha > 0.01f && focusX >= 0f && focusY >= 0f) {
            focusPaint.alpha = (focusAlpha * 255).toInt().coerceIn(0, 255)
            val half = 30f * density * focusScale
            val tick = 9f * density
            val l = focusX - half
            val t = focusY - half
            val r = focusX + half
            val b = focusY + half

            canvas.drawLine(l, t, l + tick, t, focusPaint)
            canvas.drawLine(l, t, l, t + tick, focusPaint)
            canvas.drawLine(r, t, r - tick, t, focusPaint)
            canvas.drawLine(r, t, r, t + tick, focusPaint)
            canvas.drawLine(l, b, l + tick, b, focusPaint)
            canvas.drawLine(l, b, l, b - tick, focusPaint)
            canvas.drawLine(r, b, r - tick, b, focusPaint)
            canvas.drawLine(r, b, r, b - tick, focusPaint)
        }
    }
}
