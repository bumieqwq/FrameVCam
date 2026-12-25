package com.vcam.android.ui

import android.content.Context
import android.graphics.Rect
import android.util.AttributeSet
import android.view.MotionEvent
import android.view.View
import android.widget.FrameLayout

/**
 * Container that supports both:
 * 1) Virtual 90/270 deg rotation with MeasureSpec.EXACTLY (while portrait-locked during live preview), AND
 * 2) Native upright layout (angleDeg = 0) with cutout top margin & IME bottom inset avoidance
 *    so the 2-tab settings panel always sits cleanly above the soft keyboard in portrait & landscape.
 */
class RotatableFrameLayout @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : FrameLayout(context, attrs, defStyleAttr) {

    private var angleDeg: Int = 0
    private var topSafeMarginPx: Int = 0
    private var imeBottomInsetPx: Int = 0
    var onOutsideTap: (() -> Unit)? = null

    fun setRotationAngle(deg: Int) {
        val norm = ((deg % 360) + 360) % 360
        if (norm == angleDeg) return
        angleDeg = norm
        requestLayout()
    }

    fun setInsets(topMarginPx: Int, imeBottomPx: Int) {
        val safeTop = topMarginPx.coerceAtLeast(0)
        val safeIme = imeBottomPx.coerceAtLeast(0)
        if (safeTop == topSafeMarginPx && safeIme == imeBottomInsetPx) return
        topSafeMarginPx = safeTop
        imeBottomInsetPx = safeIme
        requestLayout()
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (event.actionMasked == MotionEvent.ACTION_UP && childCount > 0) {
            val child = getChildAt(0)
            val hit = Rect()
            child.getHitRect(hit)
            if (!hit.contains(event.x.toInt(), event.y.toInt())) {
                onOutsideTap?.invoke()
                return true
            }
        }
        return super.onTouchEvent(event)
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val child: View? = if (childCount > 0) getChildAt(0) else null
        if (child == null) {
            super.onMeasure(widthMeasureSpec, heightMeasureSpec)
            return
        }
        val dp = resources.displayMetrics.density
        val availW = MeasureSpec.getSize(widthMeasureSpec)
        val availH = MeasureSpec.getSize(heightMeasureSpec)

        if (angleDeg == 90 || angleDeg == 270) {
            // CRITICAL: Use EXACTLY for landscape width so ScrollView & HorizontalScrollView never collapse
            val targetW = minOf((availH * 0.72f).toInt(), (460 * dp).toInt()).coerceAtLeast((240 * dp).toInt())
            val maxH = (availW * 0.86f).toInt().coerceAtLeast((180 * dp).toInt())
            val childWSpec = MeasureSpec.makeMeasureSpec(targetW, MeasureSpec.EXACTLY)
            val childHSpec = MeasureSpec.makeMeasureSpec(maxH, MeasureSpec.AT_MOST)
            child.measure(childWSpec, childHSpec)
        } else {
            val isNativeLandscape = availW > availH
            val maxCardW = if (isNativeLandscape) (520 * dp).toInt() else (420 * dp).toInt()
            val widthFrac = if (isNativeLandscape) 0.76f else 0.94f
            val targetW = minOf((availW * widthFrac).toInt(), maxCardW).coerceAtLeast((240 * dp).toInt())

            val bottomPad = if (imeBottomInsetPx > 0) imeBottomInsetPx + (8 * dp).toInt() else (96 * dp).toInt()
            val topPad = if (imeBottomInsetPx > 0 && isNativeLandscape) (12 * dp).toInt() else topSafeMarginPx
            val maxH = (availH - topPad - bottomPad).coerceAtLeast((140 * dp).toInt())
            val childWSpec = MeasureSpec.makeMeasureSpec(targetW, MeasureSpec.EXACTLY)
            val childHSpec = MeasureSpec.makeMeasureSpec(maxH, MeasureSpec.AT_MOST)
            child.measure(childWSpec, childHSpec)
        }
        setMeasuredDimension(availW, availH)
    }

    override fun onLayout(changed: Boolean, left: Int, top: Int, right: Int, bottom: Int) {
        if (childCount == 0) return
        val child = getChildAt(0)
        val dp = resources.displayMetrics.density
        val pw = right - left
        val ph = bottom - top
        val cw = child.measuredWidth
        val ch = child.measuredHeight

        if (angleDeg == 0) {
            val cl = (pw - cw) / 2
            val isNativeLandscape = pw > ph
            val ct = if (imeBottomInsetPx > 0) {
                val usableBottom = (ph - imeBottomInsetPx - (8 * dp).toInt()).coerceAtLeast(ch)
                val minTop = if (isNativeLandscape) (10 * dp).toInt() else topSafeMarginPx
                val centered = minTop + ((usableBottom - minTop - ch) / 2).coerceAtLeast(0)
                centered.coerceIn((8 * dp).toInt(), (usableBottom - ch).coerceAtLeast((8 * dp).toInt()))
            } else {
                topSafeMarginPx.coerceAtLeast((8 * dp).toInt())
            }
            child.layout(cl, ct, cl + cw, ct + ch)
            child.pivotX = cw * 0.5f
            child.pivotY = ch * 0.5f
            child.rotation = 0f
        } else {
            val cl = (pw - cw) / 2
            val ct = (ph - ch) / 2
            child.layout(cl, ct, cl + cw, ct + ch)
            child.pivotX = cw * 0.5f
            child.pivotY = ch * 0.5f
            child.rotation = angleDeg.toFloat()
        }
    }
}
