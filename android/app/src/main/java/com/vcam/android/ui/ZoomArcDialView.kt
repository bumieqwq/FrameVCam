package com.vcam.android.ui

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.util.AttributeSet
import android.util.TypedValue
import android.view.MotionEvent
import android.view.View
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.ln
import kotlin.math.pow
import kotlin.math.sin

/**
 * System-camera inspired translucent logarithmic arc zoom dial.
 * Slide left/right for silky-smooth continuous zoom from zoomMin (e.g. 0.6x) to zoomMax (e.g. 10x..70x).
 */
class ZoomArcDialView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : View(context, attrs, defStyleAttr) {

    var zoomMin: Float = 1.0f
        private set
    var zoomMax: Float = 10.0f
        private set
    var currentZoom: Float = 1.0f
        private set
    var labelRotationDeg: Float = 0f
        set(value) {
            field = value
            invalidate()
        }

    var onZoomChanged: ((zoomRatio: Float, isFinal: Boolean) -> Unit)? = null

    private val dp = resources.displayMetrics.density
    private val tickLabelPx = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP, 11.5f, resources.displayMetrics)
    private val readoutTextPx = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP, 18f, resources.displayMetrics)

    private val bgPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(214, 17, 18, 22)
        style = Paint.Style.FILL
    }
    private val rimPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#FF2E323D")
        strokeWidth = 1.2f * dp
        style = Paint.Style.STROKE
    }
    private val minorTickPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(115, 226, 232, 240)
        strokeWidth = 1.2f * dp
        strokeCap = Paint.Cap.ROUND
    }
    private val majorTickPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(235, 248, 250, 252)
        strokeWidth = 2.0f * dp
        strokeCap = Paint.Cap.ROUND
    }
    private val needlePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#FF3B82F6")
        strokeWidth = 2.4f * dp
        strokeCap = Paint.Cap.ROUND
    }
    private val tickLabelPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.argb(230, 241, 245, 249)
        textSize = tickLabelPx
        textAlign = Paint.Align.CENTER
        isFakeBoldText = true
    }
    private val readoutPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        textSize = readoutTextPx
        textAlign = Paint.Align.CENTER
        isFakeBoldText = true
    }

    private var dragStartX = 0f
    private var dragStartNorm = 0f
    private var anchorStops: List<Float> = listOf(1.0f, 2.0f, 3.0f, 5.0f, 10.0f)

    fun configure(minZ: Float, maxZ: Float, currentZ: Float) {
        zoomMin = minZ.coerceAtLeast(0.3f)
        zoomMax = maxZ.coerceAtLeast(zoomMin + 0.1f)
        currentZoom = currentZ.coerceIn(zoomMin, zoomMax)
        anchorStops = buildAnchorStops(zoomMin, zoomMax)
        invalidate()
    }

    fun setZoom(zoom: Float) {
        val clamped = zoom.coerceIn(zoomMin, zoomMax)
        if (abs(clamped - currentZoom) > 0.005f) {
            currentZoom = clamped
            invalidate()
        }
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                dragStartX = event.x
                dragStartNorm = zoomToNormalized(currentZoom, zoomMin, zoomMax)
                parent?.requestDisallowInterceptTouchEvent(true)
                return true
            }
            MotionEvent.ACTION_MOVE -> {
                val dx = event.x - dragStartX
                // Dragging right-to-left zooms IN (matches native mobile camera wheel physics)
                val sensitivity = (width.coerceAtLeast(240) * 0.85f)
                val nextNorm = (dragStartNorm - dx / sensitivity).coerceIn(0f, 1f)
                val nextZoom = normalizedToZoom(nextNorm, zoomMin, zoomMax)
                if (abs(nextZoom - currentZoom) >= 0.01f) {
                    currentZoom = nextZoom
                    invalidate()
                    onZoomChanged?.invoke(currentZoom, false)
                }
                return true
            }
            MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                parent?.requestDisallowInterceptTouchEvent(false)
                onZoomChanged?.invoke(currentZoom, true)
                return true
            }
        }
        return super.onTouchEvent(event)
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return

        val cx = w * 0.5f
        val radius = w * 0.68f
        val topPadding = 34f * dp
        val cy = topPadding + radius

        // 1. Live numeric readout above arc center
        val readout = formatZoomText(currentZoom)
        canvas.save()
        canvas.translate(cx, topPadding - 10f * dp)
        canvas.rotate(labelRotationDeg)
        canvas.drawText(readout, 0f, 0f, readoutPaint)
        canvas.restore()

        // 2. Translucent curved arc disc
        val oval = RectF(cx - radius, cy - radius, cx + radius, cy + radius)
        canvas.drawArc(oval, 215f, 110f, true, bgPaint)
        canvas.drawArc(oval, 215f, 110f, false, rimPaint)

        // 3. Logarithmic scale ticks rotating around center needle (angle = -90 deg = top)
        val curNorm = zoomToNormalized(currentZoom, zoomMin, zoomMax)
        val fullSpanDeg = 135f
        val minorCount = 50
        for (i in 0..minorCount) {
            val t = i.toFloat() / minorCount
            val angleDeg = -90f + (t - curNorm) * fullSpanDeg
            if (angleDeg < -142f || angleDeg > -38f) continue
            val rad = angleDeg * (PI / 180.0)
            val outerR = radius - 5f * dp
            val innerR = radius - (if (i % 5 == 0) 17f else 11f) * dp
            val x1 = cx + (outerR * cos(rad)).toFloat()
            val y1 = cy + (outerR * sin(rad)).toFloat()
            val x2 = cx + (innerR * cos(rad)).toFloat()
            val y2 = cy + (innerR * sin(rad)).toFloat()
            canvas.drawLine(x1, y1, x2, y2, minorTickPaint)
        }

        // Major anchor ticks & labels (0.6, 1, 2, 3, 5, 10, max)
        for (stop in anchorStops) {
            val t = zoomToNormalized(stop, zoomMin, zoomMax)
            val angleDeg = -90f + (t - curNorm) * fullSpanDeg
            if (angleDeg < -140f || angleDeg > -40f) continue
            val rad = angleDeg * (PI / 180.0)
            val outerR = radius - 4f * dp
            val innerR = radius - 22f * dp
            val labelR = radius - 37f * dp

            canvas.drawLine(
                cx + (outerR * cos(rad)).toFloat(),
                cy + (outerR * sin(rad)).toFloat(),
                cx + (innerR * cos(rad)).toFloat(),
                cy + (innerR * sin(rad)).toFloat(),
                majorTickPaint,
            )

            val lx = cx + (labelR * cos(rad)).toFloat()
            val ly = cy + (labelR * sin(rad)).toFloat()
            val label = if (abs(stop - stop.toInt()) < 0.05f) {
                stop.toInt().toString()
            } else {
                String.format("%.1f", stop)
            }
            canvas.save()
            canvas.translate(lx, ly)
            canvas.rotate(labelRotationDeg)
            canvas.drawText(label, 0f, 4f * dp, tickLabelPaint)
            canvas.restore()
        }

        // 4. Fixed center red indicator needle
        canvas.drawLine(cx, topPadding + 2f * dp, cx, topPadding + 24f * dp, needlePaint)
    }

    companion object {
        fun zoomToNormalized(zoom: Float, minZ: Float, maxZ: Float): Float {
            if (maxZ <= minZ + 0.001f) return 0f
            val clamped = zoom.coerceIn(minZ, maxZ)
            return (ln(clamped / minZ) / ln(maxZ / minZ)).coerceIn(0f, 1f)
        }

        fun normalizedToZoom(norm: Float, minZ: Float, maxZ: Float): Float {
            if (maxZ <= minZ + 0.001f) return minZ
            val t = norm.coerceIn(0f, 1f)
            val raw = minZ * (maxZ / minZ).toDouble().pow(t.toDouble()).toFloat()
            return (raw * 100f).toInt() / 100f
        }

        fun buildAnchorStops(minZ: Float, maxZ: Float): List<Float> {
            val candidates = listOf(0.5f, 0.6f, 1.0f, 2.0f, 3.0f, 5.0f, 10.0f, 20.0f, 30.0f, 50.0f, 70.0f, 100.0f)
            val out = mutableListOf<Float>()
            out.add((minZ * 10f).toInt() / 10f)
            for (c in candidates) {
                if (c > minZ + 0.12f && c < maxZ - 0.15f) {
                    out.add(c)
                }
            }
            out.add((maxZ * 10f).toInt() / 10f)
            return out.distinct()
        }

        fun formatZoomText(z: Float): String {
            return if (z >= 10f && abs(z - z.toInt()) < 0.05f) {
                "${z.toInt()}x"
            } else {
                String.format("%.1fx", z)
            }
        }
    }
}
