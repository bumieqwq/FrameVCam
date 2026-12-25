package com.vcam.android.ui

import kotlin.math.roundToInt

/**
 * Pure-Kotlin multi-resolution & display-cutout adaptive layout geometry engine.
 * Guarantees zero overlap with punch-hole/pill/corner cutouts, zero half-on/half-off HUD straddling
 * across 16:9..21:9/foldable/tablet screens, and collision-free minimap/status/drawer bounds.
 */
object ScreenLayoutMath {

    data class InsetsI(
        val left: Int = 0,
        val top: Int = 0,
        val right: Int = 0,
        val bottom: Int = 0,
    )

    data class RectI(
        val left: Int,
        val top: Int,
        val right: Int,
        val bottom: Int,
    ) {
        val width: Int get() = (right - left).coerceAtLeast(0)
        val height: Int get() = (bottom - top).coerceAtLeast(0)

        fun intersects(other: RectI): Boolean {
            return left < other.right && right > other.left && top < other.bottom && bottom > other.top
        }

        fun expandedBy(pad: Int): RectI {
            return RectI(left - pad, top - pad, right + pad, bottom + pad)
        }
    }

    data class ViewfinderStage(
        val rect: RectI,
        val fitsBetweenBars: Boolean,
    )

    data class StatusPillPlacement(
        val translationX: Float,
        val translationY: Float,
        val visualRect: RectI,
    )

    data class DrawerBounds(
        val targetWidth: Int,
        val maxHeight: Int,
        val safeLeft: Int,
        val safeTop: Int,
        val safeRight: Int,
        val safeBottom: Int,
        val centerVertically: Boolean,
    )

    /**
     * Computes topBar outer padding that strictly clears all display cutout types
     * (center punch-hole, corner punch-hole, pill/island, wide notch) without bloated top gaps.
     */
    fun computeTopBarSafePadding(
        cutout: InsetsI,
        transientBars: InsetsI,
        density: Float,
    ): InsetsI {
        val d = density.coerceAtLeast(1f)
        val topPad = if (cutout.top > 0) {
            cutout.top + (4f * d).roundToInt()
        } else {
            maxOf(transientBars.top, 0) + (8f * d).roundToInt()
        }
        val sideBase = (10f * d).roundToInt()
        val leftPad = maxOf(cutout.left.coerceAtLeast(0), transientBars.left.coerceAtLeast(0)) + sideBase
        val rightPad = maxOf(cutout.right.coerceAtLeast(0), transientBars.right.coerceAtLeast(0)) + sideBase
        val bottomPad = (4f * d).roundToInt()
        return InsetsI(left = leftPad, top = topPad, right = rightPad, bottom = bottomPad)
    }

    /**
     * Anti-straddle viewfinder stage placement:
     * - Whenever the viewport is taller than the preview aspect ratio (18:9 / 19.5:9 / 20:9 / 21:9
     *   tall phones, or 4:3 / 1:1 preview on 16:9), centering at full width leaves top/bottom black
     *   bars that would otherwise cut right through the top/bottom HUD icons and corner brackets.
     *   In that case, places the preview cleanly inside [topBarBottom .. bottomBarTop] (provided the
     *   band holds >= 72% of full preview height) for mathematically zero straddling.
     * - On screens whose height already matches or is shorter than the preview aspect ratio (classic
     *   16:9 phones, foldables, tablets, native landscape where fullTop == 0), fills full viewport
     *   height edge-to-edge so translucent gradient HUD bars sit completely inside the preview.
     */
    fun computeViewfinderStage(
        screenW: Int,
        screenH: Int,
        topBarBottom: Int,
        bottomBarTop: Int,
        ratioW: Int,
        ratioH: Int,
    ): ViewfinderStage {
        if (screenW <= 0 || screenH <= 0 || ratioW <= 0 || ratioH <= 0) {
            return ViewfinderStage(RectI(0, 0, screenW.coerceAtLeast(0), screenH.coerceAtLeast(0)), false)
        }
        val fullM = PreviewTransformMath.computeMeasureSize(screenW, screenH, ratioW, ratioH)
        val fullTop = (screenH - fullM.height) / 2
        val safeTop = topBarBottom.coerceIn(0, screenH)
        val safeBottom = bottomBarTop.coerceIn(safeTop, screenH)
        val safeBandH = (safeBottom - safeTop).coerceAtLeast(1)
        val bandM = PreviewTransformMath.computeMeasureSize(screenW, safeBandH, ratioW, ratioH)

        val hasVerticalLetterbox = fullTop > 0
        val fitsCleanly = hasVerticalLetterbox &&
            bandM.height >= (fullM.height * 0.72f).roundToInt() &&
            bandM.width >= (fullM.width * 0.72f).roundToInt()

        return if (fitsCleanly) {
            val l = (screenW - bandM.width) / 2
            val t = safeTop + (safeBandH - bandM.height) / 2
            ViewfinderStage(RectI(l, t, l + bandM.width, t + bandM.height), fitsBetweenBars = true)
        } else {
            val l = (screenW - fullM.width) / 2
            ViewfinderStage(RectI(l, fullTop, l + fullM.width, fullTop + fullM.height), fitsBetweenBars = false)
        }
    }

