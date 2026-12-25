package com.vcam.android

import com.vcam.android.ui.ScreenLayoutMath
import com.vcam.android.ui.ScreenLayoutMath.InsetsI
import com.vcam.android.ui.ScreenLayoutMath.RectI
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Exhaustive multi-resolution & display-cutout layout geometry regression tests.
 * Verifies zero cutout overlap, zero HUD half-straddling, zero minimap/status/HUD collisions,
 * and safe docked/floating IME drawer geometry across 8 real Android screen archetypes x 5 cutouts x 4 angles.
 */
class ScreenLayoutMathTest {

    private data class DeviceProfile(
        val name: String,
        val widthPx: Int,
        val heightPx: Int,
        val density: Float,
        val cutout: InsetsI,
    )

    private val screenProfiles = listOf(
        // 1. 20:9 Center Punch-Hole Flagship (Xiaomi / Pixel / Galaxy)
        DeviceProfile("20:9_center_punchhole", 1080, 2400, 3.0f, InsetsI(top = 114)),
        // 2. 20:9 High-DPI 1.5K Punch-Hole (Xiaomi / Redmi / OnePlus)
        DeviceProfile("20:9_1.5k_punchhole", 1220, 2712, 3.0f, InsetsI(top = 126)),
        // 3. 21:9 Ultra-Tall Punch-Hole (Sony Xperia / Motorola)
        DeviceProfile("21:9_ultratall_punchhole", 1080, 2520, 3.0f, InsetsI(top = 108)),
        // 4. 19.5:9 Wide Pill / Dynamic Island Cutout (Xiaomi Civi / Honor)
        DeviceProfile("19.5:9_wide_pill", 1080, 2340, 3.0f, InsetsI(top = 132)),
        // 5. 20:9 Corner Punch-Hole (OPPO / OnePlus)
        DeviceProfile("20:9_corner_punchhole", 1080, 2400, 3.0f, InsetsI(top = 108)),
        // 6. 18:9 Compact Narrow 360dp Phone
        DeviceProfile("18:9_compact", 720, 1440, 2.0f, InsetsI(top = 56)),
        // 7. 16:9 Classic Non-Cutout Phone + 320dp Narrow Screen
        DeviceProfile("16:9_classic_no_cutout", 1080, 1920, 3.0f, InsetsI()),
        DeviceProfile("16:9_narrow_320dp", 720, 1280, 2.25f, InsetsI()),
        // 8. Foldable Inner Near-Square & Android Tablet
        DeviceProfile("foldable_inner", 1812, 2176, 2.625f, InsetsI(top = 74)),
        DeviceProfile("tablet_portrait", 1600, 2560, 2.0f, InsetsI()),
    )

