package com.vcam.android.ui

import android.content.Context
import android.graphics.Rect
import android.util.AttributeSet
import android.view.MotionEvent
import android.view.View
import android.widget.FrameLayout

/**
 * Container that swaps width/height MeasureSpecs with MeasureSpec.EXACTLY when rotated 90/270 deg
 * so ScrollView-based panels render cleanly in widescreen landscape without collapsing or clipping.
 */
class RotatableFrameLayout @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : FrameLayout(context, attrs, defStyleAttr) {

    private var angleDeg: Int = 0
    var onOutsideTap: (() -> Unit)? = null

    fun setRotationAngle(deg: Int) {
        val norm = ((deg % 360) + 360) % 360
        if (norm == angleDeg) return
        angleDeg = norm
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

        if (angleDeg == 90 || angleDeg == 270) {
            // CRITICAL: Use EXACTLY for landscape width so ScrollView & HorizontalScrollView never collapse!
            val targetW = (availH * 0.88f).toInt().coerceAtLeast(240)
            val maxH = (availW * 0.86f).toInt().coerceAtLeast(200)
            val childWSpec = MeasureSpec.makeMeasureSpec(targetW, MeasureSpec.EXACTLY)
            val childHSpec = MeasureSpec.makeMeasureSpec(maxH, MeasureSpec.AT_MOST)
            child.measure(childWSpec, childHSpec)
        } else {
            val targetW = (availW * 0.95f).toInt().coerceAtLeast(240)
            val maxH = (availH * 0.90f).toInt().coerceAtLeast(200)
            val childWSpec = MeasureSpec.makeMeasureSpec(targetW, MeasureSpec.EXACTLY)
            val childHSpec = MeasureSpec.makeMeasureSpec(maxH, MeasureSpec.AT_MOST)
            child.measure(childWSpec, childHSpec)
        }
        setMeasuredDimension(availW, availH)
    }

    override fun onLayout(changed: Boolean, left: Int, top: Int, right: Int, bottom: Int) {
        if (childCount == 0) return
        val child = getChildAt(0)
        val pw = right - left
        val ph = bottom - top
        val cw = child.measuredWidth
        val ch = child.measuredHeight

        if (angleDeg == 0) {
            val cl = (pw - cw) / 2
            val ct = (6 * resources.displayMetrics.density).toInt()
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