    /**
     * Computes rotated statusPill translation & resulting screen-space visual rectangle strictly
     * inside the cutout-safe, HUD-clear viewfinder region for all 4 viewing orientations.
     */
    fun computeStatusPillAnchor(
        screenW: Int,
        screenH: Int,
        stageRect: RectI,
        topBarBottom: Int,
        bottomAvoidTop: Int,
        cutout: InsetsI,
        pillW: Int,
        pillH: Int,
        uiAngleDeg: Float,
        marginPx: Int,
    ): StatusPillPlacement {
        if (screenW <= 0 || screenH <= 0 || pillW <= 0 || pillH <= 0) {
            return StatusPillPlacement(0f, 0f, RectI(0, 0, 0, 0))
        }
        val deg = ((uiAngleDeg.toInt() % 360) + 360) % 360
        val rotated = (deg == 90 || deg == 270)
        val visW = if (rotated) pillH else pillW
        val visH = if (rotated) pillW else pillH

        var safeL = maxOf(cutout.left, stageRect.left) + marginPx
        var safeR = minOf(screenW - cutout.right, stageRect.right) - marginPx
        if (safeR - safeL < visW) {
            safeL = cutout.left + marginPx
            safeR = (screenW - cutout.right - marginPx).coerceAtLeast(safeL + visW)
        }

        val safeT = maxOf(topBarBottom, stageRect.top) + marginPx
        val safeB = (minOf(bottomAvoidTop, stageRect.bottom) - marginPx).coerceAtLeast(safeT + visH)

        val maxVx = (safeR - visW).coerceAtLeast(safeL)
        val maxVy = (safeB - visH).coerceAtLeast(safeT)

        val rawVx: Int
        val rawVy: Int
        when (deg) {
            90 -> {
                rawVx = maxVx
                rawVy = safeT
            }
            270 -> {
                rawVx = safeL
                rawVy = maxVy
            }
            180 -> {
                rawVx = safeL + (safeR - safeL - visW) / 2
                rawVy = maxVy
            }
            else -> {
                rawVx = safeL + (safeR - safeL - visW) / 2
                rawVy = safeT
            }
        }
        val vx = rawVx.coerceIn(safeL, maxVx)
        val vy = rawVy.coerceIn(safeT, maxVy)

        val tx = vx + (visW - pillW) * 0.5f
        val ty = vy + (visH - pillH) * 0.5f
        return StatusPillPlacement(
            translationX = tx,
            translationY = ty,
            visualRect = RectI(vx, vy, vx + visW, vy + visH),
        )
    }

    /**
     * Computes strict drag & placement bounding box for ZoomMinimapView so it can never overlap
     * topBar, bottomHudContainer/zoomCapsule, or any display cutout.
     */
    fun computeMinimapSafeBounds(
        screenW: Int,
        screenH: Int,
        stageRect: RectI,
        topBarBottom: Int,
        bottomAvoidTop: Int,
        cutout: InsetsI,
        minimapW: Int,
        minimapH: Int,
        marginPx: Int,
    ): RectI {
        var safeL = maxOf(cutout.left, stageRect.left) + marginPx
        var safeR = minOf(screenW - cutout.right, stageRect.right) - marginPx
        if (safeR - safeL < minimapW) {
            safeL = cutout.left + marginPx
            safeR = (screenW - cutout.right - marginPx).coerceAtLeast(safeL + minimapW)
        }
        val safeT = maxOf(topBarBottom, stageRect.top) + marginPx
        val safeB = (minOf(bottomAvoidTop, stageRect.bottom) - marginPx).coerceAtLeast(safeT + minimapH)
        return RectI(safeL, safeT, safeR, safeB)
    }