    @Test
    fun topBarNeverCollidesWithAnyCutoutAndTallPhonesNeverStraddlePreviewBorder() {
        for (dev in screenProfiles) {
            val d = dev.density
            val topPad = ScreenLayoutMath.computeTopBarSafePadding(dev.cutout, InsetsI(), d)
            assertTrue(
                "${dev.name}: topBar top padding (${topPad.top}) must clear cutout.top (${dev.cutout.top})",
                topPad.top >= dev.cutout.top,
            )
            assertTrue(
                "${dev.name}: topBar left/right must clear side cutouts",
                topPad.left >= dev.cutout.left && topPad.right >= dev.cutout.right,
            )

            val topBarHeight = topPad.top + (44f * d).roundToInt() + topPad.bottom
            val bottomBarHeight = (86f * d).roundToInt()
            val bottomBarTop = dev.heightPx - bottomBarHeight

            val stage = ScreenLayoutMath.computeViewfinderStage(
                screenW = dev.widthPx,
                screenH = dev.heightPx,
                topBarBottom = topBarHeight,
                bottomBarTop = bottomBarTop,
                ratioW = 9,
                ratioH = 16,
            )

            // Aspect ratio of stage must strictly remain 9:16 (+/- 1%)
            val actualRatio = stage.rect.width.toFloat() / stage.rect.height.toFloat()
            assertTrue(
                "${dev.name}: stage aspect ratio $actualRatio drifted from 9:16",
                abs(actualRatio - (9f / 16f)) < 0.015f,
            )

            if (stage.fitsBetweenBars) {
                // Tall modern screens: ZERO top or bottom straddling!
                assertTrue(
                    "${dev.name}: preview top (${stage.rect.top}) must be >= topBarBottom ($topBarHeight)",
                    stage.rect.top >= topBarHeight,
                )
                assertTrue(
                    "${dev.name}: preview bottom (${stage.rect.bottom}) must be <= bottomBarTop ($bottomBarTop)",
                    stage.rect.bottom <= bottomBarTop,
                )
            } else {
                // Classic 16:9 / Foldable / Tablet: full-height clean overlay (top == 0, never half-straddling topBar!)
                assertTrue(
                    "${dev.name}: full-overlay stage top (${stage.rect.top}) must be <= topPad.top (${topPad.top})",
                    stage.rect.top <= topPad.top,
                )
            }

            // Specifically assert all tall phones (18:9 / 19.5:9 / 20:9 / 21:9) achieve clean zero-straddle fit!
            if (dev.name.startsWith("18:9") || dev.name.startsWith("19.5:9") ||
                dev.name.startsWith("20:9") || dev.name.startsWith("21:9")
            ) {
                assertTrue(
                    "${dev.name}: tall screen MUST fit cleanly between bars without straddling",
                    stage.fitsBetweenBars,
                )
            } else {
                // Classic 16:9, foldables, tablets fill edge-to-edge vertically (0px vertical straddle)
                assertTrue(
                    "${dev.name}: wide/classic screen should fill full height cleanly (top=${stage.rect.top}, bottom=${stage.rect.bottom})",
                    stage.rect.top == 0 && stage.rect.bottom == dev.heightPx,
                )
            }
        }
    }

    @Test
    fun minimapAndStatusPillNeverOverlapTopBarBottomBarCutoutOrEachOtherAcrossAllScreensAndOrientations() {
        val angles = listOf(0f, 90f, 180f, 270f)

        for (dev in screenProfiles) {
            val d = dev.density
            val topPad = ScreenLayoutMath.computeTopBarSafePadding(dev.cutout, InsetsI(), d)
            val topBarBottom = topPad.top + (44f * d).roundToInt() + topPad.bottom
            val bottomBarHeight = (86f * d).roundToInt()
            val bottomHudHeight = (146f * d).roundToInt() // bottomBar + zoomCapsule + scrim
            val bottomBarTop = dev.heightPx - bottomBarHeight
            val bottomAvoidTop = dev.heightPx - bottomHudHeight

            val stage = ScreenLayoutMath.computeViewfinderStage(
                screenW = dev.widthPx,
                screenH = dev.heightPx,
                topBarBottom = topBarBottom,
                bottomBarTop = bottomBarTop,
                ratioW = 9,
                ratioH = 16,
            )

            val pillW = (96f * d).roundToInt()
            val pillH = (26f * d).roundToInt()
            val minimapW = (96f * d).roundToInt()
            val minimapH = (170f * d).roundToInt()
            val margin = (8f * d).roundToInt()

            val topBarRect = RectI(0, 0, dev.widthPx, topBarBottom)
            val bottomHudRect = RectI(0, bottomAvoidTop, dev.widthPx, dev.heightPx)

            for (angle in angles) {
                val status = ScreenLayoutMath.computeStatusPillAnchor(
                    screenW = dev.widthPx,
                    screenH = dev.heightPx,
                    stageRect = stage.rect,
                    topBarBottom = topBarBottom,
                    bottomAvoidTop = bottomAvoidTop,
                    cutout = dev.cutout,
                    pillW = pillW,
                    pillH = pillH,
                    uiAngleDeg = angle,
                    marginPx = margin,
                )
                assertFalse(
                    "${dev.name} angle=$angle: statusPill ${status.visualRect} overlapped topBar $topBarRect",
                    status.visualRect.intersects(topBarRect),
                )
                assertFalse(
                    "${dev.name} angle=$angle: statusPill ${status.visualRect} overlapped bottomHud $bottomHudRect",
                    status.visualRect.intersects(bottomHudRect),
                )

                val safeBounds = ScreenLayoutMath.computeMinimapSafeBounds(
                    screenW = dev.widthPx,
                    screenH = dev.heightPx,
                    stageRect = stage.rect,
                    topBarBottom = topBarBottom,
                    bottomAvoidTop = bottomAvoidTop,
                    cutout = dev.cutout,
                    minimapW = minimapW,
                    minimapH = minimapH,
                    marginPx = margin,
                )
                val (mx, my) = ScreenLayoutMath.computeDefaultMinimapOrigin(
                    safeBounds = safeBounds,
                    statusPillVisualRect = status.visualRect,
                    minimapW = minimapW,
                    minimapH = minimapH,
                    uiAngleDeg = angle,
                    gapPx = margin,
                )
                val minimapRect = RectI(mx, my, mx + minimapW, my + minimapH)

                assertFalse(
                    "${dev.name} angle=$angle: minimap $minimapRect overlapped topBar $topBarRect",
                    minimapRect.intersects(topBarRect),
                )
                assertFalse(
                    "${dev.name} angle=$angle: minimap $minimapRect overlapped bottomHud $bottomHudRect",
                    minimapRect.intersects(bottomHudRect),
                )
                assertFalse(
                    "${dev.name} angle=$angle: minimap $minimapRect overlapped statusPill ${status.visualRect}",
                    minimapRect.intersects(status.visualRect),
                )
            }
        }
    }

