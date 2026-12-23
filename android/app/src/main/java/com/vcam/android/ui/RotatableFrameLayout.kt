package com.vcam.android.ui

import android.content.Context
import android.util.AttributeSet
import android.view.View
import android.widget.FrameLayout

/**
 * Container that swaps width/height MeasureSpecs when rotated 90/270 deg so overlays
 * (like the settings drawer) lay out in true widescreen landscape without Activity recreation.
 */
class RotatableFrameLayout @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : FrameLayout(context, attrs, defStyleAttr) {

    private var angleDeg: Int = 0

    fun setRotationAngle(deg: Int) {
        val norm = ((deg % 360) + 360) % 360
        if (norm == angleDeg) return
        angleDeg = norm
        requestLayout()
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
            // Child gets swapped constraints: landscape width up to parent's height, height up to parent's width
            val childWSpec = MeasureSpec.makeMeasureSpec((availH * 0.92f).toInt().coerceAtLeast(100), MeasureSpec.AT_MOST)
            val childHSpec = MeasureSpec.makeMeasureSpec((availW * 0.92f).toInt().coerceAtLeast(100), MeasureSpec.AT_MOST)
            child.measure(childWSpec, childHSpec)
        } else {
            val childWSpec = MeasureSpec.makeMeasureSpec((availW * 0.96f).toInt().coerceAtLeast(100), MeasureSpec.EXACTLY)
            val childHSpec = MeasureSpec.makeMeasureSpec((availH * 0.94f).toInt().coerceAtLeast(100), MeasureSpec.AT_MOST)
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
