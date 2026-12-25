package com.vcam.android.ui

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Outline
import android.graphics.Paint
import android.graphics.RectF
import android.graphics.SurfaceTexture
import android.os.Handler
import android.os.Looper
import android.util.AttributeSet
import android.util.Size
import android.util.TypedValue
import android.view.GestureDetector
import android.view.MotionEvent
import android.view.TextureView
import android.view.View
import android.view.ViewOutlineProvider
import android.widget.FrameLayout
import com.vcam.android.R
import kotlin.math.abs
import kotlin.math.hypot

/**
 * Draggable high-zoom overview minimap ("小全览框"):
 * - Priority mode: live wide-angle physical camera TextureView (landscape buffer + Matrix transform).
 * - Fallback mode (when OEM HAL blocks 3rd-party multi-cam): wide reference bitmap + REAL-TIME
 *   gyroscope-driven moving reticle box + press-and-hold 1x live peek to re-aim & refresh snapshot.
 */
class ZoomMinimapView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : FrameLayout(context, attrs, defStyleAttr) {

    private val dp = resources.displayMetrics.density
    private val labelTextPx = TypedValue.applyDimension(
        TypedValue.COMPLEX_UNIT_SP,
        9.5f,
        resources.displayMetrics,
    )

    private val liveTextureView = TextureView(context).apply {
        layoutParams = LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT)
        visibility = View.GONE
    }

    private var liveSurfaceTexture: SurfaceTexture? = null
    private var refBitmap: Bitmap? = null
    private var isLiveMode: Boolean = false
    private var currentZoom: Float = 5.0f
    private var panNormX: Float = 0f
    private var panNormY: Float = 0f
    private var badgeRotationDeg: Float = 0f
    private var liveBufferSize: Size = Size(640, 360)

    var onLiveTextureAvailable: ((SurfaceTexture) -> Unit)? = null
    var onLiveTextureDestroyed: (() -> Unit)? = null
    var onPositionChanged: ((xFrac: Float, yFrac: Float) -> Unit)? = null
    var onPeekWideChanged: ((peeking: Boolean) -> Unit)? = null
    var onDoubleTapReset: (() -> Unit)? = null

    private val handler = Handler(Looper.getMainLooper())
    private var isPeeking = false
    private var isDragging = false
    private var refreshHintUntilMs = 0L
    private var downRawX = 0f
    private var downRawY = 0f
    private var startViewX = 0f
    private var startViewY = 0f
    private var safeDragBounds: ScreenLayoutMath.RectI? = null
    var hasCustomUserPosition: Boolean = false
        private set

    fun setSafeDragBounds(bounds: ScreenLayoutMath.RectI) {
        safeDragBounds = bounds
        clampCurrentPositionToSafeBounds()
    }

    fun clampCurrentPositionToSafeBounds() {
        val b = safeDragBounds ?: return
        if (width <= 0 || height <= 0) return
        val maxX = (b.right - width).coerceAtLeast(b.left).toFloat()
        val maxY = (b.bottom - height).coerceAtLeast(b.top).toFloat()
        x = x.coerceIn(b.left.toFloat(), maxX)
        y = y.coerceIn(b.top.toFloat(), maxY)
    }

    fun applySafePosition(px: Float, py: Float, markCustom: Boolean) {
        x = px
        y = py
        if (markCustom) {
            hasCustomUserPosition = true
        }
        clampCurrentPositionToSafeBounds()
    }

    private val gestureDetector = GestureDetector(
        context,
        object : GestureDetector.SimpleOnGestureListener() {
            override fun onDoubleTap(e: MotionEvent): Boolean {
                handler.removeCallbacks(peekRunnable)
                if (isPeeking) {
                    isPeeking = false
                    onPeekWideChanged?.invoke(false)
                }
                onDoubleTapReset?.invoke()
                return true
            }
        },
    )

    private val peekRunnable = Runnable {
        if (!isDragging && !isLiveMode) {
            isPeeking = true
            onPeekWideChanged?.invoke(true)
            invalidate()
        }
    }

    private val borderPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#FF2E323D")
        strokeWidth = 1.5f * dp
        style = Paint.Style.STROKE
    }
    private val reticlePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        strokeWidth = 1.6f * dp
        style = Paint.Style.STROKE
    }
    private val outOfBoundsPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#F59E0B")
        strokeWidth = 1.8f * dp
        style = Paint.Style.STROKE
    }
    private val shadePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(155, 0, 0, 0)
        style = Paint.Style.FILL
    }
    private val labelPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        textSize = labelTextPx
        textAlign = Paint.Align.CENTER
        isFakeBoldText = true
    }

    init {
        setWillNotDraw(false)
        setBackgroundColor(Color.parseColor("#FF111216"))
        outlineProvider = object : ViewOutlineProvider() {
            override fun getOutline(view: View, outline: Outline) {
                outline.setRoundRect(0, 0, view.width, view.height, 4f * dp)
            }
        }
        clipToOutline = true
        addView(liveTextureView)

        liveTextureView.surfaceTextureListener = object : TextureView.SurfaceTextureListener {
            override fun onSurfaceTextureAvailable(st: SurfaceTexture, width: Int, height: Int) {
                liveSurfaceTexture = st
                applyLiveTransform(liveBufferSize)
                onLiveTextureAvailable?.invoke(st)
            }

            override fun onSurfaceTextureSizeChanged(st: SurfaceTexture, width: Int, height: Int) {
                applyLiveTransform(liveBufferSize)
            }

            override fun onSurfaceTextureDestroyed(st: SurfaceTexture): Boolean {
                liveSurfaceTexture = null
                onLiveTextureDestroyed?.invoke()
                return true
            }

            override fun onSurfaceTextureUpdated(st: SurfaceTexture) {}
        }
    }

    fun getLiveSurfaceTexture(): SurfaceTexture? = liveSurfaceTexture

    fun setLiveMode(live: Boolean, bufferSize: Size = liveBufferSize) {
        isLiveMode = live
        liveBufferSize = bufferSize
        liveTextureView.visibility = if (live) View.VISIBLE else View.GONE
        if (live) {
            panNormX = 0f
            panNormY = 0f
            applyLiveTransform(bufferSize)
        }
        invalidate()
    }

    private fun applyLiveTransform(bufSize: Size) {
        val vw = liveTextureView.width.toFloat()
        val vh = liveTextureView.height.toFloat()
        if (vw <= 0f || vh <= 0f || bufSize.width <= 0 || bufSize.height <= 0) return
        val dispW = minOf(bufSize.width, bufSize.height).toFloat()
        val dispH = maxOf(bufSize.width, bufSize.height).toFloat()
        val bufRatio = dispW / dispH
        val viewRatio = vw / vh
        val m = Matrix()
        if (abs(viewRatio - bufRatio) > 0.01f) {
            val sx = if (bufRatio > viewRatio) bufRatio / viewRatio else 1f
            val sy = if (viewRatio > bufRatio) viewRatio / bufRatio else 1f
            m.setScale(sx, sy, vw * 0.5f, vh * 0.5f)
        }
        liveTextureView.setTransform(m)
    }

    fun setReferenceBitmap(bitmap: Bitmap?) {
        refBitmap = bitmap
        panNormX = 0f
        panNormY = 0f
        invalidate()
    }

    fun setZoom(zoom: Float) {
        if (abs(zoom - currentZoom) > 0.02f) {
            currentZoom = zoom.coerceAtLeast(1.0f)
            invalidate()
        }
    }

    /**
     * Updates normalized pan offset (-0.5..+0.5) driven by gyroscope in fallback reference mode
     * so the white framing box tracks camera aiming live as the user moves the phone.
     */
    fun setGyroPanOffset(nx: Float, ny: Float) {
        if (isLiveMode) return
        panNormX = nx.coerceIn(-0.6f, 0.6f)
        panNormY = ny.coerceIn(-0.6f, 0.6f)
        invalidate()
    }

    fun setBadgeRotation(deg: Float) {
        badgeRotationDeg = deg
        invalidate()
    }

    fun showRefreshedHint() {
        refreshHintUntilMs = System.currentTimeMillis() + 1200L
        invalidate()
        handler.postDelayed({ invalidate() }, 1250L)
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        val parentView = parent as? View ?: return super.onTouchEvent(event)
        val dragSlop = 8f * dp
        gestureDetector.onTouchEvent(event)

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
                    handler.postDelayed(peekRunnable, 240L)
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
                    val b = safeDragBounds
                    if (b != null) {
                        val maxX = (b.right - width).coerceAtLeast(b.left).toFloat()
                        val maxY = (b.bottom - height).coerceAtLeast(b.top).toFloat()
                        x = (startViewX + dx).coerceIn(b.left.toFloat(), maxX)
                        y = (startViewY + dy).coerceIn(b.top.toFloat(), maxY)
                    } else {
                        val margin = 8f * dp
                        val maxX = (parentView.width - width - margin).coerceAtLeast(margin)
                        val maxY = (parentView.height - height - margin).coerceAtLeast(margin)
                        x = (startViewX + dx).coerceIn(margin, maxX)
                        y = (startViewY + dy).coerceIn(margin, maxY)
                    }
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
                    hasCustomUserPosition = true
                    val b = safeDragBounds
                    if (b != null) {
                        val availW = (b.width - width).coerceAtLeast(1)
                        val availH = (b.height - height).coerceAtLeast(1)
                        onPositionChanged?.invoke(
                            ((x - b.left) / availW).coerceIn(0f, 1f),
                            ((y - b.top) / availH).coerceIn(0f, 1f),
                        )
                    } else {
                        val availW = (parentView.width - width).coerceAtLeast(1)
                        val availH = (parentView.height - height).coerceAtLeast(1)
                        onPositionChanged?.invoke((x / availW).coerceIn(0f, 1f), (y / availH).coerceIn(0f, 1f))
                    }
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

        if (!isLiveMode) {
            val bmp = refBitmap
            if (bmp != null && !bmp.isRecycled) {
                canvas.drawBitmap(bmp, null, RectF(0f, 0f, w, h), null)
            }
        }

        super.dispatchDraw(canvas)

        val frac = (1f / currentZoom.coerceAtLeast(1.5f)).coerceIn(0.10f, 0.72f)
        val rw = w * frac
        val rh = h * frac
        val rawCx = w * (0.5f + if (isLiveMode) 0f else panNormX)
        val rawCy = h * (0.5f + if (isLiveMode) 0f else panNormY)
        val outOfBounds = !isLiveMode && (abs(panNormX) > 0.44f || abs(panNormY) > 0.44f)

        val cx = rawCx.coerceIn(rw * 0.5f + 2f * dp, w - rw * 0.5f - 2f * dp)
        val cy = rawCy.coerceIn(rh * 0.5f + 2f * dp, h - rh * 0.5f - 20f * dp)
        val rl = cx - rw * 0.5f
        val rt = cy - rh * 0.5f

        canvas.drawRect(rl, rt, rl + rw, rt + rh, if (outOfBounds) outOfBoundsPaint else reticlePaint)

        val halfStroke = borderPaint.strokeWidth * 0.5f
        canvas.drawRoundRect(
            halfStroke,
            halfStroke,
            w - halfStroke,
            h - halfStroke,
            4f * dp,
            4f * dp,
            borderPaint,
        )

        val stripH = 18f * dp
        val zoomText = ZoomArcDialView.formatZoomText(currentZoom)
        val caption = when {
            isPeeking -> context.getString(R.string.minimap_peeking)
            System.currentTimeMillis() < refreshHintUntilMs -> context.getString(R.string.minimap_refreshed)
            isLiveMode -> context.getString(R.string.minimap_live, zoomText)
            outOfBounds -> context.getString(R.string.minimap_oob)
            else -> context.getString(R.string.minimap_hint, zoomText)
        }
        val rotNorm = (((badgeRotationDeg.toInt() % 360) + 360) % 360)
        val textCenterOffset = (labelPaint.descent() + labelPaint.ascent()) * 0.5f
        when (rotNorm) {
            90 -> {
                canvas.drawRect(0f, 0f, stripH, h, shadePaint)
                canvas.save()
                canvas.translate(stripH * 0.5f, h * 0.5f)
                canvas.rotate(90f)
                canvas.drawText(caption, 0f, -textCenterOffset, labelPaint)
                canvas.restore()
            }
            270 -> {
                canvas.drawRect(w - stripH, 0f, w, h, shadePaint)
                canvas.save()
                canvas.translate(w - stripH * 0.5f, h * 0.5f)
                canvas.rotate(270f)
                canvas.drawText(caption, 0f, -textCenterOffset, labelPaint)
                canvas.restore()
            }
            180 -> {
                canvas.drawRect(0f, 0f, w, stripH, shadePaint)
                canvas.save()
                canvas.translate(w * 0.5f, stripH * 0.5f)
                canvas.rotate(180f)
                canvas.drawText(caption, 0f, -textCenterOffset, labelPaint)
                canvas.restore()
            }
            else -> {
                canvas.drawRect(0f, h - stripH, w, h, shadePaint)
                canvas.drawText(caption, w * 0.5f, h - stripH * 0.5f - textCenterOffset, labelPaint)
            }
        }
    }
}
