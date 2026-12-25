package com.vcam.android.ui

import android.content.pm.ActivityInfo
import android.view.Surface

/**
 * Pure-Kotlin orientation & cutout inset policy for MainActivity:
 * - Keeps live streaming strictly portrait-locked (zero Camera2 / MediaCodec disruption).
 * - Unlocks and aligns Activity requestedOrientation to deviceTiltDeg while editing IP/Port
 *   so the Android soft keyboard always opens upright in the phone's physical orientation,
 *   even when Android system auto-rotate is turned off.
 */
object UiOrientationPolicy {

    /**
     * Maps DeviceOrientationTracker's clockwise physical tilt (0/90/180/270)
     * to the matching Android ActivityInfo.SCREEN_ORIENTATION_* constant.
     */
    fun deviceTiltToScreenOrientation(deviceTiltDeg: Int): Int {
        return when (((deviceTiltDeg % 360) + 360) % 360) {
            90 -> ActivityInfo.SCREEN_ORIENTATION_REVERSE_LANDSCAPE
            180 -> ActivityInfo.SCREEN_ORIENTATION_REVERSE_PORTRAIT
            270 -> ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE
            else -> ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
        }
    }

    /**
     * Converts Android Surface.ROTATION_* enum to degrees (0/90/180/270).
     */
    fun surfaceRotationToDegrees(surfaceRotation: Int): Int {
        return when (surfaceRotation) {
            Surface.ROTATION_90 -> 90
            Surface.ROTATION_180 -> 180
            Surface.ROTATION_270 -> 270
            else -> 0
        }
    }

    fun isLandscapeDisplayRotation(displayRotationDeg: Int): Boolean {
        val norm = ((displayRotationDeg % 360) + 360) % 360
        return norm == 90 || norm == 270
    }

    /**
     * Resolves the desired Activity requestedOrientation.
     * Hard safety invariant: streaming ALWAYS remains SCREEN_ORIENTATION_PORTRAIT.
     */
    fun resolveRequestedOrientation(
        isStreaming: Boolean,
        keyboardEditingActive: Boolean,
        shouldRotateUi: Boolean,
        deviceTiltDeg: Int,
    ): Int {
        if (isStreaming || !keyboardEditingActive || !shouldRotateUi) {
            return ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
        }
        return deviceTiltToScreenOrientation(deviceTiltDeg)
    }

    /**
     * Computes residual view rotation needed so HUD controls & drawer appear upright
     * given both physical device tilt and the current Activity window display rotation.
     * Returns 0f whenever the window itself matches deviceTiltDeg (e.g. during landscape keyboard entry).
     */
    fun computeResidualUiAngle(
        deviceTiltDeg: Int,
        displayRotationDeg: Int,
        shouldRotateUi: Boolean,
    ): Float {
        if (!shouldRotateUi) return 0f
        val normTilt = ((deviceTiltDeg % 360) + 360) % 360
        val desiredInPortrait = (360 - normTilt) % 360
        val normDisp = ((displayRotationDeg % 360) + 360) % 360
        return (((desiredInPortrait - normDisp) % 360) + 360) % 360 * 1f
    }

    /**
     * Computes cutout-safe edge padding when system bars are hidden in immersive mode.
     * Guarantees HUD controls never collide with punch-hole cameras or notches.
     */
    fun computeCutoutSafeInset(
        systemBarInsetPx: Int,
        cutoutInsetPx: Int,
        basePaddingPx: Int,
    ): Int {
        return maxOf(systemBarInsetPx.coerceAtLeast(0), cutoutInsetPx.coerceAtLeast(0)) +
            basePaddingPx.coerceAtLeast(0)
    }

    /**
     * Computes the net screen rotation of `ic_ms_keyboard_arrow_down` inside the top HUD bar
     * so the indicator ALWAYS points inward toward the drawer when collapsed and outward back
     * toward the bar edge when expanded across all 4 physical orientations:
     * - Portrait (0 deg): down (0) when collapsed, up (180) when expanded.
     * - Landscape-Left (topBar on physical left): right into screen (0) when collapsed, left (180) when expanded.
     * - Landscape-Right (topBar on physical right): left into screen (0) when collapsed, right (180) when expanded.
     * - Upside-down (180 deg): up into screen (0) when collapsed, down (180) when expanded.
     */
    fun computeDrawerArrowScreenRotation(drawerExpanded: Boolean): Float {
        return if (drawerExpanded) 180f else 0f
    }

    /**
     * In native landscape during IP/Port keyboard editing (only ~360dp tall), hide surrounding HUD chrome
     * (topBar, bottomBar, zoom bar, minimap) so the drawer and floating/docked keyboard never collide.
     */
    fun shouldHideChromeForKeyboard(
        keyboardEditingActive: Boolean,
        displayRotationDeg: Int,
    ): Boolean {
        return keyboardEditingActive && isLandscapeDisplayRotation(displayRotationDeg)
    }

    /**
     * Prevents floating soft keyboards (where imeVisible == true but imeBottom == 0) from prematurely
     * exiting keyboard edit mode.
     */
    fun shouldExitKeyboardOnImeHidden(
        keyboardEditingActive: Boolean,
        imeWasShownDuringEdit: Boolean,
        isImeCurrentlyVisible: Boolean,
    ): Boolean {
        return keyboardEditingActive && imeWasShownDuringEdit && !isImeCurrentlyVisible
    }
}
