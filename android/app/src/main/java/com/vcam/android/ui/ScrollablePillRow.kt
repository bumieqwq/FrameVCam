package com.vcam.android.ui

import android.content.Context
import android.util.AttributeSet
import android.view.Gravity
import android.view.View
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import androidx.core.content.ContextCompat
import com.vcam.android.R

/**
 * Horizontal pill strip with automatic edge-fade gradient and tappable directional chevron hints
 * whenever off-screen options exist on the left or right. Hints disappear cleanly when all pills fit
 * or once scrolled to the corresponding end.
 */
class ScrollablePillRow @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : FrameLayout(context, attrs, defStyleAttr) {

    private val dp = resources.displayMetrics.density

    private val scrollView = HorizontalScrollView(context).apply {
        layoutParams = LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT)
        isHorizontalScrollBarEnabled = false
        overScrollMode = View.OVER_SCROLL_IF_CONTENT_SCROLLS
        clipToPadding = false
    }

    val pillContainer = LinearLayout(context).apply {
        layoutParams = LayoutParams(LayoutParams.WRAP_CONTENT, LayoutParams.WRAP_CONTENT)
        orientation = LinearLayout.HORIZONTAL
        setPadding(0, 0, (10 * dp).toInt(), 0)
    }

    private val leftHint = FrameLayout(context).apply {
        layoutParams = LayoutParams((28 * dp).toInt(), LayoutParams.MATCH_PARENT, Gravity.START)
        setBackgroundResource(R.drawable.bg_scroll_fade_left)
        isClickable = true
        isFocusable = false
        visibility = View.GONE
        addView(
            ImageView(context).apply {
                layoutParams = LayoutParams((14 * dp).toInt(), (14 * dp).toInt(), Gravity.CENTER_VERTICAL or Gravity.START).apply {
                    marginStart = (2 * dp).toInt()
                }
                setImageResource(R.drawable.ic_ms_keyboard_arrow_down)
                rotation = 90f
                setColorFilter(ContextCompat.getColor(context, R.color.vcam_text))
                alpha = 0.85f
            },
        )
        setOnClickListener {
            val step = (scrollView.width * 0.65f).toInt().coerceAtLeast((100 * dp).toInt())
            scrollView.smoothScrollBy(-step, 0)
        }
    }

    private val rightHint = FrameLayout(context).apply {
        layoutParams = LayoutParams((30 * dp).toInt(), LayoutParams.MATCH_PARENT, Gravity.END)
        setBackgroundResource(R.drawable.bg_scroll_fade_right)
        isClickable = true
        isFocusable = false
        visibility = View.GONE
        addView(
            ImageView(context).apply {
                layoutParams = LayoutParams((14 * dp).toInt(), (14 * dp).toInt(), Gravity.CENTER_VERTICAL or Gravity.END).apply {
                    marginEnd = (2 * dp).toInt()
                }
                setImageResource(R.drawable.ic_ms_keyboard_arrow_down)
                rotation = -90f
                setColorFilter(ContextCompat.getColor(context, R.color.vcam_accent))
                alpha = 0.92f
            },
        )
        setOnClickListener {
            val step = (scrollView.width * 0.65f).toInt().coerceAtLeast((100 * dp).toInt())
            scrollView.smoothScrollBy(step, 0)
        }
    }

    init {
        scrollView.addView(pillContainer)
        addView(scrollView)
        addView(leftHint)
        addView(rightHint)

        scrollView.setOnScrollChangeListener { _, _, _, _, _ -> updateScrollHints() }
        scrollView.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ -> post { updateScrollHints() } }
        pillContainer.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ -> post { updateScrollHints() } }
    }

    fun clearPills() {
        pillContainer.removeAllViews()
        post { updateScrollHints() }
    }

    fun addPill(view: View) {
        pillContainer.addView(view)
        post { updateScrollHints() }
    }

    fun updateScrollHints() {
        val (showLeft, showRight) = computeHintVisibility(
            scrollX = scrollView.scrollX,
            contentWidth = pillContainer.width,
            viewportWidth = scrollView.width,
            edgeSlopPx = (3 * dp).toInt(),
        )
        leftHint.visibility = if (showLeft) View.VISIBLE else View.GONE
        rightHint.visibility = if (showRight) View.VISIBLE else View.GONE
    }

    companion object {
        /**
         * Pure visibility calculation for unit testing: returns (showLeftHint, showRightHint).
         */
        fun computeHintVisibility(
            scrollX: Int,
            contentWidth: Int,
            viewportWidth: Int,
            edgeSlopPx: Int = 4,
        ): Pair<Boolean, Boolean> {
            if (viewportWidth <= 0 || contentWidth <= viewportWidth + edgeSlopPx) {
                return false to false
            }
            val showLeft = scrollX > edgeSlopPx
            val showRight = scrollX < (contentWidth - viewportWidth - edgeSlopPx)
            return showLeft to showRight
        }
    }
}
