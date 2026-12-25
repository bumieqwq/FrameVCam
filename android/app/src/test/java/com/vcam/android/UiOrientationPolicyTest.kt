package com.vcam.android

import android.content.pm.ActivityInfo
import android.view.Surface
import com.vcam.android.ui.ScrollablePillRow
import com.vcam.android.ui.UiOrientationPolicy
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Unit tests verifying soft-keyboard orientation follow policy, live-streaming portrait lock safety,
 * residual HUD rotation cancellation, and display cutout safe inset math.
 */
class UiOrientationPolicyTest {

    @Test
    fun deviceTiltMapsToExpectedScreenOrientation() {
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_PORTRAIT,
            UiOrientationPolicy.deviceTiltToScreenOrientation(0),
        )
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_REVERSE_LANDSCAPE,
            UiOrientationPolicy.deviceTiltToScreenOrientation(90),
        )
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_REVERSE_PORTRAIT,
            UiOrientationPolicy.deviceTiltToScreenOrientation(180),
        )
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE,
            UiOrientationPolicy.deviceTiltToScreenOrientation(270),
        )
    }

    @Test
    fun streamingAlwaysStaysPortraitLockedEvenIfKeyboardFlagged() {
        for (tilt in listOf(0, 90, 180, 270)) {
            assertEquals(
                ActivityInfo.SCREEN_ORIENTATION_PORTRAIT,
                UiOrientationPolicy.resolveRequestedOrientation(
                    isStreaming = true,
                    keyboardEditingActive = true,
                    shouldRotateUi = true,
                    deviceTiltDeg = tilt,
                ),
            )
        }
    }

    @Test
    fun keyboardEditingFollowsPhoneOrientationWhenUiRotateEnabled() {
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE,
            UiOrientationPolicy.resolveRequestedOrientation(
                isStreaming = false,
                keyboardEditingActive = true,
                shouldRotateUi = true,
                deviceTiltDeg = 270,
            ),
        )
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_REVERSE_LANDSCAPE,
            UiOrientationPolicy.resolveRequestedOrientation(
                isStreaming = false,
                keyboardEditingActive = true,
                shouldRotateUi = true,
                deviceTiltDeg = 90,
            ),
        )
        // Manual UI lock respects user preference and keeps portrait
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_PORTRAIT,
            UiOrientationPolicy.resolveRequestedOrientation(
                isStreaming = false,
                keyboardEditingActive = true,
                shouldRotateUi = false,
                deviceTiltDeg = 270,
            ),
        )
        // Exiting keyboard edit mode returns to portrait lock
        assertEquals(
            ActivityInfo.SCREEN_ORIENTATION_PORTRAIT,
            UiOrientationPolicy.resolveRequestedOrientation(
                isStreaming = false,
                keyboardEditingActive = false,
                shouldRotateUi = true,
                deviceTiltDeg = 270,
            ),
        )
    }

    @Test
    fun residualUiAngleCancelsToZeroWhenWindowMatchesDeviceTilt() {
        // Portrait window (0) + phone tilt 270 (CCW landscape) -> HUD rotates +90 CW
        assertEquals(90f, UiOrientationPolicy.computeResidualUiAngle(270, 0, true), 0.01f)
        // Native landscape window (ROTATION_90 = 90) + phone tilt 270 -> residual 0 deg!
        assertEquals(0f, UiOrientationPolicy.computeResidualUiAngle(270, 90, true), 0.01f)
        // Native reverse-landscape window (ROTATION_270 = 270) + phone tilt 90 -> residual 0 deg!
        assertEquals(0f, UiOrientationPolicy.computeResidualUiAngle(90, 270, true), 0.01f)
        // Native reverse-portrait window (180) + phone tilt 180 -> residual 0 deg!
        assertEquals(0f, UiOrientationPolicy.computeResidualUiAngle(180, 180, true), 0.01f)
        // Manual UI lock always yields 0 deg
        assertEquals(0f, UiOrientationPolicy.computeResidualUiAngle(270, 0, false), 0.01f)
    }

    @Test
    fun surfaceRotationAndCutoutSafeInsetsBehaveCorrectly() {
        assertEquals(0, UiOrientationPolicy.surfaceRotationToDegrees(Surface.ROTATION_0))
        assertEquals(90, UiOrientationPolicy.surfaceRotationToDegrees(Surface.ROTATION_90))
        assertEquals(180, UiOrientationPolicy.surfaceRotationToDegrees(Surface.ROTATION_180))
        assertEquals(270, UiOrientationPolicy.surfaceRotationToDegrees(Surface.ROTATION_270))
        assertFalse(UiOrientationPolicy.isLandscapeDisplayRotation(0))
        assertTrue(UiOrientationPolicy.isLandscapeDisplayRotation(90))
        assertFalse(UiOrientationPolicy.isLandscapeDisplayRotation(180))
        assertTrue(UiOrientationPolicy.isLandscapeDisplayRotation(270))

        // Immersive mode sets systemBarInsetPx=0, cutoutInsetPx=96 must still be honored
        assertEquals(112, UiOrientationPolicy.computeCutoutSafeInset(0, 96, 16))
        // Non-cutout screen gets clean base padding
        assertEquals(16, UiOrientationPolicy.computeCutoutSafeInset(0, 0, 16))
        // Larger bar wins if ever transiently visible
        assertEquals(136, UiOrientationPolicy.computeCutoutSafeInset(120, 96, 16))
    }

    @Test
    fun drawerArrowAlwaysPointsInwardWhenCollapsedAndOutwardWhenExpanded() {
        assertEquals(0f, UiOrientationPolicy.computeDrawerArrowScreenRotation(drawerExpanded = false), 0.01f)
        assertEquals(180f, UiOrientationPolicy.computeDrawerArrowScreenRotation(drawerExpanded = true), 0.01f)
    }

    @Test
    fun scrollablePillRowHintsShowOnlyWhenOverflowing() {
        // Fits completely -> no hints
        assertEquals(false to false, ScrollablePillRow.computeHintVisibility(0, 300, 400, 4))
        // At start with overflow -> right hint only
        assertEquals(false to true, ScrollablePillRow.computeHintVisibility(0, 700, 400, 4))
        // Mid-scroll -> both left and right hints
        assertEquals(true to true, ScrollablePillRow.computeHintVisibility(150, 700, 400, 4))
        // Scrolled all the way right -> left hint only
        assertEquals(true to false, ScrollablePillRow.computeHintVisibility(300, 700, 400, 4))
    }

    @Test
    fun keyboardChromeHidingAndFloatingKeyboardExitPolicy() {
        // Native landscape keyboard hides surrounding chrome; portrait keeps it
        assertTrue(UiOrientationPolicy.shouldHideChromeForKeyboard(keyboardEditingActive = true, displayRotationDeg = 90))
        assertTrue(UiOrientationPolicy.shouldHideChromeForKeyboard(keyboardEditingActive = true, displayRotationDeg = 270))
        assertFalse(UiOrientationPolicy.shouldHideChromeForKeyboard(keyboardEditingActive = true, displayRotationDeg = 0))
        assertFalse(UiOrientationPolicy.shouldHideChromeForKeyboard(keyboardEditingActive = false, displayRotationDeg = 90))

        // Floating keyboard keeps imeVisible == true even when imeBottom == 0 -> must NOT exit edit mode
        assertFalse(
            UiOrientationPolicy.shouldExitKeyboardOnImeHidden(
                keyboardEditingActive = true,
                imeWasShownDuringEdit = true,
                isImeCurrentlyVisible = true,
            ),
        )
        // Once IME actually hides after having been shown -> cleanly exit edit mode
        assertTrue(
            UiOrientationPolicy.shouldExitKeyboardOnImeHidden(
                keyboardEditingActive = true,
                imeWasShownDuringEdit = true,
                isImeCurrentlyVisible = false,
            ),
        )
        // Before IME has appeared (during initial rotation transition) -> must NOT prematurely exit
        assertFalse(
            UiOrientationPolicy.shouldExitKeyboardOnImeHidden(
                keyboardEditingActive = true,
                imeWasShownDuringEdit = false,
                isImeCurrentlyVisible = false,
            ),
        )
    }
}