    @Test
    fun drawerBoundsRespectCutoutsAndBothDockedAndFloatingLandscapeKeyboards() {
        // Native landscape on 20:9 punch-hole phone (punch-hole sits on left edge cutout.left = 114px!)
        val landW = 2400
        val landH = 1080
        val d = 3.0f
        val leftPunchCutout = InsetsI(left = 114, right = 0, top = 0, bottom = 0)
        val rightPunchCutout = InsetsI(left = 0, right = 114, top = 0, bottom = 0)

        for (cutout in listOf(leftPunchCutout, rightPunchCutout)) {
            // 1. Docked full-width landscape keyboard (imeBottom = 520px)
            val docked = ScreenLayoutMath.computeDrawerBounds(
                screenW = landW,
                screenH = landH,
                cutout = cutout,
                topBarBottom = 0,
                bottomClearPx = 0,
                imeBottomPx = 520,
                imeVisible = true,
                angleDeg = 0,
                density = d,
            )
            assertTrue("Docked landscape drawer must clear left cutout", docked.safeLeft >= cutout.left)
            assertTrue("Docked landscape drawer must clear right cutout", docked.safeRight <= landW - cutout.right)
            assertTrue("Docked landscape drawer must stay strictly above IME", docked.safeBottom <= landH - 520)
            assertTrue("Docked landscape drawer must remain readable height", docked.maxHeight >= (120f * d).roundToInt())

            // 2. Floating landscape keyboard (imeVisible = true, imeBottom = 0!)
            val floating = ScreenLayoutMath.computeDrawerBounds(
                screenW = landW,
                screenH = landH,
                cutout = cutout,
                topBarBottom = 0,
                bottomClearPx = 0,
                imeBottomPx = 0,
                imeVisible = true,
                angleDeg = 0,
                density = d,
            )
            assertTrue("Floating keyboard drawer clears left cutout", floating.safeLeft >= cutout.left)
            assertTrue("Floating keyboard drawer clears right cutout", floating.safeRight <= landW - cutout.right)
            assertTrue("Floating keyboard drawer centers cleanly", floating.centerVertically)
            assertTrue("Floating keyboard drawer stays inside screen", floating.safeBottom <= landH)
        }

        // 3. Portrait drawer with virtual 90 deg rotation stays strictly between topBar & bottomBar
        val virt = ScreenLayoutMath.computeDrawerBounds(
            screenW = 1080,
            screenH = 2400,
            cutout = InsetsI(top = 114),
            topBarBottom = 264,
            bottomClearPx = 258,
            imeBottomPx = 0,
            imeVisible = false,
            angleDeg = 90,
            density = 3.0f,
        )
        assertTrue("Virtual rotated drawer top >= topBarBottom", virt.safeTop >= 264)
        assertTrue("Virtual rotated drawer bottom <= screenH - bottomClear", virt.safeBottom <= 2400 - 258)
        assertTrue("Virtual rotated drawer targetWidth fits band", virt.targetWidth <= (virt.safeBottom - virt.safeTop))
    }
}