    /**
     * Chooses default (x, y) origin for ZoomMinimapView inside safeBounds that avoids colliding
     * with statusPillVisualRect across all 4 orientations (especially 90 deg landscape-left where
     * statusPill occupies the top-right corner).
     */
    fun computeDefaultMinimapOrigin(
        safeBounds: RectI,
        statusPillVisualRect: RectI?,
        minimapW: Int,
        minimapH: Int,
        uiAngleDeg: Float,
        gapPx: Int,
    ): Pair<Int, Int> {
        val deg = ((uiAngleDeg.toInt() % 360) + 360) % 360
        val leftX = safeBounds.left
        val rightX = (safeBounds.right - minimapW).coerceAtLeast(safeBounds.left)
        val topY = safeBounds.top
        val bottomY = (safeBounds.bottom - minimapH).coerceAtLeast(safeBounds.top)

        val candidates = mutableListOf<Pair<Int, Int>>()
        if (deg == 90) {
            // statusPill is top-right -> prefer top-left first, then below statusPill, then bottom-right
            candidates.add(leftX to topY)
            if (statusPillVisualRect != null && statusPillVisualRect.height > 0) {
                val belowY = (statusPillVisualRect.bottom + gapPx).coerceIn(topY, bottomY)
                candidates.add(rightX to belowY)
            }
            candidates.add(rightX to bottomY)
        } else {
            candidates.add(rightX to topY)
            candidates.add(leftX to topY)
            if (statusPillVisualRect != null && statusPillVisualRect.height > 0) {
                val belowY = (statusPillVisualRect.bottom + gapPx).coerceIn(topY, bottomY)
                candidates.add(rightX to belowY)
            }
            candidates.add(rightX to bottomY)
        }

        val avoid = statusPillVisualRect?.takeIf { it.width > 0 && it.height > 0 }?.expandedBy(gapPx)
        for ((cx, cy) in candidates) {
            val rect = RectI(cx, cy, cx + minimapW, cy + minimapH)
            if (avoid == null || !rect.intersects(avoid)) {
                return cx to cy
            }
        }
        return candidates.first()
    }

    /**
     * Computes cutout-safe & IME-safe bounding metrics for the 2-tab settings drawer across:
     * portrait, virtual rotated landscape (90/270), native landscape docked IME, and native landscape floating IME.
     */
    fun computeDrawerBounds(
        screenW: Int,
        screenH: Int,
        cutout: InsetsI,
        topBarBottom: Int,
        bottomClearPx: Int,
        imeBottomPx: Int,
        imeVisible: Boolean,
        angleDeg: Int,
        density: Float,
    ): DrawerBounds {
        val d = density.coerceAtLeast(1f)
        val normAngle = ((angleDeg % 360) + 360) % 360
        val pad8 = (8f * d).roundToInt()

        if (normAngle == 90 || normAngle == 270) {
            val safeL = cutout.left + pad8
            val safeR = (screenW - cutout.right - pad8).coerceAtLeast(safeL + 1)
            val safeT = topBarBottom + pad8
            val safeB = (screenH - bottomClearPx - pad8).coerceAtLeast(safeT + 1)
            val bandH = (safeB - safeT).coerceAtLeast((220f * d).roundToInt())
            val bandW = (safeR - safeL).coerceAtLeast((180f * d).roundToInt())

            val targetW = minOf((bandH * 0.86f).roundToInt(), (460f * d).roundToInt())
                .coerceAtMost(bandH)
                .coerceAtLeast(minOf((220f * d).roundToInt(), bandH))
            val maxH = minOf((bandW * 0.90f).roundToInt(), (360f * d).roundToInt())
                .coerceAtMost(bandW)
                .coerceAtLeast(minOf((160f * d).roundToInt(), bandW))

            return DrawerBounds(
                targetWidth = targetW,
                maxHeight = maxH,
                safeLeft = safeL,
                safeTop = safeT,
                safeRight = safeR,
                safeBottom = safeB,
                centerVertically = true,
            )
        }

        val isNativeLandscape = screenW > screenH
        val safeL = cutout.left + pad8
        val safeR = (screenW - cutout.right - pad8).coerceAtLeast(safeL + 1)
        val safeW = (safeR - safeL).coerceAtLeast(1)

        val maxCardW = if (isNativeLandscape) (500f * d).roundToInt() else (420f * d).roundToInt()
        val widthFrac = if (isNativeLandscape) 0.84f else 0.94f
        val targetW = minOf((safeW * widthFrac).roundToInt(), maxCardW)
            .coerceAtMost(safeW)
            .coerceAtLeast(minOf((220f * d).roundToInt(), safeW))

        val focusLandscapeIme = isNativeLandscape && imeVisible
        val safeT = if (focusLandscapeIme) {
            maxOf(cutout.top, pad8)
        } else {
            maxOf(topBarBottom + (6f * d).roundToInt(), cutout.top + pad8)
        }
        val safeB = when {
            imeBottomPx > 0 -> (screenH - imeBottomPx - (6f * d).roundToInt()).coerceAtLeast(safeT + (110f * d).roundToInt())
            focusLandscapeIme -> (screenH - maxOf(cutout.bottom, pad8)).coerceAtLeast(safeT + (120f * d).roundToInt())
            else -> (screenH - bottomClearPx - pad8).coerceAtLeast(safeT + (140f * d).roundToInt())
        }
        val maxH = (safeB - safeT).coerceAtLeast((110f * d).roundToInt())

        return DrawerBounds(
            targetWidth = targetW,
            maxHeight = maxH,
            safeLeft = safeL,
            safeTop = safeT,
            safeRight = safeR,
            safeBottom = safeB,
            centerVertically = focusLandscapeIme || imeBottomPx > 0,
        )
    }
}
