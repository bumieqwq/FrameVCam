package com.vcam.android.ui

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.graphics.SurfaceTexture
import android.os.Handler
import android.os.Looper
import android.util.AttributeSet
import android.view.MotionEvent
import android.view.Surface
import android.view.TextureView
import android.view.View
import android.widget.FrameLayout
import kotlin.math.abs
import kotlin.math.hypot

/**
 * Draggable high-zoom overview minimap ("小全览框"):
 * - Supports either a live wide-angle TextureView (logical multi-camera) or a PixelCopy wide reference bitmap.
 * - Draws a crisp dynamic white center rectangle proportional to 1 / currentZoom.
 * - Can be dragged freely anywhere inside its parent viewfinderHost (clamped to bounds, persisted via callback).
 * - In reference-snapshot mode, press-and-hold peeks live 1x wide view to aim and releases right back to high zoom.
 */
class ZoomMinimapView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : FrameLayout(context, attrs, defStyleAttr) {

    private val dp = resources.displayMetrics.density
    private val sp = resources.displayMetrics.scaledDensity

    private val liveTextureView = TextureView(context).apply {
        layoutParams = LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT)
        visibility = View.GONE
    }

    private var liveSurface: Surface? = null
    private var refBitmap: Bitmap? = null
    private var isLiveMode: Boolean = false
    private var currentZoom: Float = 5.0f
    private var badgeRotationDeg: Float = 0f

    var onLiveSurfaceAvailable: ((Surface) -> Unit)? = null
    var onLiveSurfaceDestroyed: (() -> Unit)? = null
    var onPositionChanged: ((xFrac: Float, yFrac: Float) -> Unit)? = null
    var onPeekWideChanged: ((peeking: Boolean) -> Unit)? = null

    private val handler = Handler(Looper.getMainLooper())
    private var isPeeking = false
    private var isDragging = false
    private var downRawX = 0f
    private var downRawY = 0f
    private var startViewX = 0f
    private var startViewY = 0f

    private val peekRunnable = Runnable {
        if (!isDragging && !isLiveMode) {
            isPeeking = true
            onPeekWideChanged?.invoke(true)
            invalidate()
        }
    }

    private val borderPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(230, 255, 255, 255)
        strokeWidth = 1.5f * dp
        style = Paint.Style.STROKE
    }
    private val reticlePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        strokeWidth = 1.4f * dp
        style = Paint.Style.STROKE
    }
    private val shadePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(145, 0, 0, 0)
        style = Paint.Style.FILL
    }
    private val labelPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        textSize = 9.5f * sp
        textAlign = Paint.Align.CENTER
        isFakeBoldText = true
    }

    init {
        setWillNotDraw(false)
        setBackgroundColor(Color.parseColor("#FF0F172A"))
        addView(liveTextureView)

        liveTextureView.surfaceTextureListener = object : TextureView.SurfaceTextureListener {
            override fun onSurfaceTextureAvailable(st: SurfaceTexture, width: Int, height: Int) {
                st.setDefaultBufferSize(360, 640)
                liveSurface?.release()
                val s = Surface(st)
                liveSurface = s
                onLiveSurfaceAvailable?.invoke(s)
            }

            override fun onSurfaceTextureSizeChanged(st: SurfaceTexture, width: Int, height: Int) {}

            override fun onSurfaceTextureDestroyed(st: SurfaceTexture): Boolean {
                liveSurface?.release()
                liveSurface = null
                onLiveSurfaceDestroyed?.invoke()
                return true
            }

            override fun onSurfaceTextureUpdated(st: SurfaceTexture) {}
        }
    }

    fun getLiveSurface(): Surface? = liveSurface

    fun setLiveMode(live: Boolean) {
        isLiveMode = live
        liveTextureView.visibility = if (live) View.VISIBLE else View.GONE
        invalidate()
    }

    fun setReferenceBitmap(bitmap: Bitmap?) {
        refBitmap = bitmap
        invalidate()
    }

    fun setZoom(zoom: Float) {
        if (abs(zoom - currentZoom) > 0.02f) {
            currentZoom = zoom.coerceAtLeast(1.0f)
            invalidate()
        }
    }

    fun setBadgeRotation(deg: Float) {
        badgeRotationDeg = deg
        invalidate()
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        val parentView = parent as? View ?: return super.onTouchEvent(event)
        val dragSlop = 8f * dp

        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                downRawX = event.rawX
                downRawY = event.rawY
                startViewX = x
                startViewY = y
                isDragging = false
                parent?.requestDisallowInterceptTouchEvent(true)
                if (!isLiveMode) {
                    handler.removeCallbacks(peekRunnable)
                    handler.postDelayed(peekRunnable, 260L)
                }
                return true
            }
            MotionEvent.ACTION_MOVE -> {
                val dx = event.rawX - downRawX
                val dy = event.rawY - downRawY
                if (!isDragging && hypot(dx.toDouble(), dy.toDouble()) > dragSlop) {
                    isDragging = true
                    handler.removeCallbacks(peekRunnable)
                    if (isPeeking) {
                        isPeeking = false
                        onPeekWideChanged?.invoke(false)
                    }
                }
                if (isDragging) {
                    val margin = 8f * dp
                    val maxX = (parentView.width - width - margin).coerceAtLeast(margin)
                    val maxY = (parentView.height - height - margin).coerceAtLeast(margin)
                    x = (startViewX + dx).coerceIn(margin, maxX)
                    y = (startViewY + dy).coerceIn(margin, maxY)
                }
                return true
            }
            MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                handler.removeCallbacks(peekRunnable)
                parent?.requestDisallowInterceptTouchEvent(false)
                if (isPeeking) {
                    isPeeking = false
                    onPeekWideChanged?.invoke(false)
                    invalidate()
                }
                if (isDragging) {
                    val availW = (parentView.width - width).coerceAtLeast(1)
                    val availH = (parentView.height - height).coerceAtLeast(1)
                    onPositionChanged?.invoke((x / availW).coerceIn(0f, 1f), (y / availH).coerceIn(0f, 1f))
                }
                isDragging = false
                return true
            }
        }
        return super.onTouchEvent(event)
    }

    override fun dispatchDraw(canvas: Canvas) {
        val w = width.toFloat()
        val h = height.toFloat()

        // Draw fallback wide snapshot when not in live multi-cam TextureView mode
        if (!isLiveMode) {
            val bmp = refBitmap
            if (bmp != null && !bmp.isRecycled) {
                canvas.drawBitmap(bmp, null, RectF(0f, 0f, w, h), null)
            }
        }

        super.dispatchDraw(canvas)

        // Dynamic white center zoom box proportional to 1 / zoom
        val frac = (1f / currentZoom.coerceAtLeast(1.5f)).coerceIn(0.10f, 0.72f)
        val rw = w * frac
        val rh = h * frac
        val rl = (w - rw) * 0.5f
        val rt = (h - rh) * 0.5f
        canvas.drawRect(rl, rt, rl + rw, rt + rh, reticlePaint)

        // Outer crisp white frame
        val halfStroke = borderPaint.strokeWidth * 0.5f
        canvas.drawRect(halfStroke, halfStroke, w - halfStroke, h - halfStroke, borderPaint)

        // Bottom caption strip inside minimap
        val stripH = 18f * dp
        canvas.drawRect(0f, h - stripH, w, h, shadePaint)
        val caption = when {
            isPeeking -> "1x 定位中"
            isLiveMode -> "实时 ${ZoomArcDialView.formatZoomText(currentZoom)}"
            else -> "按住回看1x"
        }
        canvas.drawText(caption, w * 0.5f, h - 5f * dp, labelPaint)
    }
}
