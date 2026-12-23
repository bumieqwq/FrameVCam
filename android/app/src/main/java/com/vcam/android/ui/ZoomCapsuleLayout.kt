package com.vcam.android.ui

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.util.AttributeSet
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.widget.LinearLayout
import kotlin.math.abs

/**
 * Custom zoom capsule container that reliably triggers the continuous arc zoom dial via:
 * 1) Fast 220ms long-press anywhere on the capsule (with haptic feedback), OR
 * 2) Horizontal finger slide > 10dp across the capsule (intercepted before child TextViews consume it).
 */
class ZoomCapsuleLayout @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : LinearLayout(context, attrs, defStyleAttr) {

    var onOpenDialRequested: (() -> Unit)? = null

    private val dp = resources.displayMetrics.density
    private val swipeSlopPx = 10f * dp
    private val handler = Handler(Looper.getMainLooper())

    private var downX = 0f
    private var downY = 0f
    private var triggeredOpen = false

    private val longPressRunnable = Runnable {
        if (!triggeredOpen) {
            triggeredOpen = true
            performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
            onOpenDialRequested?.invoke()
        }
    }

    override fun onInterceptTouchEvent(ev: MotionEvent): Boolean {
        when (ev.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                downX = ev.x
                downY = ev.y
                triggeredOpen = false
                handler.removeCallbacks(longPressRunnable)
                handler.postDelayed(longPressRunnable, 220L)
                return false
            }
            MotionEvent.ACTION_MOVE -> {
                val dx = abs(ev.x - downX)
                val dy = abs(ev.y - downY)
                if (!triggeredOpen && dx > swipeSlopPx && dx > dy * 0.8f) {
                    handler.removeCallbacks(longPressRunnable)
                    triggeredOpen = true
                    performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
                    onOpenDialRequested?.invoke()
                    return true
                }
                if (dy > swipeSlopPx * 1.5f) {
                    handler.removeCallbacks(longPressRunnable)
                }
                return triggeredOpen
            }
            MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                handler.removeCallbacks(longPressRunnable)
                val wasTriggered = triggeredOpen
                triggeredOpen = false
                return wasTriggered
            }
        }
        return super.onInterceptTouchEvent(ev)
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (event.actionMasked == MotionEvent.ACTION_UP || event.actionMasked == MotionEvent.ACTION_CANCEL) {
            handler.removeCallbacks(longPressRunnable)
            triggeredOpen = false
        }
        return true
    }
}
