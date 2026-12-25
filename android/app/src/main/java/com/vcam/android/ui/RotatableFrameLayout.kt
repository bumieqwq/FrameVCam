package com.vcam.android.ui

import android.content.Context
import android.graphics.Rect
import android.util.AttributeSet
import android.view.MotionEvent
import android.view.View
import android.widget.FrameLayout

/**
 * Cutout-aware & IME-aware rotatable drawer container backed by ScreenLayoutMath.
 * Supports portrait, virtual 90/270 deg rotation, native landscape docked keyboard,
 * and native landscape floating keyboard without clipping or overlapping system cutouts.
 */
class RotatableFrameLayout @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : FrameLayout(context, attrs, defStyleAttr) {

    private var angleDeg: Int = 0
    private var cutoutInsets: ScreenLayoutMath.InsetsI = ScreenLayoutMath.InsetsI()
    private var topBarBottomPx: Int = 0
    private var bottomClearPx: Int = 0
    private var imeBottomInsetPx: Int = 0
    private var imeVisible: Boolean = false
    private var lastBounds: ScreenLayoutMath.DrawerBounds? = null

    var onOutsideTap: (() -> Unit)? = null

    fun setRotationAngle(deg: Int) {
        val norm = ((deg % 360) + 360) % 360
        if (norm == angleDeg) return
        angleDeg = norm
        requestLayout()
    }

    fun setLayoutMetrics(
        cutout: ScreenLayoutMath.InsetsI,
        topBarBottom: Int,
        bottomClear: Int,
        imeBottom: Int,
        isImeVisible: Boolean,
    ) {
        val safeTop = topBarBottom.coerceAtLeast(0)
        val safeBot = bottomClear.coerceAtLeast(0)
        val safeIme = imeBottom.coerceAtLeast(0)
        if (cutout == cutoutInsets &&
            safeTop == topBarBottomPx &&
            safeBot == bottomClearPx &&
            safeIme == imeBottomInsetPx &&
            isImeVisible == imeVisible
        ) {
            return
        }
        cutoutInsets = cutout
        topBarBottomPx = safeTop
        bottomClearPx = safeBot
        imeBottomInsetPx = safeIme
        imeVisible = isImeVisible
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
        val availW = MeasureSpec.getSize(widthMeasureSpec)
        val availH = MeasureSpec.getSize(heightMeasureSpec)
        val bounds = ScreenLayoutMath.computeDrawerBounds(
            screenW = availW,
            screenH = availH,
            cutout = cutoutInsets,
            topBarBottom = topBarBottomPx,
            bottomClearPx = bottomClearPx,
            imeBottomPx = imeBottomInsetPx,
            imeVisible = imeVisible,
            angleDeg = angleDeg,
            density = resources.displayMetrics.density,
        )
        lastBounds = bounds
        val childWSpec = MeasureSpec.makeMeasureSpec(bounds.targetWidth, MeasureSpec.EXACTLY)
        val childHSpec = MeasureSpec.makeMeasureSpec(bounds.maxHeight, MeasureSpec.AT_MOST)
        child.measure(childWSpec, childHSpec)
        setMeasuredDimension(availW, availH)
    }

    override fun onLayout(changed: Boolean, left: Int, top: Int, right: Int, bottom: Int) {
        if (childCount == 0) return
        val child = getChildAt(0)
        val pw = right - left
        val ph = bottom - top
        val cw = child.measuredWidth
        val ch = child.measuredHeight
        val bounds = lastBounds ?: ScreenLayoutMath.computeDrawerBounds(
            screenW = pw,
            screenH = ph,
            cutout = cutoutInsets,
            topBarBottom = topBarBottomPx,
            bottomClearPx = bottomClearPx,
            imeBottomPx = imeBottomInsetPx,
            imeVisible = imeVisible,
            angleDeg = angleDeg,
            density = resources.displayMetrics.density,
        )

        val safeCenterX = (bounds.safeLeft + bounds.safeRight) / 2
        val safeCenterY = (bounds.safeTop + bounds.safeBottom) / 2

        if (angleDeg == 0) {
            val cl = (safeCenterX - cw / 2).coerceIn(bounds.safeLeft, (bounds.safeRight - cw).coerceAtLeast(bounds.safeLeft))
            val ct = if (bounds.centerVertically) {
                (safeCenterY - ch / 2).coerceIn(bounds.safeTop, (bounds.safeBottom - ch).coerceAtLeast(bounds.safeTop))
            } else {
                bounds.safeTop.coerceAtMost((bounds.safeBottom - ch).coerceAtLeast(bounds.safeTop))
            }
            child.layout(cl, ct, cl + cw, ct + ch)
            child.pivotX = cw * 0.5f
            child.pivotY = ch * 0.5f
            child.rotation = 0f
        } else {
            val cl = safeCenterX - cw / 2
            val ct = safeCenterY - ch / 2
            child.layout(cl, ct, cl + cw, ct + ch)
            child.pivotX = cw * 0.5f
            child.pivotY = ch * 0.5f
            child.rotation = angleDeg.toFloat()
        }
    }
}
